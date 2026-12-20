import io
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Final

from PIL import Image, ImageChops, ImageDraw, ImageFont

CARD_IMAGE_SUPERSAMPLE: Final[int] = 4
CARD_AVATAR_RING_PADDING: Final[int] = 2

COLOR_CARD_HEADER_BG: Final[tuple[int, int, int, int]] = (16, 22, 34, 255)
COLOR_CARD_TITLE_DIVIDER: Final[tuple[int, int, int, int]] = (36, 48, 70, 255)
COLOR_CARD_HEADER_TEXT: Final[tuple[int, int, int, int]] = (140, 159, 188, 255)
COLOR_CARD_HEADER_BORDER: Final[tuple[int, int, int, int]] = (44, 59, 86, 255)
COLOR_CARD_ROW_EVEN: Final[tuple[int, int, int, int]] = (26, 35, 52, 255)
COLOR_CARD_ROW_ODD: Final[tuple[int, int, int, int]] = (20, 27, 41, 255)
COLOR_CARD_ROW_DIVIDER: Final[tuple[int, int, int, int]] = (34, 45, 66, 255)
COLOR_CARD_BORDER: Final[tuple[int, int, int, int]] = (48, 64, 92, 255)
COLOR_CARD_TEXT_PRIMARY: Final[tuple[int, int, int, int]] = (237, 242, 250, 255)
COLOR_CARD_TEXT_SECONDARY: Final[tuple[int, int, int, int]] = (176, 192, 218, 255)
COLOR_CARD_TEXT_MUTED: Final[tuple[int, int, int, int]] = (140, 159, 188, 255)
COLOR_CARD_AVATAR_RING_DEFAULT: Final[tuple[int, int, int, int]] = (58, 76, 108, 255)
COLOR_SILHOUETTE_BG: Final[tuple[int, int, int, int]] = (44, 59, 86, 255)
COLOR_SILHOUETTE_FG: Final[tuple[int, int, int, int]] = (172, 188, 214, 255)

FALLBACK_AVATAR_PALETTE: Final[tuple[tuple[int, int, int, int], ...]] = (
    (88, 101, 242, 255),
    (59, 165, 93, 255),
    (235, 69, 158, 255),
    (230, 126, 34, 255),
    (26, 188, 156, 255),
    (155, 89, 182, 255),
)

BUNDLED_FONT_PATH: Final[Path] = Path(__file__).resolve().parents[1] / "assets" / "fonts" / "Rubik.ttf"

BOLD_FONT_CANDIDATES: Final[tuple[str, ...]] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "DejaVuSans-Bold.ttf",
    "LiberationSans-Bold.ttf",
    "Arial Bold.ttf",
    "arialbd.ttf",
)
REGULAR_FONT_CANDIDATES: Final[tuple[str, ...]] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "DejaVuSans.ttf",
    "LiberationSans-Regular.ttf",
    "Arial.ttf",
    "arial.ttf",
)

FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont


def apply_variable_weight(*, font: ImageFont.FreeTypeFont, size: int, bold: bool) -> None:
    """Sets variable font Weight and Optical-size axes when supported by the loaded FreeType font."""
    try:
        axes = font.get_variation_axes()
    except (AttributeError, OSError, ValueError):
        return
    if not axes:
        return

    # Map each font axis to our target weight or size while keeping unfamiliar axes at their defaults.
    target_weight = 700 if bold else 500
    axis_values: list[float] = []
    for axis in axes:
        name = axis.get("name")
        minimum = axis.get("minimum")
        maximum = axis.get("maximum")
        default = axis.get("default")
        if name == b"Weight" and minimum is not None and maximum is not None:
            axis_values.append(max(minimum, min(maximum, target_weight)))
        elif name == b"Optical size" and minimum is not None and maximum is not None:
            axis_values.append(max(minimum, min(maximum, size)))
        elif default is not None:
            axis_values.append(default)
        else:
            return

    try:
        font.set_variation_by_axes(axis_values)
    except (AttributeError, OSError, ValueError):
        return


def load_font(
    *,
    size: int,
    bold: bool = False,
    bundled_font_path: Path = BUNDLED_FONT_PATH,
    bold_candidates: Sequence[str] = BOLD_FONT_CANDIDATES,
    regular_candidates: Sequence[str] = REGULAR_FONT_CANDIDATES,
) -> FontType:
    """Loads the bundled variable font at `size`, falling back to system or Pillow default fonts."""
    # Prefer the bundled Rubik font so cards look identical across local dev and container deployments.
    if bundled_font_path.is_file():
        try:
            bundled = ImageFont.truetype(str(bundled_font_path), size=size)
            apply_variable_weight(font=bundled, size=size, bold=bold)
            return bundled
        except OSError:
            pass

    # Try well-known system TrueType fonts before falling back to Pillow's built-in default font.
    candidates = bold_candidates if bold else regular_candidates
    for candidate in candidates:
        try:
            font = ImageFont.truetype(candidate, size=size)
            apply_variable_weight(font=font, size=size, bold=bold)
            return font
        except OSError:
            continue
    return ImageFont.load_default(size=size)


@lru_cache(maxsize=32)
def load_card_font(*, size: int, bold: bool = False) -> FontType:
    """Cached wrapper around `load_font` using the default bundled Rubik and system font candidates."""
    return load_font(size=size, bold=bold)


def accent_rgba(*, embed_color: int) -> tuple[int, int, int, int]:
    """Converts a 24-bit RGB integer into an opaque RGBA tuple."""
    clamped = embed_color & 0xFFFFFF
    return ((clamped >> 16) & 0xFF, (clamped >> 8) & 0xFF, clamped & 0xFF, 255)


@lru_cache(maxsize=16)
def get_circle_badge_mask(*, size: int) -> Image.Image:
    """Returns a cached anti-aliased circular alpha mask of `(size, size)`."""
    # Draw at 4x resolution and downsample so curved edges stay smooth without jagged pixels.
    scaled = size * CARD_IMAGE_SUPERSAMPLE
    mask = Image.new("L", (scaled, scaled), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, scaled - 1, scaled - 1), fill=255)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=16)
def get_circle_ring(*, size: int, color: tuple[int, int, int, int]) -> Image.Image:
    """Builds a smooth 4x-supersampled circular ring backdrop for avatar borders."""
    ring_size = size + CARD_AVATAR_RING_PADDING * 2
    scaled = ring_size * CARD_IMAGE_SUPERSAMPLE
    ring = Image.new("RGBA", (scaled, scaled), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse((0, 0, scaled - 1, scaled - 1), fill=color)
    return ring.resize((ring_size, ring_size), Image.Resampling.LANCZOS)


@lru_cache(maxsize=8)
def get_card_corner_mask(*, width: int, height: int, radius: int) -> Image.Image:
    """Builds a 4x-supersampled rounded-rectangle alpha mask for the outer card."""
    sw = width * CARD_IMAGE_SUPERSAMPLE
    sh = height * CARD_IMAGE_SUPERSAMPLE
    mask = Image.new("L", (sw, sh), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, sw - 1, sh - 1),
        radius=radius * CARD_IMAGE_SUPERSAMPLE,
        fill=255,
    )
    return mask.resize((width, height), Image.Resampling.LANCZOS)


@lru_cache(maxsize=8)
def get_card_border_overlay(
    *,
    width: int,
    height: int,
    radius: int,
    border_color: tuple[int, int, int, int] = COLOR_CARD_BORDER,
) -> Image.Image:
    """Builds a 4x-supersampled 1px rounded card border overlay."""
    sw = width * CARD_IMAGE_SUPERSAMPLE
    sh = height * CARD_IMAGE_SUPERSAMPLE
    overlay = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rounded_rectangle(
        (0, 0, sw - 1, sh - 1),
        radius=radius * CARD_IMAGE_SUPERSAMPLE,
        outline=border_color,
        width=CARD_IMAGE_SUPERSAMPLE,
    )
    return overlay.resize((width, height), Image.Resampling.LANCZOS)


def apply_rounded_card_frame(
    *,
    canvas: Image.Image,
    width: int,
    height: int,
    radius: int,
    border_color: tuple[int, int, int, int] = COLOR_CARD_BORDER,
) -> None:
    """Clips `canvas` to rounded outer corners and composites a subtle 1px card border."""
    # Clip existing transparency against the rounded corner mask so corners turn fully transparent.
    corner_mask = get_card_corner_mask(width=width, height=height, radius=radius)
    alpha = ImageChops.darker(canvas.getchannel("A"), corner_mask)
    canvas.putalpha(alpha)

    border_overlay = get_card_border_overlay(
        width=width,
        height=height,
        radius=radius,
        border_color=border_color,
    )
    canvas.alpha_composite(border_overlay)


def encode_png_bytes(*, image: Image.Image) -> bytes:
    """Encodes a Pillow image to compressed PNG bytes."""
    output = io.BytesIO()
    image.save(output, format="PNG", compress_level=6)
    return output.getvalue()


def truncate_text_to_width(
    *,
    text: str,
    font: FontType,
    max_width: float,
    ellipsis: str = "…",
    strip_trailing_whitespace: bool = False,
) -> str:
    """Truncates `text` with `ellipsis` so its pixel width does not exceed `max_width`."""
    if max_width < 0:
        return ""
    if font.getlength(text) <= max_width:
        return text
    if font.getlength(ellipsis) > max_width:
        return ""

    # Binary search for the longest prefix that still fits once the trailing ellipsis is added.
    low = 0
    high = len(text)
    while low < high:
        mid = (low + high + 1) // 2
        prefix = text[:mid].rstrip() if strip_trailing_whitespace else text[:mid]
        candidate = f"{prefix}{ellipsis}"
        if font.getlength(candidate) <= max_width:
            low = mid
        else:
            high = mid - 1

    if low == 0:
        return ellipsis
    final_prefix = text[:low].rstrip() if strip_trailing_whitespace else text[:low]
    return f"{final_prefix}{ellipsis}" if final_prefix else ellipsis


def compute_centered_baseline_y(
    *,
    draw: ImageDraw.ImageDraw,
    font: FontType,
    center_y: int,
) -> int:
    """Returns a baseline Y coordinate that vertically centers uppercase/digit text around `center_y`."""
    try:
        bbox = draw.textbbox((0, 0), "H0", font=font, anchor="ls")
    except (AttributeError, ValueError):
        return center_y + 7
    return center_y - round((bbox[1] + bbox[3]) / 2)


def normalize_circle_sprite(*, image: Image.Image, size: int) -> Image.Image:
    """Converts `image` to a circular `(size, size)` RGBA sprite."""
    rgba = image.convert("RGBA") if image.mode != "RGBA" else image.copy()
    if rgba.size != (size, size):
        rgba = rgba.resize((size, size), Image.Resampling.LANCZOS)
    mask = get_circle_badge_mask(size=size)
    alpha = ImageChops.darker(rgba.getchannel("A"), mask)
    rgba.putalpha(alpha)
    return rgba


def extract_fallback_initial(*, display_name: str) -> str:
    """Extracts the uppercase first ASCII alphanumeric character from `display_name`, or `?`."""
    for ch in display_name:
        if ch.isascii() and ch.isalnum():
            return ch.upper()
    return "?"


def build_fallback_initials_avatar(
    *,
    user_id: int,
    display_name: str,
    size: int,
    font: FontType,
) -> Image.Image:
    """Renders a circular initials badge when a user's avatar image is unavailable."""
    scaled = size * CARD_IMAGE_SUPERSAMPLE
    bg_color = FALLBACK_AVATAR_PALETTE[user_id % len(FALLBACK_AVATAR_PALETTE)]
    badge = Image.new("RGBA", (scaled, scaled), (0, 0, 0, 0))
    ImageDraw.Draw(badge).ellipse((0, 0, scaled - 1, scaled - 1), fill=bg_color)
    resized = badge.resize((size, size), Image.Resampling.LANCZOS)

    initial = extract_fallback_initial(display_name=display_name)
    ImageDraw.Draw(resized).text(
        (size / 2, size / 2),
        initial,
        font=font,
        fill=(255, 255, 255, 255),
        anchor="mm",
    )
    return resized


@lru_cache(maxsize=8)
def build_fallback_silhouette_avatar(
    *,
    size: int,
    bg_color: tuple[int, int, int, int] = COLOR_SILHOUETTE_BG,
    fg_color: tuple[int, int, int, int] = COLOR_SILHOUETTE_FG,
) -> Image.Image:
    """Renders a crisp circular user silhouette badge for rows without a downloaded avatar."""
    # Draw the background circle and silhouette at 4x resolution for smooth anti-aliased curves.
    scaled = size * CARD_IMAGE_SUPERSAMPLE
    badge = Image.new("RGBA", (scaled, scaled), (0, 0, 0, 0))
    ImageDraw.Draw(badge).ellipse((0, 0, scaled - 1, scaled - 1), fill=bg_color)

    # Draw head and shoulders on a separate layer so we can clip shoulders cleanly inside the outer circle.
    silhouette = Image.new("RGBA", (scaled, scaled), (0, 0, 0, 0))
    sil_draw = ImageDraw.Draw(silhouette)
    center_x = scaled // 2
    head_radius = round(scaled * 0.17)
    head_center_y = round(scaled * 0.37)
    sil_draw.ellipse(
        (center_x - head_radius, head_center_y - head_radius, center_x + head_radius, head_center_y + head_radius),
        fill=fg_color,
    )

    shoulder_radius_x = round(scaled * 0.30)
    shoulder_top = round(scaled * 0.62)
    shoulder_bottom = round(scaled * 1.18)
    sil_draw.ellipse(
        (center_x - shoulder_radius_x, shoulder_top, center_x + shoulder_radius_x, shoulder_bottom),
        fill=fg_color,
    )

    circle_mask = Image.new("L", (scaled, scaled), 0)
    ImageDraw.Draw(circle_mask).ellipse((0, 0, scaled - 1, scaled - 1), fill=255)
    silhouette.putalpha(ImageChops.darker(silhouette.getchannel("A"), circle_mask))
    badge.alpha_composite(silhouette)
    return badge.resize((size, size), Image.Resampling.LANCZOS)
