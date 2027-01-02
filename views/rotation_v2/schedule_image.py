"""Pillow 12-hour team schedule timeline renderer for rotation v2."""

import asyncio
import io
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

import discord
from PIL import Image, ImageDraw

from data.rotation_v2.constants import RotationBlockState, RotationStatus
from data.rotation_v2.grid import BLOCK_STEP
from data.user_characters.queries import get_first_user_characters
from domain.timezone import try_parse_zoneinfo
from services.rotation_v2.queries import RotationScheduleSlotRow, RotationScheduleViewResult
from utils.text import normalize_single_line
from utils.user import resolve_display_names
from views.card_image import (
    COLOR_CARD_HEADER_BG,
    COLOR_CARD_HEADER_BORDER,
    COLOR_CARD_ROW_DIVIDER,
    COLOR_CARD_ROW_EVEN,
    COLOR_CARD_ROW_ODD,
    COLOR_CARD_TEXT_MUTED,
    COLOR_CARD_TEXT_PRIMARY,
    COLOR_CARD_TEXT_SECONDARY,
    CardFontStack,
    accent_rgba,
    apply_rounded_card_frame,
    compute_centered_baseline_y,
    draw_text_with_fallback,
    encode_png_bytes,
    load_card_font_stack,
    sanitize_text_for_font_stack,
    truncate_text_to_width,
)
from views.rotation_v2.formatting.common import ROTATION_EMBED_COLOR, format_rotation_status_label
from views.rotation_v2.formatting.shifts import format_schedule_fallback_embed, format_schedule_timezone_label

logger = logging.getLogger(__name__)

SCHEDULE_IMAGE_WIDTH: Final[int] = 1200
SCHEDULE_CARD_RADIUS: Final[int] = 16
SCHEDULE_TOP_ACCENT_HEIGHT: Final[int] = 5
SCHEDULE_HEADER_HEIGHT: Final[int] = 68
SCHEDULE_AXIS_HEIGHT: Final[int] = 36
SCHEDULE_ROW_HEIGHT: Final[int] = 44
SCHEDULE_LEGEND_HEIGHT: Final[int] = 38
SCHEDULE_LEFT_PADDING: Final[int] = 20
SCHEDULE_RIGHT_PADDING: Final[int] = 24
SCHEDULE_SLOT_COL_WIDTH: Final[int] = 196
SCHEDULE_IMAGE_FILENAME_PREFIX: Final[str] = "rotation_schedule"

_SAFE_ALIAS_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_-]+")
_GRID_START_X: Final[int] = SCHEDULE_LEFT_PADDING + SCHEDULE_SLOT_COL_WIDTH
_GRID_END_X: Final[int] = SCHEDULE_IMAGE_WIDTH - SCHEDULE_RIGHT_PADDING
_GRID_WIDTH: Final[int] = _GRID_END_X - _GRID_START_X

_COLOR_BG: Final[tuple[int, int, int, int]] = (18, 24, 38, 255)
_COLOR_GRID_MAJOR: Final[tuple[int, int, int, int]] = (58, 76, 108, 255)
_COLOR_GRID_MINOR: Final[tuple[int, int, int, int]] = (36, 48, 70, 255)
_COLOR_OPEN_BG: Final[tuple[int, int, int, int]] = (14, 19, 30, 255)
_COLOR_OPEN_BORDER: Final[tuple[int, int, int, int]] = (40, 52, 74, 255)
_COLOR_OPEN_TEXT: Final[tuple[int, int, int, int]] = (118, 136, 166, 255)
_COLOR_NEEDS_COVER_BG: Final[tuple[int, int, int, int]] = (182, 72, 46, 255)
_COLOR_NEEDS_COVER_STRIPE: Final[tuple[int, int, int, int]] = (138, 48, 30, 255)
_COLOR_NEEDS_COVER_BORDER: Final[tuple[int, int, int, int]] = (255, 164, 102, 255)
_COLOR_SEED_BG: Final[tuple[int, int, int, int]] = (38, 118, 132, 255)
_COLOR_SEED_BORDER: Final[tuple[int, int, int, int]] = (102, 206, 224, 255)
_COLOR_NOW_LINE: Final[tuple[int, int, int, int]] = (248, 92, 106, 255)
_COLOR_TEXT_DARK: Final[tuple[int, int, int, int]] = (14, 18, 28, 255)
_COLOR_STATUS_RUNNING: Final[tuple[int, int, int, int]] = (64, 184, 116, 255)
_COLOR_STATUS_STOPPED: Final[tuple[int, int, int, int]] = (140, 152, 174, 255)
_COLOR_WHITE: Final[tuple[int, int, int, int]] = (248, 250, 255, 255)

# Curated 12-color dark-UI player palette assigned deterministically by first appearance order.
SCHEDULE_PLAYER_PALETTE: Final[tuple[tuple[int, int, int], ...]] = (
    (74, 138, 232),
    (52, 178, 132),
    (218, 152, 62),
    (168, 110, 222),
    (64, 188, 202),
    (224, 108, 148),
    (132, 188, 72),
    (222, 124, 78),
    (102, 128, 232),
    (204, 178, 70),
    (82, 164, 196),
    (198, 98, 192),
)


@dataclass(frozen=True, slots=True)
class RotationSchedulePayload:
    """Discord message payload holding either a rendered PNG attachment or a fallback embed."""

    embed: discord.Embed | None
    file: discord.File | None


def _darken_rgb(*, rgb: tuple[int, int, int], factor: float) -> tuple[int, int, int, int]:
    """Scales an RGB triple by `factor` and returns an opaque RGBA tuple."""
    return (
        max(0, min(255, int(rgb[0] * factor))),
        max(0, min(255, int(rgb[1] * factor))),
        max(0, min(255, int(rgb[2] * factor))),
        255,
    )


def _lighten_rgb(*, rgb: tuple[int, int, int], amount: int) -> tuple[int, int, int, int]:
    """Adds `amount` to each RGB channel and returns an opaque RGBA tuple."""
    return (
        max(0, min(255, rgb[0] + amount)),
        max(0, min(255, rgb[1] + amount)),
        max(0, min(255, rgb[2] + amount)),
        255,
    )


def _pick_contrast_text(*, bg_rgb: tuple[int, int, int]) -> tuple[int, int, int, int]:
    """Returns white or dark text depending on perceived brightness of `bg_rgb`."""
    luminance = 0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]
    return _COLOR_TEXT_DARK if luminance > 170 else _COLOR_WHITE


def _format_axis_tick_label(*, local_dt: datetime, show_minutes: bool, show_weekday: bool) -> str:
    """Formats a compact local axis label (`6a`, `12p`, `Mon 12a`, or `5:30p`)."""
    hour_12 = local_dt.hour % 12 or 12
    suffix = "a" if local_dt.hour < 12 else "p"
    time_text = f"{hour_12}:{local_dt.minute:02d}{suffix}" if show_minutes else f"{hour_12}{suffix}"
    if show_weekday:
        return f"{local_dt.strftime('%a')} {time_text}"
    return time_text


def _assign_player_colors(*, rows: tuple[RotationScheduleSlotRow, ...]) -> dict[int, tuple[int, int, int]]:
    """Assigns deterministic palette colors by first appearance order across rows."""
    colors: dict[int, tuple[int, int, int]] = {}
    for row in rows:
        if row.slot.seeded_user_id is not None and row.slot.seeded_user_id not in colors:
            colors[row.slot.seeded_user_id] = SCHEDULE_PLAYER_PALETTE[len(colors) % len(SCHEDULE_PLAYER_PALETTE)]
        for run in row.runs:
            if run.user_id not in colors:
                colors[run.user_id] = SCHEDULE_PLAYER_PALETTE[len(colors) % len(SCHEDULE_PLAYER_PALETTE)]
    return colors


def _draw_dashed_rect(
    *,
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    outline: tuple[int, int, int, int],
    dash_length: int = 6,
    gap_length: int = 4,
    width: int = 2,
) -> None:
    """Draws a simple dashed rectangular border to visually distinguish unconfirmed or seeded bars."""
    x0, y0, x1, y1 = box
    step = dash_length + gap_length
    for x in range(x0, x1, step):
        draw.line([(x, y0), (min(x + dash_length, x1), y0)], fill=outline, width=width)
        draw.line([(x, y1), (min(x + dash_length, x1), y1)], fill=outline, width=width)
    for y in range(y0, y1, step):
        draw.line([(x0, y), (x0, min(y + dash_length, y1))], fill=outline, width=width)
        draw.line([(x1, y), (x1, min(y + dash_length, y1))], fill=outline, width=width)


def _draw_striped_cover_bar(
    *,
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
) -> None:
    """Draws a rounded amber-red Needs Cover bar with subtle diagonal warning stripes."""
    x0, y0, x1, y1 = box
    w = max(1, x1 - x0 + 1)
    h = max(1, y1 - y0 + 1)

    stripe_layer = Image.new("RGBA", (w, h), _COLOR_NEEDS_COVER_BG)
    stripe_draw = ImageDraw.Draw(stripe_layer)
    # Paint diagonal bands across the offscreen layer before clipping to the bar mask.
    for offset in range(-h, w + h, 14):
        stripe_draw.polygon(
            [(offset, 0), (offset + 6, 0), (offset + 6 - h, h), (offset - h, h)],
            fill=_COLOR_NEEDS_COVER_STRIPE,
        )

    mask = Image.new("L", (w, h), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    canvas.paste(stripe_layer, (x0, y0), mask)

    outer_draw = ImageDraw.Draw(canvas)
    outer_draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, outline=_COLOR_NEEDS_COVER_BORDER, width=2)


def _draw_bar_label(
    *,
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    candidates: tuple[str, ...],
    font_stack: CardFontStack,
    fill: tuple[int, int, int, int],
) -> None:
    """Picks the most descriptive label that fits horizontally inside `box` and centers it."""
    x0, y0, x1, y1 = box
    inner_width = max(0, (x1 - x0) - 10)
    if inner_width < 8:
        return
    center_y = (y0 + y1) // 2
    baseline_y = compute_centered_baseline_y(draw=draw, font=font_stack.primary_font, center_y=center_y)

    # Prefer the first candidate that fits whole; otherwise truncate the first candidate to width.
    chosen = ""
    for candidate in candidates:
        cleaned = sanitize_text_for_font_stack(text=candidate, font_stack=font_stack)
        if not cleaned:
            continue
        if font_stack.getlength(cleaned) <= inner_width:
            chosen = cleaned
            break
    if not chosen and candidates:
        primary_clean = sanitize_text_for_font_stack(text=candidates[0], font_stack=font_stack)
        if primary_clean:
            chosen = truncate_text_to_width(text=primary_clean, font=font_stack, max_width=inner_width)
    if not chosen:
        return

    text_width = font_stack.getlength(chosen)
    text_x = x0 + max(5.0, ((x1 - x0) - text_width) / 2.0)
    draw_text_with_fallback(
        draw=draw,
        xy=(text_x, baseline_y),
        text=chosen,
        font_stack=font_stack,
        fill=fill,
        anchor="ls",
    )


def _time_to_x(
    *,
    target_utc: datetime,
    window_start_utc: datetime,
    window_span_seconds: float,
) -> int:
    """Maps a UTC timestamp inside the schedule window to a clamped pixel X coordinate."""
    ratio = (target_utc - window_start_utc).total_seconds() / window_span_seconds
    clamped = max(0.0, min(1.0, ratio))
    return round(_GRID_START_X + clamped * _GRID_WIDTH)


def _draw_legend(
    *,
    draw: ImageDraw.ImageDraw,
    y_top: int,
    font_stack: CardFontStack,
) -> None:
    """Draws the compact bottom state legend explaining bar colors and borders."""
    center_y = y_top + SCHEDULE_LEGEND_HEIGHT // 2
    baseline_y = compute_centered_baseline_y(draw=draw, font=font_stack.primary_font, center_y=center_y)
    swatch_size = 12
    swatch_y0 = center_y - swatch_size // 2
    swatch_y1 = swatch_y0 + swatch_size

    legend_items: tuple[tuple[str, tuple[int, int, int, int], tuple[int, int, int, int], bool], ...] = (
        (
            "Confirmed",
            _darken_rgb(rgb=SCHEDULE_PLAYER_PALETTE[0], factor=1.0),
            _lighten_rgb(rgb=SCHEDULE_PLAYER_PALETTE[0], amount=48),
            False,
        ),
        (
            "Unconfirmed",
            _darken_rgb(rgb=SCHEDULE_PLAYER_PALETTE[0], factor=0.52),
            _lighten_rgb(rgb=SCHEDULE_PLAYER_PALETTE[0], amount=18),
            True,
        ),
        ("Needs Cover", _COLOR_NEEDS_COVER_BG, _COLOR_NEEDS_COVER_BORDER, False),
        ("Open", _COLOR_OPEN_BG, _COLOR_OPEN_BORDER, False),
        ("Seed (Stopped)", _COLOR_SEED_BG, _COLOR_SEED_BORDER, True),
    )
    cursor_x = SCHEDULE_LEFT_PADDING
    for label, fill_rgba, border_rgba, dashed in legend_items:
        box = (cursor_x, swatch_y0, cursor_x + swatch_size, swatch_y1)
        draw.rounded_rectangle(box, radius=3, fill=fill_rgba, outline=None if dashed else border_rgba, width=1)
        if dashed:
            _draw_dashed_rect(draw=draw, box=box, outline=border_rgba, dash_length=3, gap_length=2, width=1)
        text_x = cursor_x + swatch_size + 7
        draw_text_with_fallback(
            draw=draw,
            xy=(text_x, baseline_y),
            text=label,
            font_stack=font_stack,
            fill=COLOR_CARD_TEXT_MUTED,
            anchor="ls",
        )
        cursor_x = int(text_x + font_stack.getlength(label) + 22)


def build_schedule_filename(*, alias: str, render_seq: int = 0) -> str:
    """Builds a safe PNG filename incorporating `render_seq` so Discord refreshes edited attachments."""
    cleaned_alias = _SAFE_ALIAS_RE.sub("_", alias.lower()).strip("_") or "schedule"
    if render_seq > 0:
        return f"{SCHEDULE_IMAGE_FILENAME_PREFIX}_{cleaned_alias}_{render_seq}.png"
    return f"{SCHEDULE_IMAGE_FILENAME_PREFIX}_{cleaned_alias}.png"


def render_rotation_schedule_png(
    *,
    result: RotationScheduleViewResult,
    player_labels: Mapping[int, str],
    timezone: str | None = None,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> bytes:
    """Renders a 12-hour team schedule timeline card to compressed PNG bytes."""
    if result.selected_team is None or not result.rows:
        raise ValueError("Cannot render schedule PNG without a selected team and at least one slot row")

    window_start = result.window_start_utc
    window_end = result.window_end_utc
    window_span_seconds = (window_end - window_start).total_seconds()
    if window_span_seconds <= 0:
        raise ValueError("window_end_utc must be after window_start_utc")
    total_blocks = max(1, int(window_span_seconds // BLOCK_STEP.total_seconds()))

    zone = try_parse_zoneinfo(timezone=timezone) if timezone else None
    effective_tz = zone if zone is not None else UTC
    tz_label = format_schedule_timezone_label(timezone=timezone, now_utc=result.now_utc)

    # Load font stacks once per render call (cached internally by views/card_image.py).
    title_fonts = load_card_font_stack(size=22, bold=True)
    subtitle_fonts = load_card_font_stack(size=14, bold=False)
    axis_fonts = load_card_font_stack(size=12, bold=True)
    slot_fonts = load_card_font_stack(size=14, bold=True)
    bar_fonts = load_card_font_stack(size=12, bold=True)
    legend_fonts = load_card_font_stack(size=12, bold=False)
    badge_fonts = load_card_font_stack(size=11, bold=True)

    rows = result.rows
    axis_y0 = SCHEDULE_TOP_ACCENT_HEIGHT + SCHEDULE_HEADER_HEIGHT
    rows_y0 = axis_y0 + SCHEDULE_AXIS_HEIGHT
    legend_y0 = rows_y0 + len(rows) * SCHEDULE_ROW_HEIGHT
    canvas_height = legend_y0 + SCHEDULE_LEGEND_HEIGHT

    canvas = Image.new("RGBA", (SCHEDULE_IMAGE_WIDTH, canvas_height), _COLOR_BG)
    draw = ImageDraw.Draw(canvas)

    # Phase 1: Header band, accent bar, title, team/timezone subtitle, and status pill.
    draw.rectangle(
        [0, 0, SCHEDULE_IMAGE_WIDTH, SCHEDULE_TOP_ACCENT_HEIGHT - 1],
        fill=accent_rgba(embed_color=embed_color),
    )
    draw.rectangle(
        [0, SCHEDULE_TOP_ACCENT_HEIGHT, SCHEDULE_IMAGE_WIDTH, axis_y0 - 1],
        fill=COLOR_CARD_HEADER_BG,
    )
    draw.line([(0, axis_y0 - 1), (SCHEDULE_IMAGE_WIDTH, axis_y0 - 1)], fill=COLOR_CARD_HEADER_BORDER, width=1)

    status_label = format_rotation_status_label(status=result.rotation.status).upper()
    status_color = _COLOR_STATUS_RUNNING if result.rotation.status is RotationStatus.RUNNING else _COLOR_STATUS_STOPPED
    pill_text_w = badge_fonts.getlength(status_label)
    pill_w = int(pill_text_w + 22)
    pill_h = 24
    pill_x1 = SCHEDULE_IMAGE_WIDTH - SCHEDULE_RIGHT_PADDING
    pill_x0 = pill_x1 - pill_w
    pill_y0 = SCHEDULE_TOP_ACCENT_HEIGHT + (SCHEDULE_HEADER_HEIGHT - pill_h) // 2
    draw.rounded_rectangle([pill_x0, pill_y0, pill_x1, pill_y0 + pill_h], radius=12, fill=status_color)
    draw_text_with_fallback(
        draw=draw,
        xy=(
            pill_x0 + 11,
            compute_centered_baseline_y(draw=draw, font=badge_fonts.primary_font, center_y=pill_y0 + pill_h // 2),
        ),
        text=status_label,
        font_stack=badge_fonts,
        fill=_COLOR_TEXT_DARK,
        anchor="ls",
    )

    raw_title = f"[{result.rotation.alias}] {result.rotation.name}"
    safe_title = sanitize_text_for_font_stack(
        text=raw_title, font_stack=title_fonts, fallback_text=result.rotation.alias
    )
    title_max_w = max(120, pill_x0 - SCHEDULE_LEFT_PADDING - 20)
    shown_title = truncate_text_to_width(text=safe_title, font=title_fonts, max_width=title_max_w)
    draw_text_with_fallback(
        draw=draw,
        xy=(SCHEDULE_LEFT_PADDING, SCHEDULE_TOP_ACCENT_HEIGHT + 28),
        text=shown_title,
        font_stack=title_fonts,
        fill=COLOR_CARD_TEXT_PRIMARY,
        anchor="ls",
    )

    raw_subtitle = f"Team: {result.selected_team.name}  •  Timezone: {tz_label}"
    safe_subtitle = sanitize_text_for_font_stack(text=raw_subtitle, font_stack=subtitle_fonts)
    shown_subtitle = truncate_text_to_width(text=safe_subtitle, font=subtitle_fonts, max_width=title_max_w)
    draw_text_with_fallback(
        draw=draw,
        xy=(SCHEDULE_LEFT_PADDING, SCHEDULE_TOP_ACCENT_HEIGHT + 52),
        text=shown_subtitle,
        font_stack=subtitle_fonts,
        fill=COLOR_CARD_TEXT_SECONDARY,
        anchor="ls",
    )

    # Phase 2: Time axis and vertical gridlines aligned to local clock hours.
    draw.rectangle([0, axis_y0, SCHEDULE_IMAGE_WIDTH, rows_y0 - 1], fill=COLOR_CARD_HEADER_BG)
    draw.line([(0, rows_y0 - 1), (SCHEDULE_IMAGE_WIDTH, rows_y0 - 1)], fill=COLOR_CARD_HEADER_BORDER, width=1)
    draw_text_with_fallback(
        draw=draw,
        xy=(
            SCHEDULE_LEFT_PADDING,
            compute_centered_baseline_y(
                draw=draw, font=axis_fonts.primary_font, center_y=axis_y0 + SCHEDULE_AXIS_HEIGHT // 2
            ),
        ),
        text="SLOT",
        font_stack=axis_fonts,
        fill=COLOR_CARD_TEXT_MUTED,
        anchor="ls",
    )

    tick_times = [window_start + i * BLOCK_STEP for i in range(total_blocks + 1)]
    local_ticks = [tick.astimezone(effective_tz) for tick in tick_times]
    has_on_hour_tick = any(lt.minute == 0 for lt in local_ticks[:-1])
    prev_date = local_ticks[0].date()
    axis_label_baseline = compute_centered_baseline_y(
        draw=draw,
        font=axis_fonts.primary_font,
        center_y=axis_y0 + SCHEDULE_AXIS_HEIGHT // 2 + 2,
    )

    for idx, (utc_t, local_t) in enumerate(zip(tick_times, local_ticks, strict=True)):
        x = _time_to_x(target_utc=utc_t, window_start_utc=window_start, window_span_seconds=window_span_seconds)
        is_major = (local_t.minute == 0) if has_on_hour_tick else (idx % 2 == 0)
        line_color = _COLOR_GRID_MAJOR if is_major else _COLOR_GRID_MINOR
        draw.line([(x, rows_y0), (x, legend_y0 - 1)], fill=line_color, width=1)

        # Label all interior major ticks (and the left edge) while avoiding overflow at the far right border.
        if is_major and idx < total_blocks:
            show_weekday = idx > 0 and local_t.date() != prev_date and local_t.hour == 0
            label = _format_axis_tick_label(
                local_dt=local_t,
                show_minutes=not has_on_hour_tick,
                show_weekday=show_weekday,
            )
            label_w = axis_fonts.getlength(label)
            label_x = max(float(_GRID_START_X), min(float(_GRID_END_X) - label_w, x - label_w / 2.0))
            draw_text_with_fallback(
                draw=draw,
                xy=(label_x, axis_label_baseline),
                text=label,
                font_stack=axis_fonts,
                fill=COLOR_CARD_TEXT_MUTED,
                anchor="ls",
            )
        prev_date = local_t.date()

    # Phase 3: Slot rows, OPEN track gaps, pre-start seeds (stopped), and player shift bars.
    player_colors = _assign_player_colors(rows=rows)
    bar_pad_y = 7
    slot_label_max_w = SCHEDULE_SLOT_COL_WIDTH - 14

    for row_idx, row in enumerate(rows):
        row_y0 = rows_y0 + row_idx * SCHEDULE_ROW_HEIGHT
        row_y1 = row_y0 + SCHEDULE_ROW_HEIGHT - 1
        row_bg = COLOR_CARD_ROW_EVEN if row_idx % 2 == 0 else COLOR_CARD_ROW_ODD
        draw.rectangle([0, row_y0, SCHEDULE_IMAGE_WIDTH, row_y1], fill=row_bg)

        # Redraw vertical gridlines inside each row so row fills do not obscure ticks.
        for idx, (utc_t, local_t) in enumerate(zip(tick_times, local_ticks, strict=True)):
            x = _time_to_x(target_utc=utc_t, window_start_utc=window_start, window_span_seconds=window_span_seconds)
            is_major = (local_t.minute == 0) if has_on_hour_tick else (idx % 2 == 0)
            draw.line([(x, row_y0), (x, row_y1)], fill=_COLOR_GRID_MAJOR if is_major else _COLOR_GRID_MINOR, width=1)

        draw.line([(0, row_y1), (SCHEDULE_IMAGE_WIDTH, row_y1)], fill=COLOR_CARD_ROW_DIVIDER, width=1)

        safe_slot = sanitize_text_for_font_stack(text=row.slot.name, font_stack=slot_fonts, fallback_text="Slot")
        shown_slot = truncate_text_to_width(text=safe_slot, font=slot_fonts, max_width=slot_label_max_w)
        slot_baseline = compute_centered_baseline_y(
            draw=draw,
            font=slot_fonts.primary_font,
            center_y=(row_y0 + row_y1) // 2,
        )
        draw_text_with_fallback(
            draw=draw,
            xy=(SCHEDULE_LEFT_PADDING, slot_baseline),
            text=shown_slot,
            font_stack=slot_fonts,
            fill=COLOR_CARD_TEXT_PRIMARY,
            anchor="ls",
        )

        bar_y0 = row_y0 + bar_pad_y
        bar_y1 = row_y1 - bar_pad_y

        if result.rotation.status is RotationStatus.STOPPED:
            seed_blocks = 0
            if row.slot.seeded_user_id is not None and row.slot.seeded_block_count is not None:
                seed_blocks = min(total_blocks, max(0, row.slot.seeded_block_count))
            if seed_blocks > 0 and row.slot.seeded_user_id is not None:
                seed_end = min(window_end, window_start + seed_blocks * BLOCK_STEP)
                sx0 = _GRID_START_X + 2
                sx1 = (
                    _time_to_x(
                        target_utc=seed_end,
                        window_start_utc=window_start,
                        window_span_seconds=window_span_seconds,
                    )
                    - 2
                )
                if sx1 > sx0 + 4:
                    seed_box = (sx0, bar_y0, sx1, bar_y1)
                    draw.rounded_rectangle(seed_box, radius=6, fill=_COLOR_SEED_BG)
                    _draw_dashed_rect(draw=draw, box=seed_box, outline=_COLOR_SEED_BORDER, dash_length=6, gap_length=4)
                    holder = player_labels.get(row.slot.seeded_user_id, f"User {row.slot.seeded_user_id}")
                    _draw_bar_label(
                        draw=draw,
                        box=seed_box,
                        candidates=(f"[Seed] {holder}", holder, "Seed"),
                        font_stack=bar_fonts,
                        fill=_COLOR_WHITE,
                    )
                if seed_blocks < total_blocks:
                    ox0 = sx1 + 4
                    ox1 = _GRID_END_X - 2
                    if ox1 > ox0 + 8:
                        open_box = (ox0, bar_y0, ox1, bar_y1)
                        draw.rounded_rectangle(open_box, radius=6, fill=_COLOR_OPEN_BG, outline=_COLOR_OPEN_BORDER)
                        if total_blocks - seed_blocks >= 2:
                            _draw_bar_label(
                                draw=draw,
                                box=open_box,
                                candidates=("OPEN",),
                                font_stack=bar_fonts,
                                fill=_COLOR_OPEN_TEXT,
                            )
            else:
                open_box = (_GRID_START_X + 2, bar_y0, _GRID_END_X - 2, bar_y1)
                draw.rounded_rectangle(open_box, radius=6, fill=_COLOR_OPEN_BG, outline=_COLOR_OPEN_BORDER)
                _draw_bar_label(
                    draw=draw,
                    box=open_box,
                    candidates=("OPEN",),
                    font_stack=bar_fonts,
                    fill=_COLOR_OPEN_TEXT,
                )
            continue

        # Running rotation: draw OPEN gaps first, then assigned shift bars on top.
        for gap in row.open_gaps:
            gx0 = (
                _time_to_x(
                    target_utc=gap.start_utc,
                    window_start_utc=window_start,
                    window_span_seconds=window_span_seconds,
                )
                + 2
            )
            gx1 = (
                _time_to_x(
                    target_utc=gap.end_utc,
                    window_start_utc=window_start,
                    window_span_seconds=window_span_seconds,
                )
                - 2
            )
            if gx1 <= gx0 + 4:
                continue
            gap_box = (gx0, bar_y0, gx1, bar_y1)
            draw.rounded_rectangle(gap_box, radius=6, fill=_COLOR_OPEN_BG, outline=_COLOR_OPEN_BORDER, width=1)
            if gap.block_count >= 2:
                _draw_bar_label(
                    draw=draw,
                    box=gap_box,
                    candidates=("OPEN",),
                    font_stack=bar_fonts,
                    fill=_COLOR_OPEN_TEXT,
                )

        for run in row.runs:
            rx0 = (
                _time_to_x(
                    target_utc=run.start_utc,
                    window_start_utc=window_start,
                    window_span_seconds=window_span_seconds,
                )
                + 2
            )
            rx1 = (
                _time_to_x(
                    target_utc=run.end_utc,
                    window_start_utc=window_start,
                    window_span_seconds=window_span_seconds,
                )
                - 2
            )
            if rx1 <= rx0 + 4:
                continue
            bar_box = (rx0, bar_y0, rx1, bar_y1)
            player_name = player_labels.get(run.user_id, f"User {run.user_id}")
            base_rgb = player_colors[run.user_id]

            if run.state is RotationBlockState.NEEDS_COVER:
                _draw_striped_cover_bar(canvas=canvas, box=bar_box, radius=6)
                _draw_bar_label(
                    draw=draw,
                    box=bar_box,
                    candidates=(f"[Cover] {player_name}", "[Cover]", "!"),
                    font_stack=bar_fonts,
                    fill=_COLOR_WHITE,
                )
            elif run.state is RotationBlockState.UNCONFIRMED:
                draw.rounded_rectangle(bar_box, radius=6, fill=_darken_rgb(rgb=base_rgb, factor=0.52))
                _draw_dashed_rect(
                    draw=draw,
                    box=bar_box,
                    outline=_lighten_rgb(rgb=base_rgb, amount=18),
                    dash_length=5,
                    gap_length=4,
                    width=2,
                )
                _draw_bar_label(
                    draw=draw,
                    box=bar_box,
                    candidates=(f"? {player_name}", player_name, "?"),
                    font_stack=bar_fonts,
                    fill=COLOR_CARD_TEXT_PRIMARY,
                )
            else:
                draw.rounded_rectangle(
                    bar_box,
                    radius=6,
                    fill=_darken_rgb(rgb=base_rgb, factor=1.0),
                    outline=_lighten_rgb(rgb=base_rgb, amount=48),
                    width=2,
                )
                _draw_bar_label(
                    draw=draw,
                    box=bar_box,
                    candidates=(player_name,),
                    font_stack=bar_fonts,
                    fill=_pick_contrast_text(bg_rgb=base_rgb),
                )

    # Phase 4: Vertical NOW marker line and top pill when `now_utc` lies inside the displayed window.
    if window_start <= result.now_utc <= window_end:
        now_x = _time_to_x(
            target_utc=result.now_utc,
            window_start_utc=window_start,
            window_span_seconds=window_span_seconds,
        )
        draw.line([(now_x, axis_y0 + 18), (now_x, legend_y0 - 1)], fill=_COLOR_NOW_LINE, width=2)
        now_text = "NOW"
        now_w = int(badge_fonts.getlength(now_text) + 12)
        now_h = 16
        now_x0 = max(_GRID_START_X, min(_GRID_END_X - now_w, now_x - now_w // 2))
        now_y0 = axis_y0 + 2
        draw.rounded_rectangle([now_x0, now_y0, now_x0 + now_w, now_y0 + now_h], radius=6, fill=_COLOR_NOW_LINE)
        draw_text_with_fallback(
            draw=draw,
            xy=(
                now_x0 + 6,
                compute_centered_baseline_y(draw=draw, font=badge_fonts.primary_font, center_y=now_y0 + now_h // 2),
            ),
            text=now_text,
            font_stack=badge_fonts,
            fill=_COLOR_WHITE,
            anchor="ls",
        )

    # Phase 5: Legend band and rounded card border framing.
    draw.rectangle([0, legend_y0, SCHEDULE_IMAGE_WIDTH, canvas_height], fill=COLOR_CARD_HEADER_BG)
    draw.line([(0, legend_y0), (SCHEDULE_IMAGE_WIDTH, legend_y0)], fill=COLOR_CARD_HEADER_BORDER, width=1)
    _draw_legend(draw=draw, y_top=legend_y0, font_stack=legend_fonts)

    apply_rounded_card_frame(
        canvas=canvas, width=SCHEDULE_IMAGE_WIDTH, height=canvas_height, radius=SCHEDULE_CARD_RADIUS
    )
    return encode_png_bytes(image=canvas)


async def resolve_schedule_player_labels(
    *,
    result: RotationScheduleViewResult,
    guild: discord.Guild | None,
    bot: discord.Client | None,
    existing: Mapping[int, str] | None = None,
) -> dict[int, str]:
    """Resolves display labels for schedule players: primary character, then display name, then fallback."""
    labels: dict[int, str] = dict(existing) if existing is not None else {}
    needed_ids: list[int] = []
    seen: set[int] = set()
    for row in result.rows:
        if (
            row.slot.seeded_user_id is not None
            and row.slot.seeded_user_id not in labels
            and row.slot.seeded_user_id not in seen
        ):
            seen.add(row.slot.seeded_user_id)
            needed_ids.append(row.slot.seeded_user_id)
        for run in row.runs:
            if run.user_id not in labels and run.user_id not in seen:
                seen.add(run.user_id)
                needed_ids.append(run.user_id)

    if not needed_ids:
        return labels

    # Treat label enrichment as best-effort so transient lookup errors never leave deferred callbacks stuck.
    try:
        # Prefer each player's oldest registered character name so schedule bars stay consistent with rosters.
        first_chars = await get_first_user_characters(user_ids=needed_ids)
    except Exception:
        logger.warning("Failed to load primary character names for schedule labels", exc_info=True)
        first_chars = {}

    missing_char_ids: list[int] = []
    for uid in needed_ids:
        char = first_chars.get(uid)
        char_name = normalize_single_line(text=char.name) if char is not None else None
        if char_name is not None:
            labels[uid] = char_name
        else:
            missing_char_ids.append(uid)

    if missing_char_ids:
        try:
            resolved_names = await resolve_display_names(
                guild=guild,
                bot=bot,
                user_ids=missing_char_ids,
            )
        except Exception:
            logger.warning("Failed to resolve Discord display names for schedule labels", exc_info=True)
            resolved_names = {}
        for uid in missing_char_ids:
            labels[uid] = resolved_names.get(str(uid), f"User {uid}")
    return labels


async def build_rotation_schedule_image_file(
    *,
    result: RotationScheduleViewResult,
    player_labels: Mapping[int, str],
    timezone: str | None = None,
    embed_color: int = ROTATION_EMBED_COLOR,
    filename: str | None = None,
) -> discord.File | None:
    """Offloads PNG rendering to a worker thread and returns a `discord.File`, or `None` on failure."""
    if result.selected_team is None or not result.rows:
        return None
    try:
        png_bytes = await asyncio.to_thread(
            render_rotation_schedule_png,
            result=result,
            player_labels=player_labels,
            timezone=timezone,
            embed_color=embed_color,
        )
    except Exception:
        logger.warning(
            "Failed to render rotation schedule PNG for rotation %s",
            result.rotation.id,
            exc_info=True,
        )
        return None

    resolved_filename = (
        filename.strip()
        if filename is not None and filename.strip()
        else build_schedule_filename(alias=result.rotation.alias)
    )
    return discord.File(io.BytesIO(png_bytes), filename=resolved_filename)


async def build_rotation_schedule_payload(
    *,
    result: RotationScheduleViewResult,
    player_labels: Mapping[int, str],
    timezone: str | None = None,
    embed_color: int = ROTATION_EMBED_COLOR,
    render_seq: int = 0,
) -> RotationSchedulePayload:
    """Builds a PNG attachment payload for populated teams, falling back to an embed when empty or on error."""
    if result.selected_team is None or not result.rows:
        return RotationSchedulePayload(
            embed=format_schedule_fallback_embed(
                result=result,
                player_labels=player_labels,
                timezone=timezone,
                embed_color=embed_color,
            ),
            file=None,
        )

    filename = build_schedule_filename(alias=result.rotation.alias, render_seq=render_seq)
    image_file = await build_rotation_schedule_image_file(
        result=result,
        player_labels=player_labels,
        timezone=timezone,
        embed_color=embed_color,
        filename=filename,
    )
    if image_file is not None:
        return RotationSchedulePayload(embed=None, file=image_file)

    return RotationSchedulePayload(
        embed=format_schedule_fallback_embed(
            result=result,
            player_labels=player_labels,
            timezone=timezone,
            embed_color=embed_color,
        ),
        file=None,
    )
