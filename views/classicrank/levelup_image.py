import asyncio
import io
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import discord
from PIL import Image, ImageDraw

from data.server_config.constants import DEFAULT_EMBED_COLOR
from utils.avatars import fetch_circular_avatars
from utils.text import normalize_single_line
from views.card_image import (
    CARD_AVATAR_RING_PADDING,
    COLOR_CARD_AVATAR_RING_DEFAULT,
    COLOR_CARD_HEADER_BG,
    COLOR_CARD_ROW_DIVIDER,
    COLOR_CARD_ROW_EVEN,
    COLOR_CARD_ROW_ODD,
    COLOR_CARD_TEXT_MUTED,
    COLOR_CARD_TEXT_PRIMARY,
    COLOR_CARD_TEXT_SECONDARY,
    FontType,
    accent_rgba,
    apply_rounded_card_frame,
    build_fallback_silhouette_avatar,
    compute_centered_baseline_y,
    encode_png_bytes,
    get_circle_ring,
    load_card_font,
    normalize_circle_sprite,
    truncate_text_to_width,
)

logger = logging.getLogger(__name__)

DAILY_LEVELUP_PAGE_SIZE: Final[int] = 15
DAILY_LEVELUP_IMAGE_WIDTH: Final[int] = 720
DAILY_LEVELUP_AVATAR_SIZE: Final[int] = 36
DAILY_LEVELUP_CARD_RADIUS: Final[int] = 16
DAILY_LEVELUP_TOP_ACCENT_HEIGHT: Final[int] = 5
DAILY_LEVELUP_TOP_PADDING: Final[int] = 8
DAILY_LEVELUP_ROW_HEIGHT: Final[int] = 52
DAILY_LEVELUP_BOTTOM_PADDING: Final[int] = 8
DAILY_LEVELUP_IMAGE_FILENAME_PREFIX: Final[str] = "daily_levelups"
DAILY_LEVELUP_EMBED_TITLE: Final[str] = "Happy Daily Reset!"
DAILY_LEVELUP_DEFAULT_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value

_AVATAR_LEFT_X: Final[int] = 24
_NAME_LEFT_X: Final[int] = _AVATAR_LEFT_X + DAILY_LEVELUP_AVATAR_SIZE + 16
_NAME_MAX_WIDTH: Final[int] = 468
_LEVEL_RIGHT_X: Final[int] = 696
_LEVEL_MAX_WIDTH: Final[int] = 132
_LEVEL_ARROW_GAP: Final[int] = 6
_TRUNCATION_ELLIPSIS: Final[str] = "..."
_DISPLAY_NAME_FONT_SIZE: Final[int] = 20
_CHAR_NAME_FONT_SIZE: Final[int] = 19
_LEVEL_FONT_SIZE_STEPS: Final[tuple[tuple[int, int], ...]] = (
    (18, 22),
    (17, 20),
    (16, 19),
    (15, 18),
    (14, 17),
    (13, 15),
    (12, 14),
    (10, 12),
)


@dataclass(frozen=True, slots=True)
class DailyLevelUpRow:
    """Single character level-up entry rendered in a daily reset announcement card."""

    user_id: int
    display_name: str
    char_name: str
    old_level: int
    new_level: int
    avatar_urls: tuple[str, ...] = ()


def fit_levelup_name_parts(
    *,
    user_id: int,
    display_name: str,
    char_name: str,
    display_font: FontType,
    char_font: FontType,
    max_width: float = _NAME_MAX_WIDTH,
) -> tuple[str, str]:
    """Formats `<display_name>` and ` (<char_name>)`, truncating `display_name` first to preserve the character name."""
    clean_display = normalize_single_line(text=display_name) or f"User {user_id}"
    clean_char = normalize_single_line(text=char_name) or "Unknown"
    char_suffix = f" ({clean_char})"

    if display_font.getlength(clean_display) + char_font.getlength(char_suffix) <= max_width:
        return clean_display, char_suffix

    # Keep the character name suffix intact whenever at least the ellipsis fits for the display name.
    remaining_for_display = max_width - char_font.getlength(char_suffix)
    ellipsis_width = display_font.getlength(_TRUNCATION_ELLIPSIS)
    if remaining_for_display >= ellipsis_width:
        fitted_display = truncate_text_to_width(
            text=clean_display,
            font=display_font,
            max_width=remaining_for_display,
            ellipsis=_TRUNCATION_ELLIPSIS,
            strip_trailing_whitespace=True,
        )
        return fitted_display, char_suffix

    # Extreme fallback when the character name alone consumes almost the entire column width.
    display_budget = min(display_font.getlength(clean_display), max_width * 0.35)
    fitted_display = truncate_text_to_width(
        text=clean_display,
        font=display_font,
        max_width=display_budget,
        ellipsis=_TRUNCATION_ELLIPSIS,
        strip_trailing_whitespace=True,
    )
    remaining_for_char = max_width - display_font.getlength(fitted_display)
    char_wrapper_width = char_font.getlength(" ()")
    if remaining_for_char <= char_wrapper_width:
        return fitted_display, ""

    fitted_char = truncate_text_to_width(
        text=clean_char,
        font=char_font,
        max_width=remaining_for_char - char_wrapper_width,
        ellipsis=_TRUNCATION_ELLIPSIS,
        strip_trailing_whitespace=True,
    )
    return fitted_display, f" ({fitted_char})" if fitted_char else ""


def _fit_level_fonts(*, old_prefix: str, new_text: str, max_width: float) -> tuple[FontType, FontType]:
    """Selects paired regular/bold fonts for `<old_level> ->` and `<new_level>` within `max_width`."""
    for old_size, new_size in _LEVEL_FONT_SIZE_STEPS:
        old_font = load_card_font(size=old_size, bold=False)
        new_font = load_card_font(size=new_size, bold=True)
        total_width = old_font.getlength(old_prefix) + _LEVEL_ARROW_GAP + new_font.getlength(new_text)
        if total_width <= max_width:
            return old_font, new_font
    smallest_old, smallest_new = _LEVEL_FONT_SIZE_STEPS[-1]
    return load_card_font(size=smallest_old, bold=False), load_card_font(size=smallest_new, bold=True)


def _prepare_avatar_sprite(*, avatar: Image.Image | None) -> Image.Image:
    """Normalizes a pre-fetched avatar to circular 36px RGBA or falls back to a silhouette badge."""
    if avatar is None:
        return build_fallback_silhouette_avatar(size=DAILY_LEVELUP_AVATAR_SIZE)
    return normalize_circle_sprite(image=avatar, size=DAILY_LEVELUP_AVATAR_SIZE)


def _draw_levelup_row(
    *,
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    row: DailyLevelUpRow,
    avatar: Image.Image | None,
    row_index: int,
    display_font: FontType,
    char_font: FontType,
    baseline_offset: int,
) -> None:
    """Draws one character level-up row onto `canvas` and `draw`."""
    rows_top = DAILY_LEVELUP_TOP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING
    row_y = rows_top + row_index * DAILY_LEVELUP_ROW_HEIGHT
    row_bottom = row_y + DAILY_LEVELUP_ROW_HEIGHT
    row_center_y = row_y + DAILY_LEVELUP_ROW_HEIGHT // 2
    baseline_y = row_center_y + baseline_offset

    # Alternate row shading and draw a subtle 1px divider between consecutive rows.
    row_bg = COLOR_CARD_ROW_EVEN if row_index % 2 == 0 else COLOR_CARD_ROW_ODD
    draw.rectangle((0, row_y, DAILY_LEVELUP_IMAGE_WIDTH - 1, row_bottom - 1), fill=row_bg)
    if row_index > 0:
        draw.line((0, row_y, DAILY_LEVELUP_IMAGE_WIDTH - 1, row_y), fill=COLOR_CARD_ROW_DIVIDER, width=1)

    # Left column: 36px circular Discord server avatar inside a subtle ring border.
    ring_img = get_circle_ring(size=DAILY_LEVELUP_AVATAR_SIZE, color=COLOR_CARD_AVATAR_RING_DEFAULT)
    avatar_y = row_y + (DAILY_LEVELUP_ROW_HEIGHT - DAILY_LEVELUP_AVATAR_SIZE) // 2
    canvas.alpha_composite(
        ring_img,
        dest=(_AVATAR_LEFT_X - CARD_AVATAR_RING_PADDING, avatar_y - CARD_AVATAR_RING_PADDING),
    )
    canvas.alpha_composite(_prepare_avatar_sprite(avatar=avatar), dest=(_AVATAR_LEFT_X, avatar_y))

    # Right column: measure first so even oversized synthetic level numbers never collide with names.
    old_prefix = f"{row.old_level} ->"
    new_text = str(row.new_level)
    old_font, new_font = _fit_level_fonts(
        old_prefix=old_prefix,
        new_text=new_text,
        max_width=_LEVEL_MAX_WIDTH,
    )
    new_width = new_font.getlength(new_text)
    level_total_width = old_font.getlength(old_prefix) + _LEVEL_ARROW_GAP + new_width
    effective_name_max_width = min(_NAME_MAX_WIDTH, max(0.0, _LEVEL_RIGHT_X - level_total_width - 16 - _NAME_LEFT_X))

    # Middle column: `<display_name> (<char_name>)` sharing the same typographic baseline.
    fitted_display, char_suffix = fit_levelup_name_parts(
        user_id=row.user_id,
        display_name=row.display_name,
        char_name=row.char_name,
        display_font=display_font,
        char_font=char_font,
        max_width=effective_name_max_width,
    )
    draw.text(
        (_NAME_LEFT_X, baseline_y),
        fitted_display,
        font=display_font,
        fill=COLOR_CARD_TEXT_PRIMARY,
        anchor="ls",
    )
    if char_suffix:
        char_x = _NAME_LEFT_X + display_font.getlength(fitted_display)
        draw.text(
            (char_x, baseline_y),
            char_suffix,
            font=char_font,
            fill=COLOR_CARD_TEXT_SECONDARY,
            anchor="ls",
        )

    # Draw right-aligned `<old_level> -> <new_level>` with bold emphasis on `new_level`.
    draw.text(
        (_LEVEL_RIGHT_X, baseline_y),
        new_text,
        font=new_font,
        fill=COLOR_CARD_TEXT_PRIMARY,
        anchor="rs",
    )
    draw.text(
        (_LEVEL_RIGHT_X - new_width - _LEVEL_ARROW_GAP, baseline_y),
        old_prefix,
        font=old_font,
        fill=COLOR_CARD_TEXT_MUTED,
        anchor="rs",
    )


def render_daily_levelup_png(
    *,
    rows: Sequence[DailyLevelUpRow],
    avatars: Mapping[str, Image.Image] | None = None,
    embed_color: int = DAILY_LEVELUP_DEFAULT_EMBED_COLOR,
) -> bytes:
    """Renders up to 15 daily character level-ups into a rounded dark-card PNG graphic."""
    if not rows:
        raise ValueError("rows must not be empty")
    if len(rows) > DAILY_LEVELUP_PAGE_SIZE:
        raise ValueError(f"rows must contain at most {DAILY_LEVELUP_PAGE_SIZE} entries")

    width = DAILY_LEVELUP_IMAGE_WIDTH
    rows_top = DAILY_LEVELUP_TOP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING
    rows_height = len(rows) * DAILY_LEVELUP_ROW_HEIGHT
    height = rows_top + rows_height + DAILY_LEVELUP_BOTTOM_PADDING

    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # Top accent bar tinted with the server's configured embed color.
    draw.rectangle((0, 0, width - 1, DAILY_LEVELUP_TOP_ACCENT_HEIGHT - 1), fill=accent_rgba(embed_color=embed_color))

    # Top frame padding strip separating the accent bar from the first row.
    draw.rectangle((0, DAILY_LEVELUP_TOP_ACCENT_HEIGHT, width - 1, rows_top - 1), fill=COLOR_CARD_HEADER_BG)
    draw.line((0, rows_top - 1, width - 1, rows_top - 1), fill=COLOR_CARD_ROW_DIVIDER, width=1)

    display_font = load_card_font(size=_DISPLAY_NAME_FONT_SIZE, bold=True)
    char_font = load_card_font(size=_CHAR_NAME_FONT_SIZE, bold=False)
    baseline_offset = compute_centered_baseline_y(draw=draw, font=display_font, center_y=0)

    avatar_lookup = avatars or {}
    for row_index, row in enumerate(rows):
        _draw_levelup_row(
            canvas=canvas,
            draw=draw,
            row=row,
            avatar=avatar_lookup.get(str(row.user_id)),
            row_index=row_index,
            display_font=display_font,
            char_font=char_font,
            baseline_offset=baseline_offset,
        )

    # Bottom frame padding strip so rounded bottom corners never clip text or avatars.
    bottom_top = rows_top + rows_height
    draw.rectangle((0, bottom_top, width - 1, height - 1), fill=COLOR_CARD_HEADER_BG)
    draw.line((0, bottom_top, width - 1, bottom_top), fill=COLOR_CARD_ROW_DIVIDER, width=1)

    apply_rounded_card_frame(
        canvas=canvas,
        width=width,
        height=height,
        radius=DAILY_LEVELUP_CARD_RADIUS,
    )
    return encode_png_bytes(image=canvas)


def build_daily_levelup_filename(*, page: int = 0) -> str:
    """Builds the PNG attachment filename for a zero-indexed daily level-up page."""
    if page < 0:
        raise ValueError("page must be non-negative")
    return f"{DAILY_LEVELUP_IMAGE_FILENAME_PREFIX}_p{page + 1}.png"


async def build_daily_levelup_image_file(
    *,
    rows: Sequence[DailyLevelUpRow],
    embed_color: int = DAILY_LEVELUP_DEFAULT_EMBED_COLOR,
    page: int = 0,
    filename: str | None = None,
) -> discord.File | None:
    """Downloads row avatars concurrently and renders a daily level-up table `discord.File`."""
    if page < 0:
        raise ValueError("page must be non-negative")
    if len(rows) > DAILY_LEVELUP_PAGE_SIZE:
        raise ValueError(f"rows must contain at most {DAILY_LEVELUP_PAGE_SIZE} entries")
    if not rows:
        return None

    # Deduplicate candidate avatar URLs by user ID so multi-character users only download once.
    avatar_urls_by_key: dict[str, tuple[str, ...]] = {
        str(row.user_id): row.avatar_urls for row in rows if row.avatar_urls
    }

    avatars: dict[str, Image.Image] = {}
    if avatar_urls_by_key:
        try:
            avatars = await fetch_circular_avatars(
                avatar_urls_by_key=avatar_urls_by_key,
                size=DAILY_LEVELUP_AVATAR_SIZE,
            )
        except Exception:
            logger.warning("Failed to fetch daily level-up avatars; falling back to silhouette badges", exc_info=True)
            avatars = {}

    # Offload CPU-bound Pillow drawing and PNG compression to a worker thread.
    try:
        png_bytes = await asyncio.to_thread(
            render_daily_levelup_png,
            rows=rows,
            avatars=avatars,
            embed_color=embed_color,
        )
    except Exception:
        logger.warning("Failed to render daily level-up PNG graphic", exc_info=True)
        return None

    resolved_filename = (
        filename.strip() if filename is not None and filename.strip() else build_daily_levelup_filename(page=page)
    )
    return discord.File(io.BytesIO(png_bytes), filename=resolved_filename)
