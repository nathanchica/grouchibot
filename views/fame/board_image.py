import asyncio
import io
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import discord
from PIL import Image, ImageDraw

from domain.fame.models import UserFameTotalEntry, UserFameTotalsPage
from utils.avatars import extract_asset_url, fetch_circular_avatars
from utils.text import normalize_single_line
from utils.user import ResolvedUserProfile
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
    COLOR_CARD_TITLE_DIVIDER,
    FontType,
    accent_rgba,
    apply_rounded_card_frame,
    build_fallback_initials_avatar,
    draw_text_with_fallback,
    encode_png_bytes,
    extract_fallback_initial,
    get_circle_ring,
    load_card_font,
    load_card_font_stack,
    normalize_circle_sprite,
    sanitize_text_for_font_stack,
)
from views.card_image import (
    truncate_text_to_width as _truncate_text_to_width,
)
from views.fame.formatting import (
    FAME_BOARD_PAGE_SIZE,
    FAME_EMBED_COLOR,
    build_fame_board_table_embed,
)

logger = logging.getLogger(__name__)

FAME_BOARD_IMAGE_WIDTH: Final[int] = 720
FAME_BOARD_AVATAR_SIZE: Final[int] = 40
FAME_BOARD_CARD_RADIUS: Final[int] = 16
FAME_BOARD_TOP_ACCENT_HEIGHT: Final[int] = 5
FAME_BOARD_TITLE_HEIGHT: Final[int] = 64
FAME_BOARD_HEADER_HEIGHT: Final[int] = 40
FAME_BOARD_ROW_HEIGHT: Final[int] = 56
FAME_BOARD_BOTTOM_PADDING: Final[int] = 10
FAME_BOARD_IMAGE_FILENAME_PREFIX: Final[str] = "fame_board"

_GUILD_ICON_KEY: Final[str] = "__guild_icon__"
_AVATAR_RING_PADDING: Final[int] = CARD_AVATAR_RING_PADDING
_TITLE_LEFT_X: Final[int] = 22
_TITLE_TEXT_NO_ICON_X: Final[int] = 24
_RANK_CENTER_X: Final[int] = 42
_AVATAR_LEFT_X: Final[int] = 76
_NAME_LEFT_X: Final[int] = 132
_NAME_MAX_WIDTH: Final[int] = 296
_FAME_RIGHT_X: Final[int] = 556
_FAME_MAX_WIDTH: Final[int] = 116
_DELTA_RIGHT_X: Final[int] = 696
_DELTA_MAX_TEXT_WIDTH: Final[int] = 124

_COLOR_HEADER_BG: Final[tuple[int, int, int, int]] = COLOR_CARD_HEADER_BG
_COLOR_TITLE_DIVIDER: Final[tuple[int, int, int, int]] = COLOR_CARD_TITLE_DIVIDER
_COLOR_HEADER_TEXT: Final[tuple[int, int, int, int]] = COLOR_CARD_TEXT_MUTED
_COLOR_HEADER_BORDER: Final[tuple[int, int, int, int]] = COLOR_CARD_HEADER_BORDER
_COLOR_ROW_EVEN: Final[tuple[int, int, int, int]] = COLOR_CARD_ROW_EVEN
_COLOR_ROW_ODD: Final[tuple[int, int, int, int]] = COLOR_CARD_ROW_ODD
_COLOR_ROW_DIVIDER: Final[tuple[int, int, int, int]] = COLOR_CARD_ROW_DIVIDER
_COLOR_NAME_TEXT: Final[tuple[int, int, int, int]] = COLOR_CARD_TEXT_PRIMARY
_COLOR_FAME_NEGATIVE: Final[tuple[int, int, int, int]] = (242, 139, 148, 255)
_COLOR_MUTED_RANK: Final[tuple[int, int, int, int]] = COLOR_CARD_TEXT_MUTED
_COLOR_AVATAR_RING_DEFAULT: Final[tuple[int, int, int, int]] = COLOR_CARD_AVATAR_RING_DEFAULT
_COLOR_DELTA_POS: Final[tuple[int, int, int, int]] = (87, 227, 137, 255)
_COLOR_DELTA_NEG: Final[tuple[int, int, int, int]] = (245, 115, 123, 255)
_COLOR_DELTA_ZERO: Final[tuple[int, int, int, int]] = COLOR_CARD_TEXT_MUTED

_MEDAL_COLORS: Final[dict[int, tuple[int, int, int]]] = {
    1: (245, 198, 92),
    2: (212, 222, 238),
    3: (224, 148, 96),
}


@dataclass(slots=True)
class FameBoardPayload:
    """Rendered fame board optional Discord embed and optional attached PNG file."""

    embed: discord.Embed | None = None
    file: discord.File | None = None


def _get_avatar_ring(*, color: tuple[int, int, int, int]) -> Image.Image:
    """Builds a smooth 4x-supersampled circular ring image for avatar and icon borders."""
    return get_circle_ring(size=FAME_BOARD_AVATAR_SIZE, color=color)


def _fit_text_font(
    *,
    text: str,
    max_width: int,
    start_size: int,
    min_size: int = 12,
    bold: bool = True,
) -> FontType:
    """Selects the largest font between `min_size` and `start_size` whose rendered width fits `max_width`."""
    for size in range(start_size, min_size - 1, -1):
        font = load_card_font(size=size, bold=bold)
        if font.getlength(text) <= max_width:
            return font
    return load_card_font(size=min_size, bold=bold)


def _extract_fallback_initial(*, display_name: str) -> str:
    """Extracts the uppercase first ASCII alphanumeric character from `display_name`, or `?`."""
    return extract_fallback_initial(display_name=display_name)


def _build_fallback_avatar(*, user_id: int, display_name: str) -> Image.Image:
    """Renders a crisp circular initials badge when a user's avatar image is unavailable."""
    return build_fallback_initials_avatar(
        user_id=user_id,
        display_name=display_name,
        size=FAME_BOARD_AVATAR_SIZE,
        font=load_card_font(size=19, bold=True),
    )


def _normalize_circle_sprite(*, image: Image.Image) -> Image.Image:
    """Converts `image` to a circular `(40, 40)` RGBA sprite."""
    return normalize_circle_sprite(image=image, size=FAME_BOARD_AVATAR_SIZE)


def _prepare_avatar_sprite(
    *,
    user_id: int,
    display_name: str,
    avatar: Image.Image | None,
) -> Image.Image:
    """Normalizes a decoded avatar to circular `(40, 40)` RGBA or builds a fallback initials badge."""
    if avatar is None:
        return _build_fallback_avatar(user_id=user_id, display_name=display_name)
    return _normalize_circle_sprite(image=avatar)


def _draw_board_title(
    *,
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    guild_name: str | None,
    guild_icon: Image.Image | None,
    page: int,
    total_pages: int,
) -> None:
    """Draws the server icon, fame board title, and optional multi-page indicator."""
    top = FAME_BOARD_TOP_ACCENT_HEIGHT
    bottom = top + FAME_BOARD_TITLE_HEIGHT
    center_y = top + FAME_BOARD_TITLE_HEIGHT // 2

    draw.rectangle((0, top, FAME_BOARD_IMAGE_WIDTH - 1, bottom - 1), fill=_COLOR_HEADER_BG)
    draw.line((0, bottom - 1, FAME_BOARD_IMAGE_WIDTH - 1, bottom - 1), fill=_COLOR_TITLE_DIVIDER, width=1)

    if guild_icon is not None:
        icon_y = top + (FAME_BOARD_TITLE_HEIGHT - FAME_BOARD_AVATAR_SIZE) // 2
        ring_img = _get_avatar_ring(color=_COLOR_AVATAR_RING_DEFAULT)
        canvas.alpha_composite(ring_img, dest=(_TITLE_LEFT_X - _AVATAR_RING_PADDING, icon_y - _AVATAR_RING_PADDING))
        canvas.alpha_composite(_normalize_circle_sprite(image=guild_icon), dest=(_TITLE_LEFT_X, icon_y))
        title_x = _AVATAR_LEFT_X
    else:
        title_x = _TITLE_TEXT_NO_ICON_X

    normalized_guild = normalize_single_line(text=guild_name) if guild_name is not None else None
    title_font = load_card_font_stack(size=23, bold=True)
    if normalized_guild is not None:
        safe_guild = sanitize_text_for_font_stack(text=normalized_guild, font_stack=title_font)
        title_text = f"Fame Board for {safe_guild}" if safe_guild else "Fame Board"
    else:
        title_text = "Fame Board"

    title_max_width = _DELTA_RIGHT_X - title_x
    if total_pages > 1:
        page_text = f"Page {page + 1} of {total_pages}"
        page_font = load_card_font(size=15, bold=True)
        draw.text((_DELTA_RIGHT_X, center_y), page_text, font=page_font, fill=_COLOR_HEADER_TEXT, anchor="rm")
        title_max_width = max(0, _DELTA_RIGHT_X - math.ceil(page_font.getlength(page_text)) - 16 - title_x)

    fitted_title = _truncate_text_to_width(text=title_text, font=title_font, max_width=title_max_width)
    draw_text_with_fallback(
        draw=draw,
        xy=(title_x, center_y),
        text=fitted_title,
        font_stack=title_font,
        fill=_COLOR_NAME_TEXT,
        anchor="lm",
    )


def _draw_board_header(*, draw: ImageDraw.ImageDraw) -> None:
    """Draws the table header row and bottom divider."""
    top = FAME_BOARD_TOP_ACCENT_HEIGHT + FAME_BOARD_TITLE_HEIGHT
    bottom = top + FAME_BOARD_HEADER_HEIGHT
    draw.rectangle((0, top, FAME_BOARD_IMAGE_WIDTH - 1, bottom - 1), fill=_COLOR_HEADER_BG)
    draw.line((0, bottom - 1, FAME_BOARD_IMAGE_WIDTH - 1, bottom - 1), fill=_COLOR_HEADER_BORDER, width=1)

    header_font = load_card_font(size=16, bold=True)
    center_y = top + FAME_BOARD_HEADER_HEIGHT // 2
    draw.text((_RANK_CENTER_X, center_y), "#", font=header_font, fill=_COLOR_HEADER_TEXT, anchor="mm")
    draw.text((_AVATAR_LEFT_X, center_y), "Name", font=header_font, fill=_COLOR_HEADER_TEXT, anchor="lm")
    draw.text((_FAME_RIGHT_X, center_y), "Fame", font=header_font, fill=_COLOR_HEADER_TEXT, anchor="rm")
    draw.text((_DELTA_RIGHT_X, center_y), "Past 7d", font=header_font, fill=_COLOR_HEADER_TEXT, anchor="rm")


def _draw_board_row(
    *,
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    entry: UserFameTotalEntry,
    display_name: str,
    avatar: Image.Image | None,
    row_index: int,
    rank: int,
    fallback_name: str | None = None,
) -> None:
    """Draws a single ranked member row onto `canvas` and `draw`."""
    rows_top = FAME_BOARD_TOP_ACCENT_HEIGHT + FAME_BOARD_TITLE_HEIGHT + FAME_BOARD_HEADER_HEIGHT
    row_y = rows_top + row_index * FAME_BOARD_ROW_HEIGHT
    row_bottom = row_y + FAME_BOARD_ROW_HEIGHT
    row_center_y = row_y + FAME_BOARD_ROW_HEIGHT // 2

    row_bg = _COLOR_ROW_EVEN if row_index % 2 == 0 else _COLOR_ROW_ODD

    draw.rectangle((0, row_y, FAME_BOARD_IMAGE_WIDTH - 1, row_bottom - 1), fill=row_bg)
    if row_index > 0:
        draw.line((0, row_y, FAME_BOARD_IMAGE_WIDTH - 1, row_y), fill=_COLOR_ROW_DIVIDER, width=1)

    # Rank (#)
    rank_color = (*_MEDAL_COLORS[rank], 255) if rank in _MEDAL_COLORS else _COLOR_MUTED_RANK
    rank_font = load_card_font(size=16 if rank >= 1000 else 20, bold=True)
    draw.text((_RANK_CENTER_X, row_center_y), f"#{rank}", font=rank_font, fill=rank_color, anchor="mm")

    # Resolve display name with per-character font fallback and username/ID fallback before building avatar initials.
    name_font = load_card_font_stack(size=22, bold=True)
    safe_name = (
        sanitize_text_for_font_stack(
            text=display_name,
            font_stack=name_font,
            fallback_text=fallback_name,
        )
        or f"User {entry.user_id}"
    )

    # Circular avatar with border ring
    ring_color = (*_MEDAL_COLORS[rank], 255) if rank in _MEDAL_COLORS else _COLOR_AVATAR_RING_DEFAULT
    ring_img = _get_avatar_ring(color=ring_color)
    avatar_y = row_y + (FAME_BOARD_ROW_HEIGHT - FAME_BOARD_AVATAR_SIZE) // 2
    canvas.alpha_composite(ring_img, dest=(_AVATAR_LEFT_X - _AVATAR_RING_PADDING, avatar_y - _AVATAR_RING_PADDING))

    sprite = _prepare_avatar_sprite(user_id=entry.user_id, display_name=safe_name, avatar=avatar)
    canvas.alpha_composite(sprite, dest=(_AVATAR_LEFT_X, avatar_y))

    # Draw resolved display name.
    fitted_name = _truncate_text_to_width(text=safe_name, font=name_font, max_width=_NAME_MAX_WIDTH)
    draw_text_with_fallback(
        draw=draw,
        xy=(_NAME_LEFT_X, row_center_y),
        text=fitted_name,
        font_stack=name_font,
        fill=_COLOR_NAME_TEXT,
        anchor="lm",
    )

    # Fame total
    fame_text = f"{entry.total_fame:,}"
    fame_font = _fit_text_font(text=fame_text, max_width=_FAME_MAX_WIDTH, start_size=23, min_size=14, bold=True)
    fame_color = _COLOR_NAME_TEXT if entry.total_fame >= 0 else _COLOR_FAME_NEGATIVE
    draw.text((_FAME_RIGHT_X, row_center_y), fame_text, font=fame_font, fill=fame_color, anchor="rm")

    # Past 7d delta (`+x`, `-x`, or `0`)
    if entry.delta > 0:
        delta_text = f"+{entry.delta:,}"
        delta_color = _COLOR_DELTA_POS
    elif entry.delta < 0:
        delta_text = f"{entry.delta:,}"
        delta_color = _COLOR_DELTA_NEG
    else:
        delta_text = "0"
        delta_color = _COLOR_DELTA_ZERO

    delta_font = _fit_text_font(
        text=delta_text,
        max_width=_DELTA_MAX_TEXT_WIDTH,
        start_size=21,
        min_size=13,
        bold=True,
    )
    draw.text((_DELTA_RIGHT_X, row_center_y), delta_text, font=delta_font, fill=delta_color, anchor="rm")


def render_fame_board_png(
    *,
    entries: Sequence[UserFameTotalEntry],
    display_names: Mapping[str, str] | None = None,
    avatars: Mapping[str, Image.Image] | None = None,
    embed_color: int = FAME_EMBED_COLOR,
    start_rank: int = 1,
    guild_name: str | None = None,
    guild_icon: Image.Image | None = None,
    page: int = 0,
    total_pages: int = 1,
    fallback_names: Mapping[str, str] | None = None,
) -> bytes:
    """Renders a fame leaderboard page as a crisp rounded PNG card with title, icon, avatars, and delta pills."""
    if not entries:
        raise ValueError("entries must not be empty")
    if start_rank < 1:
        raise ValueError("start_rank must be positive")
    if page < 0:
        raise ValueError("page must be non-negative")
    if total_pages < 1:
        raise ValueError("total_pages must be positive")

    width = FAME_BOARD_IMAGE_WIDTH
    height = (
        FAME_BOARD_TOP_ACCENT_HEIGHT
        + FAME_BOARD_TITLE_HEIGHT
        + FAME_BOARD_HEADER_HEIGHT
        + len(entries) * FAME_BOARD_ROW_HEIGHT
        + FAME_BOARD_BOTTOM_PADDING
    )
    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # Top accent bar
    draw.rectangle((0, 0, width - 1, FAME_BOARD_TOP_ACCENT_HEIGHT - 1), fill=accent_rgba(embed_color=embed_color))

    # Title banner (server icon, title, optional Page X of Y)
    _draw_board_title(
        canvas=canvas,
        draw=draw,
        guild_name=guild_name,
        guild_icon=guild_icon,
        page=page,
        total_pages=total_pages,
    )

    # Column header bar
    _draw_board_header(draw=draw)

    # Ranked rows
    name_lookup = display_names or {}
    fallback_name_lookup = fallback_names or {}
    avatar_lookup = avatars or {}
    for row_index, entry in enumerate(entries):
        uid_key = str(entry.user_id)
        raw_name = name_lookup.get(uid_key)
        display_name = (normalize_single_line(text=raw_name) or "") if raw_name is not None else ""
        _draw_board_row(
            canvas=canvas,
            draw=draw,
            entry=entry,
            display_name=display_name,
            avatar=avatar_lookup.get(uid_key),
            row_index=row_index,
            rank=start_rank + row_index,
            fallback_name=fallback_name_lookup.get(uid_key),
        )

    # Bottom padding strip
    bottom_top = height - FAME_BOARD_BOTTOM_PADDING
    draw.rectangle((0, bottom_top, width - 1, height - 1), fill=_COLOR_HEADER_BG)

    # Outer rounded card mask & subtle border
    apply_rounded_card_frame(canvas=canvas, width=width, height=height, radius=FAME_BOARD_CARD_RADIUS)

    return encode_png_bytes(image=canvas)


def build_fame_board_filename(*, page: int, render_seq: int = 0) -> str:
    """Builds a unique PNG filename per page and render sequence to bust Discord image caches on edits."""
    if page < 0:
        raise ValueError("page must be non-negative")
    if render_seq < 0:
        raise ValueError("render_seq must be non-negative")
    if render_seq > 0:
        return f"{FAME_BOARD_IMAGE_FILENAME_PREFIX}_p{page + 1}_{render_seq}.png"
    return f"{FAME_BOARD_IMAGE_FILENAME_PREFIX}_p{page + 1}.png"


async def build_fame_board_image_file(
    *,
    entries: Sequence[UserFameTotalEntry],
    profiles: Mapping[str, ResolvedUserProfile] | None = None,
    embed_color: int = FAME_EMBED_COLOR,
    page: int = 0,
    page_size: int = FAME_BOARD_PAGE_SIZE,
    total_pages: int = 1,
    guild: discord.Guild | None = None,
    filename: str | None = None,
) -> discord.File | None:
    """Concurrently fetches member avatars and server icon, rendering the fame board PNG `discord.File`."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    if page < 0:
        raise ValueError("page must be non-negative")
    if total_pages < 1:
        raise ValueError("total_pages must be positive")
    if not entries:
        return None

    profile_lookup = profiles or {}
    display_names = {uid: profile.display_name for uid, profile in profile_lookup.items()}
    fallback_names = {uid: profile.username for uid, profile in profile_lookup.items() if profile.username}
    avatar_urls_by_key: dict[str, tuple[str, ...]] = {
        str(entry.user_id): profile.avatar_urls
        for entry in entries
        if (profile := profile_lookup.get(str(entry.user_id))) is not None and profile.avatar_urls
    }

    raw_guild_name = getattr(guild, "name", None) if guild is not None else None
    guild_name = normalize_single_line(text=raw_guild_name) if isinstance(raw_guild_name, str) else None
    guild_icon_url = extract_asset_url(asset=getattr(guild, "icon", None)) if guild is not None else None
    if guild_icon_url is not None:
        avatar_urls_by_key[_GUILD_ICON_KEY] = (guild_icon_url,)

    avatars: dict[str, Image.Image] = {}
    if avatar_urls_by_key:
        try:
            avatars = await fetch_circular_avatars(
                avatar_urls_by_key=avatar_urls_by_key,
                size=FAME_BOARD_AVATAR_SIZE,
            )
        except Exception:
            logger.warning("Failed to fetch fame board avatars; falling back to initials badges", exc_info=True)
            avatars = {}

    guild_icon = avatars.pop(_GUILD_ICON_KEY, None)
    start_rank = page * page_size + 1
    try:
        png_bytes = await asyncio.to_thread(
            render_fame_board_png,
            entries=entries,
            display_names=display_names,
            avatars=avatars,
            embed_color=embed_color,
            start_rank=start_rank,
            guild_name=guild_name,
            guild_icon=guild_icon,
            page=page,
            total_pages=total_pages,
            fallback_names=fallback_names,
        )
    except Exception:
        logger.warning("Failed to render fame board PNG graphic", exc_info=True)
        return None

    resolved_filename = (
        filename.strip() if filename is not None and filename.strip() else build_fame_board_filename(page=page)
    )
    return discord.File(io.BytesIO(png_bytes), filename=resolved_filename)


async def build_fame_board_payload(
    *,
    board_page: UserFameTotalsPage,
    profiles: Mapping[str, ResolvedUserProfile] | None = None,
    embed_color: int = FAME_EMBED_COLOR,
    guild: discord.Guild | None = None,
    render_seq: int = 0,
) -> FameBoardPayload:
    """Builds a standalone PNG attachment for populated pages, falling back to an Embed when empty or on error."""
    profile_lookup = profiles or {}
    display_names = {uid: profile.display_name for uid, profile in profile_lookup.items()}

    if board_page.total_count == 0 or not board_page.entries:
        return FameBoardPayload(
            embed=build_fame_board_table_embed(
                entries=board_page.entries,
                display_names=display_names,
                embed_color=embed_color,
                guild=guild,
                page=board_page.page,
                page_size=board_page.page_size,
                total_count=board_page.total_count,
            ),
            file=None,
        )

    filename = build_fame_board_filename(page=board_page.page, render_seq=render_seq)
    image_file = await build_fame_board_image_file(
        entries=board_page.entries,
        profiles=profile_lookup,
        embed_color=embed_color,
        page=board_page.page,
        page_size=board_page.page_size,
        total_pages=board_page.total_pages,
        guild=guild,
        filename=filename,
    )
    if image_file is not None:
        return FameBoardPayload(embed=None, file=image_file)

    return FameBoardPayload(
        embed=build_fame_board_table_embed(
            entries=board_page.entries,
            display_names=display_names,
            embed_color=embed_color,
            guild=guild,
            page=board_page.page,
            page_size=board_page.page_size,
            total_count=board_page.total_count,
        ),
        file=None,
    )
