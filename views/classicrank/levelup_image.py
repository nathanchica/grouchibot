import asyncio
import io
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Final, Literal

import discord
from PIL import Image, ImageDraw, ImageOps

from data.server_config.constants import DEFAULT_EMBED_COLOR
from utils.avatars import fetch_circular_avatars
from utils.text import normalize_single_line
from utils.validation import require_non_negative_int, require_positive_int
from views.card_image import (
    CARD_AVATAR_RING_PADDING,
    COLOR_CARD_AVATAR_RING_DEFAULT,
    COLOR_CARD_HEADER_BG,
    COLOR_CARD_HEADER_BORDER,
    COLOR_CARD_ROW_DIVIDER,
    COLOR_CARD_ROW_EVEN,
    COLOR_CARD_ROW_ODD,
    COLOR_CARD_TEXT_MUTED,
    COLOR_CARD_TEXT_PRIMARY,
    COLOR_CARD_TEXT_SECONDARY,
    CardFontStack,
    FontType,
    TextMeasurer,
    accent_rgba,
    apply_rounded_card_frame,
    build_fallback_silhouette_avatar,
    compute_centered_baseline_y,
    draw_text_with_fallback,
    encode_png_bytes,
    get_circle_ring,
    load_card_font,
    load_card_font_stack,
    normalize_circle_sprite,
    sanitize_text_for_font_stack,
    truncate_text_to_width,
)

logger = logging.getLogger(__name__)

DAILY_LEVELUP_SINGLE_COL_MAX_ROWS: Final[int] = 15
DAILY_LEVELUP_TWO_COL_MAX_ROWS: Final[int] = 30
DAILY_LEVELUP_PAGE_SIZE: Final[int] = DAILY_LEVELUP_TWO_COL_MAX_ROWS
DAILY_LEVELUP_IMAGE_WIDTH: Final[int] = 720
DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH: Final[int] = 1280
DAILY_LEVELUP_AVATAR_SIZE: Final[int] = 36
DAILY_LEVELUP_TWO_COL_AVATAR_SIZE: Final[int] = 32
DAILY_LEVELUP_CARD_RADIUS: Final[int] = 16
DAILY_LEVELUP_ACCENT_HEIGHT: Final[int] = 5
DAILY_LEVELUP_TOP_PADDING: Final[int] = 8
DAILY_LEVELUP_ROW_HEIGHT: Final[int] = 52
DAILY_LEVELUP_TWO_COL_ROW_HEIGHT: Final[int] = 46
DAILY_LEVELUP_BOTTOM_PADDING: Final[int] = 8
DAILY_LEVELUP_IMAGE_FILENAME_PREFIX: Final[str] = "daily_levelups"
DAILY_LEVELUP_EMBED_TITLE: Final[str] = "Happy Daily Reset!"
DAILY_LEVELUP_DEFAULT_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
DAILY_LEVELUP_MIN_STREAK_DISPLAY: Final[int] = 2
DAILY_LEVELUP_MAX_STREAK_DISPLAY: Final[int] = 99
# Bundled Twemoji U+1F525 fire icon (CC-BY 4.0) for crisp color emoji rendering in Pillow cards.
DAILY_LEVELUP_STREAK_ICON_PATH: Final[Path] = (
    Path(__file__).resolve().parents[2] / "assets" / "images" / "twemoji-fire.png"
)
COLOR_LEVELUP_STREAK_TEXT: Final[tuple[int, int, int, int]] = (249, 178, 72, 255)

_AVATAR_LEFT_X: Final[int] = 24
_NAME_LEFT_X: Final[int] = _AVATAR_LEFT_X + DAILY_LEVELUP_AVATAR_SIZE + 16
_NAME_MAX_WIDTH: Final[int] = 468
_LEVEL_RIGHT_X: Final[int] = 696
_LEVEL_MAX_WIDTH: Final[int] = 132
_LEVEL_ARROW_GAP: Final[int] = 6
_STREAK_ICON_TEXT_GAP: Final[int] = 2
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
_TWO_COL_LEVEL_FONT_SIZE_STEPS: Final[tuple[tuple[int, int], ...]] = (
    (16, 20),
    (15, 18),
    (14, 17),
    (13, 15),
    (12, 14),
    (10, 12),
)


class DailyLevelUpAccentEdge(StrEnum):
    """Edge where the server embed color accent bar is drawn on a level-up card."""

    TOP = "top"
    BOTTOM = "bottom"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class DailyLevelUpRow:
    """Single character level-up entry rendered in a daily reset announcement card."""

    user_id: int
    display_name: str
    char_name: str
    old_level: int
    new_level: int
    avatar_urls: tuple[str, ...] = ()
    fallback_name: str | None = None
    streak_days: int = 0

    def __post_init__(self) -> None:
        require_non_negative_int(value=self.streak_days, name="streak_days")


@dataclass(frozen=True, slots=True)
class _LevelUpLayoutSpec:
    """Column geometry and font sizes for either the 1-column or 2-column card variant."""

    columns: Literal[1, 2]
    image_width: int
    column_width: int
    row_height: int
    avatar_size: int
    avatar_left_x: int
    name_left_x: int
    name_max_width: int
    name_level_gap: int
    level_right_x: int
    level_max_width: int
    display_font_size: int
    char_font_size: int
    streak_font_size: int
    streak_icon_height: int
    streak_level_gap: int
    level_font_size_steps: tuple[tuple[int, int], ...]


_SINGLE_COL_LAYOUT: Final[_LevelUpLayoutSpec] = _LevelUpLayoutSpec(
    columns=1,
    image_width=DAILY_LEVELUP_IMAGE_WIDTH,
    column_width=DAILY_LEVELUP_IMAGE_WIDTH,
    row_height=DAILY_LEVELUP_ROW_HEIGHT,
    avatar_size=DAILY_LEVELUP_AVATAR_SIZE,
    avatar_left_x=_AVATAR_LEFT_X,
    name_left_x=_NAME_LEFT_X,
    name_max_width=_NAME_MAX_WIDTH,
    name_level_gap=16,
    level_right_x=_LEVEL_RIGHT_X,
    level_max_width=_LEVEL_MAX_WIDTH,
    display_font_size=_DISPLAY_NAME_FONT_SIZE,
    char_font_size=_CHAR_NAME_FONT_SIZE,
    streak_font_size=17,
    streak_icon_height=18,
    streak_level_gap=14,
    level_font_size_steps=_LEVEL_FONT_SIZE_STEPS,
)

_TWO_COL_LAYOUT: Final[_LevelUpLayoutSpec] = _LevelUpLayoutSpec(
    columns=2,
    image_width=DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH,
    column_width=DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH // 2,
    row_height=DAILY_LEVELUP_TWO_COL_ROW_HEIGHT,
    avatar_size=DAILY_LEVELUP_TWO_COL_AVATAR_SIZE,
    avatar_left_x=20,
    name_left_x=64,
    name_max_width=426,
    name_level_gap=14,
    level_right_x=620,
    level_max_width=116,
    display_font_size=18,
    char_font_size=17,
    streak_font_size=15,
    streak_icon_height=16,
    streak_level_gap=12,
    level_font_size_steps=_TWO_COL_LEVEL_FONT_SIZE_STEPS,
)


def _get_layout_spec(*, columns: Literal[1, 2]) -> _LevelUpLayoutSpec:
    """Returns the geometry spec matching a resolved 1-column or 2-column layout."""
    return _SINGLE_COL_LAYOUT if columns == 1 else _TWO_COL_LAYOUT


@lru_cache(maxsize=8)
def _load_levelup_streak_icon(*, icon_path: Path, target_height: int) -> Image.Image | None:
    """Loads, trims transparent padding from, and scales the Twemoji flame icon to `target_height`."""
    require_positive_int(value=target_height, name="target_height")
    try:
        with Image.open(icon_path) as opened:
            rgba = opened.convert("RGBA")
    except OSError:
        logger.warning("Failed to load daily level-up streak icon at %s", icon_path, exc_info=True)
        return None

    # Trim transparent margins so the flame aligns flush with streak digits without invisible side gaps.
    visible_bounds = rgba.getchannel("A").getbbox()
    if visible_bounds is None:
        logger.warning("Daily level-up streak icon has no visible pixels: %s", icon_path)
        return None

    trimmed_icon = rgba.crop(visible_bounds)
    aspect_width = max(1, round(trimmed_icon.width * (target_height / trimmed_icon.height)))
    return ImageOps.contain(trimmed_icon, (aspect_width, target_height), method=Image.Resampling.LANCZOS)


def _compute_streak_icon_baseline_offset(
    *,
    draw: ImageDraw.ImageDraw,
    streak_font: FontType,
    icon_height: int,
) -> int:
    """Returns the vertical offset from text baseline to top of the flame icon for optical alignment."""
    try:
        # Center the flame vertically on the streak digits, nudged 1px up so the flame tip feels natural.
        bbox = draw.textbbox((0, 0), "09", font=streak_font, anchor="ls")
        digit_mid_y = (bbox[1] + bbox[3]) / 2
        return round(digit_mid_y - icon_height / 2) - 1
    except (AttributeError, ValueError):
        return -icon_height + 2


def _fit_level_fonts(
    *,
    old_prefix: str,
    new_text: str,
    max_width: float,
    font_size_steps: Sequence[tuple[int, int]] = _LEVEL_FONT_SIZE_STEPS,
) -> tuple[FontType, FontType]:
    """Selects paired regular/bold fonts for `<old_level> ->` and `<new_level>` within `max_width`."""
    for old_size, new_size in font_size_steps:
        old_font = load_card_font(size=old_size, bold=False)
        new_font = load_card_font(size=new_size, bold=True)
        total_width = old_font.getlength(old_prefix) + _LEVEL_ARROW_GAP + new_font.getlength(new_text)
        if total_width <= max_width:
            return old_font, new_font
    smallest_old, smallest_new = font_size_steps[-1]
    return load_card_font(size=smallest_old, bold=False), load_card_font(size=smallest_new, bold=True)


def _prepare_avatar_sprite(*, avatar: Image.Image | None, size: int) -> Image.Image:
    """Normalizes a pre-fetched avatar to circular RGBA at `size` or falls back to a silhouette badge."""
    if avatar is None:
        return build_fallback_silhouette_avatar(size=size)
    return normalize_circle_sprite(image=avatar, size=size)


def _draw_levelup_row(
    *,
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    row: DailyLevelUpRow,
    avatar: Image.Image | None,
    layout: _LevelUpLayoutSpec,
    rows_top: int,
    row_index: int,
    col_index: int,
    display_font: CardFontStack,
    char_font: CardFontStack,
    streak_font: FontType,
    streak_icon: Image.Image | None,
    streak_icon_baseline_offset: int,
    baseline_offset: int,
) -> None:
    """Draws one character level-up entry inside the given `(col_index, row_index)` slot."""
    row_y = rows_top + row_index * layout.row_height
    row_center_y = row_y + layout.row_height // 2
    baseline_y = row_center_y + baseline_offset

    col_x = col_index * layout.column_width
    avatar_left_x = col_x + layout.avatar_left_x
    name_left_x = col_x + layout.name_left_x
    level_right_x = col_x + layout.level_right_x

    # Left column of slot: circular Discord server avatar inside a subtle ring border.
    ring_img = get_circle_ring(size=layout.avatar_size, color=COLOR_CARD_AVATAR_RING_DEFAULT)
    avatar_y = row_y + (layout.row_height - layout.avatar_size) // 2
    canvas.alpha_composite(
        ring_img,
        dest=(avatar_left_x - CARD_AVATAR_RING_PADDING, avatar_y - CARD_AVATAR_RING_PADDING),
    )
    canvas.alpha_composite(
        _prepare_avatar_sprite(avatar=avatar, size=layout.avatar_size),
        dest=(avatar_left_x, avatar_y),
    )

    # Right side of slot: measure level text and optional streak badge first so names never collide.
    old_prefix = f"{row.old_level} ->"
    new_text = str(row.new_level)
    old_font, new_font = _fit_level_fonts(
        old_prefix=old_prefix,
        new_text=new_text,
        max_width=layout.level_max_width,
        font_size_steps=layout.level_font_size_steps,
    )
    new_width = new_font.getlength(new_text)
    level_total_width = old_font.getlength(old_prefix) + _LEVEL_ARROW_GAP + new_width

    streak_label = format_levelup_streak_label(streak_days=row.streak_days)
    streak_text_width = streak_font.getlength(streak_label) if streak_label is not None else 0.0
    streak_total_width = 0.0
    if streak_label is not None:
        icon_footprint = (streak_icon.width + _STREAK_ICON_TEXT_GAP) if streak_icon is not None else 0
        streak_total_width = layout.streak_level_gap + icon_footprint + streak_text_width

    right_block_width = level_total_width + streak_total_width
    effective_name_max_width = min(
        layout.name_max_width,
        max(0.0, level_right_x - right_block_width - layout.name_level_gap - name_left_x),
    )

    # Middle of slot: `<display_name> (<char_name>)` sharing one baseline with per-character font fallback.
    fitted_display, char_suffix = fit_levelup_name_parts(
        user_id=row.user_id,
        display_name=row.display_name,
        char_name=row.char_name,
        display_font=display_font,
        char_font=char_font,
        max_width=effective_name_max_width,
        fallback_name=row.fallback_name,
    )
    draw_text_with_fallback(
        draw=draw,
        xy=(name_left_x, baseline_y),
        text=fitted_display,
        font_stack=display_font,
        fill=COLOR_CARD_TEXT_PRIMARY,
        anchor="ls",
    )
    if char_suffix:
        char_x = name_left_x + display_font.getlength(fitted_display)
        draw_text_with_fallback(
            draw=draw,
            xy=(char_x, baseline_y),
            text=char_suffix,
            font_stack=char_font,
            fill=COLOR_CARD_TEXT_SECONDARY,
            anchor="ls",
        )

    # Draw optional `<flame><num_days>` streak in warm amber to the left of `<old_level> -> <new_level>`.
    if streak_label is not None:
        streak_right_x = level_right_x - level_total_width - layout.streak_level_gap
        draw.text(
            (streak_right_x, baseline_y),
            streak_label,
            font=streak_font,
            fill=COLOR_LEVELUP_STREAK_TEXT,
            anchor="rs",
        )
        if streak_icon is not None:
            icon_x = round(streak_right_x - streak_text_width - _STREAK_ICON_TEXT_GAP - streak_icon.width)
            icon_y = baseline_y + streak_icon_baseline_offset
            canvas.alpha_composite(streak_icon, dest=(icon_x, icon_y))

    # Draw right-aligned `<old_level> -> <new_level>` with bold emphasis on `new_level`.
    draw.text(
        (level_right_x, baseline_y),
        new_text,
        font=new_font,
        fill=COLOR_CARD_TEXT_PRIMARY,
        anchor="rs",
    )
    draw.text(
        (level_right_x - new_width - _LEVEL_ARROW_GAP, baseline_y),
        old_prefix,
        font=old_font,
        fill=COLOR_CARD_TEXT_MUTED,
        anchor="rs",
    )


def clear_levelup_image_caches() -> None:
    """Clears cached daily level-up streak icon sprites."""
    _load_levelup_streak_icon.cache_clear()


def format_levelup_streak_label(*, streak_days: int) -> str | None:
    """Formats a character's consecutive level-up day count, returning `None` under 2 days and `99+` over 99."""
    validated_streak_days = require_non_negative_int(value=streak_days, name="streak_days")
    if validated_streak_days < DAILY_LEVELUP_MIN_STREAK_DISPLAY:
        return None
    if validated_streak_days > DAILY_LEVELUP_MAX_STREAK_DISPLAY:
        return f"{DAILY_LEVELUP_MAX_STREAK_DISPLAY}+"
    return str(validated_streak_days)


def resolve_levelup_accent_edge(*, page: int, total_pages: int) -> DailyLevelUpAccentEdge:
    """Selects top accent for the first/only card, bottom for the last card, and none for middle cards."""
    if total_pages < 1:
        raise ValueError("total_pages must be positive")
    if page < 0 or page >= total_pages:
        raise ValueError("page must satisfy 0 <= page < total_pages")
    if page == 0:
        return DailyLevelUpAccentEdge.TOP
    if page == total_pages - 1:
        return DailyLevelUpAccentEdge.BOTTOM
    return DailyLevelUpAccentEdge.NONE


def resolve_levelup_column_count(
    *,
    row_count: int,
    columns: Literal[1, 2] | None = None,
) -> Literal[1, 2]:
    """Validates `row_count` and chooses 1-column or 2-column card layout."""
    if row_count <= 0:
        raise ValueError("rows must not be empty")
    if columns is None:
        if row_count > DAILY_LEVELUP_PAGE_SIZE:
            raise ValueError(f"rows must contain at most {DAILY_LEVELUP_PAGE_SIZE} entries")
        return 2 if row_count > DAILY_LEVELUP_SINGLE_COL_MAX_ROWS else 1
    if columns == 1:
        if row_count > DAILY_LEVELUP_SINGLE_COL_MAX_ROWS:
            raise ValueError(f"single-column layout supports at most {DAILY_LEVELUP_SINGLE_COL_MAX_ROWS} entries")
        return 1
    if columns == 2:
        if row_count > DAILY_LEVELUP_TWO_COL_MAX_ROWS:
            raise ValueError(f"rows must contain at most {DAILY_LEVELUP_TWO_COL_MAX_ROWS} entries")
        return 2
    raise ValueError("columns must be 1 or 2")


def fit_levelup_name_parts(
    *,
    user_id: int,
    display_name: str,
    char_name: str,
    display_font: TextMeasurer,
    char_font: TextMeasurer,
    max_width: float = _NAME_MAX_WIDTH,
    fallback_name: str | None = None,
) -> tuple[str, str]:
    """Formats `<display_name>` and ` (<char_name>)`, truncating `display_name` first to preserve the character name."""
    clean_display = normalize_single_line(text=display_name) or ""
    clean_char = normalize_single_line(text=char_name) or "Unknown"

    # Strip or degrade glyphs unsupported by the loaded font stack so tofu boxes never appear on cards.
    if isinstance(display_font, CardFontStack):
        clean_display = (
            sanitize_text_for_font_stack(
                text=clean_display,
                font_stack=display_font,
                fallback_text=fallback_name,
            )
            or f"User {user_id}"
        )
    else:
        normalized_fallback = normalize_single_line(text=fallback_name) if fallback_name is not None else None
        clean_display = clean_display or normalized_fallback or f"User {user_id}"
    if isinstance(char_font, CardFontStack):
        clean_char = sanitize_text_for_font_stack(text=clean_char, font_stack=char_font) or "Unknown"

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


def render_daily_levelup_png(
    *,
    rows: Sequence[DailyLevelUpRow],
    avatars: Mapping[str, Image.Image] | None = None,
    embed_color: int = DAILY_LEVELUP_DEFAULT_EMBED_COLOR,
    columns: Literal[1, 2] | None = None,
    accent_edge: DailyLevelUpAccentEdge = DailyLevelUpAccentEdge.TOP,
) -> bytes:
    """Renders up to 30 daily character level-ups into a 1-column or 2-column dark-card PNG graphic."""
    resolved_columns = resolve_levelup_column_count(row_count=len(rows), columns=columns)
    layout = _get_layout_spec(columns=resolved_columns)

    width = layout.image_width
    top_accent_height = DAILY_LEVELUP_ACCENT_HEIGHT if accent_edge is DailyLevelUpAccentEdge.TOP else 0
    bottom_accent_height = DAILY_LEVELUP_ACCENT_HEIGHT if accent_edge is DailyLevelUpAccentEdge.BOTTOM else 0
    rows_top = top_accent_height + DAILY_LEVELUP_TOP_PADDING
    rows_per_col = len(rows) if resolved_columns == 1 else math.ceil(len(rows) / 2)
    rows_height = rows_per_col * layout.row_height
    bottom_top = rows_top + rows_height
    bottom_accent_top = bottom_top + DAILY_LEVELUP_BOTTOM_PADDING
    height = bottom_accent_top + bottom_accent_height

    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # Top accent bar tinted with the server's configured embed color on the first (or only) card.
    if top_accent_height > 0:
        draw.rectangle((0, 0, width - 1, top_accent_height - 1), fill=accent_rgba(embed_color=embed_color))

    # Top frame padding strip separating the top edge or accent bar from the first row.
    draw.rectangle((0, top_accent_height, width - 1, rows_top - 1), fill=COLOR_CARD_HEADER_BG)
    draw.line((0, rows_top - 1, width - 1, rows_top - 1), fill=COLOR_CARD_ROW_DIVIDER, width=1)

    # Draw alternating full-width row stripes first so both columns share clean horizontal dividers.
    for row_index in range(rows_per_col):
        row_y = rows_top + row_index * layout.row_height
        row_bottom = row_y + layout.row_height
        row_bg = COLOR_CARD_ROW_EVEN if row_index % 2 == 0 else COLOR_CARD_ROW_ODD
        draw.rectangle((0, row_y, width - 1, row_bottom - 1), fill=row_bg)
        if row_index > 0:
            draw.line((0, row_y, width - 1, row_y), fill=COLOR_CARD_ROW_DIVIDER, width=1)

    # Draw entries column-major (fill left column top-to-bottom, then right column top-to-bottom).
    display_font = load_card_font_stack(size=layout.display_font_size, bold=True)
    char_font = load_card_font_stack(size=layout.char_font_size, bold=False)
    streak_font = load_card_font(size=layout.streak_font_size, bold=True)
    # Only load the flame sprite when at least one row on this page has a visible 2+ day streak.
    has_visible_streak = any(row.streak_days >= DAILY_LEVELUP_MIN_STREAK_DISPLAY for row in rows)
    streak_icon = (
        _load_levelup_streak_icon(
            icon_path=DAILY_LEVELUP_STREAK_ICON_PATH,
            target_height=layout.streak_icon_height,
        )
        if has_visible_streak
        else None
    )
    streak_icon_baseline_offset = (
        _compute_streak_icon_baseline_offset(
            draw=draw,
            streak_font=streak_font,
            icon_height=streak_icon.height,
        )
        if streak_icon is not None
        else 0
    )
    baseline_offset = compute_centered_baseline_y(draw=draw, font=display_font.primary_font, center_y=0)

    avatar_lookup = avatars or {}
    for idx, row in enumerate(rows):
        col_index = 0 if idx < rows_per_col else 1
        row_index = idx if col_index == 0 else idx - rows_per_col
        _draw_levelup_row(
            canvas=canvas,
            draw=draw,
            row=row,
            avatar=avatar_lookup.get(str(row.user_id)),
            layout=layout,
            rows_top=rows_top,
            row_index=row_index,
            col_index=col_index,
            display_font=display_font,
            char_font=char_font,
            streak_font=streak_font,
            streak_icon=streak_icon,
            streak_icon_baseline_offset=streak_icon_baseline_offset,
            baseline_offset=baseline_offset,
        )

    # Subtle vertical divider separating the left and right columns in 2-column mode.
    if resolved_columns == 2:
        draw.line(
            (layout.column_width, rows_top, layout.column_width, bottom_top - 1),
            fill=COLOR_CARD_HEADER_BORDER,
            width=1,
        )

    # Bottom frame padding strip so rounded bottom corners never clip text or avatars.
    draw.rectangle((0, bottom_top, width - 1, bottom_accent_top - 1), fill=COLOR_CARD_HEADER_BG)
    draw.line((0, bottom_top, width - 1, bottom_top), fill=COLOR_CARD_ROW_DIVIDER, width=1)

    # Bottom accent bar tinted with the server's configured embed color on the last card of a multi-page post.
    if bottom_accent_height > 0:
        draw.rectangle(
            (0, bottom_accent_top, width - 1, height - 1),
            fill=accent_rgba(embed_color=embed_color),
        )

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
    columns: Literal[1, 2] | None = None,
    accent_edge: DailyLevelUpAccentEdge = DailyLevelUpAccentEdge.TOP,
) -> discord.File | None:
    """Downloads row avatars concurrently and renders a daily level-up table `discord.File`."""
    if page < 0:
        raise ValueError("page must be non-negative")
    if not rows:
        return None
    resolved_columns = resolve_levelup_column_count(row_count=len(rows), columns=columns)
    layout = _get_layout_spec(columns=resolved_columns)

    # Deduplicate candidate avatar URLs by user ID so multi-character users only download once.
    avatar_urls_by_key: dict[str, tuple[str, ...]] = {
        str(row.user_id): row.avatar_urls for row in rows if row.avatar_urls
    }

    avatars: dict[str, Image.Image] = {}
    if avatar_urls_by_key:
        try:
            avatars = await fetch_circular_avatars(
                avatar_urls_by_key=avatar_urls_by_key,
                size=layout.avatar_size,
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
            columns=resolved_columns,
            accent_edge=accent_edge,
        )
    except Exception:
        logger.warning("Failed to render daily level-up PNG graphic", exc_info=True)
        return None

    resolved_filename = (
        filename.strip() if filename is not None and filename.strip() else build_daily_levelup_filename(page=page)
    )
    return discord.File(io.BytesIO(png_bytes), filename=resolved_filename)
