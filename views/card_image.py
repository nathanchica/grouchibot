import io
import struct
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Final, Protocol

from fontTools.ttLib import TTFont, TTLibError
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
    "/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansSymbols-Regular.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/unifont/unifont.ttf",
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
    "/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansSymbols-Regular.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/unifont/unifont.ttf",
)

# Maps Unicode Latin small-capital letters to ASCII uppercase when fallback fonts lack those glyphs.
_SMALL_CAPS_ASCII_MAP: Final[dict[str, str]] = {
    "\u1d00": "A",
    "\u0299": "B",
    "\u1d04": "C",
    "\u1d05": "D",
    "\u1d07": "E",
    "\ua730": "F",
    "\u0262": "G",
    "\u029c": "H",
    "\u026a": "I",
    "\u1d0a": "J",
    "\u1d0b": "K",
    "\u029f": "L",
    "\u1d0d": "M",
    "\u0274": "N",
    "\u1d0f": "O",
    "\u1d18": "P",
    "\ua7af": "Q",
    "\u0280": "R",
    "\ua731": "S",
    "\u1d1b": "T",
    "\u1d1c": "U",
    "\u1d20": "V",
    "\u1d21": "W",
    "\u028f": "Y",
    "\u1d22": "Z",
}

_SUPPORTED_FALLBACK_ANCHORS: Final[frozenset[str]] = frozenset({"ls", "lm", "rs", "rm"})
_COMBINING_MARK_CATEGORIES: Final[frozenset[str]] = frozenset({"Mn", "Mc", "Me"})


def _is_combining_mark(*, category: str) -> bool:
    """Returns True for Unicode combining marks (`Mn`, `Mc`, and `Me`)."""
    return category in _COMBINING_MARK_CATEGORIES


FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont


class TextMeasurer(Protocol):
    """Protocol implemented by Pillow fonts and multi-font fallback stacks for width checks."""

    def getlength(self, text: str) -> float: ...


@dataclass(frozen=True, slots=True)
class FontEntry:
    """Loaded Pillow font paired with its supported Unicode code points (`None` means catch-all)."""

    font: FontType
    codepoints: frozenset[int] | None

    def supports(self, *, char: str) -> bool:
        """Returns True when this font can render `char`."""
        return self.codepoints is None or ord(char) in self.codepoints


@dataclass(frozen=True, slots=True)
class CardFontStack:
    """Ordered primary and fallback fonts used to render Unicode display names without tofu boxes."""

    entries: tuple[FontEntry, ...]

    def _select_entry_for_char(self, *, char: str, prev_entry: FontEntry | None) -> FontEntry:
        """Chooses the best font entry for `char`, keeping combining marks with their base glyph font."""
        # Keep combining marks (Mn/Mc/Me, like the dots in ᵕ̈ or Indic vowel signs) in the preceding font when
        # supported, otherwise they jump back to the primary font and render shifted off the base character.
        if (
            prev_entry is not None
            and _is_combining_mark(category=unicodedata.category(char))
            and prev_entry.supports(char=char)
        ):
            return prev_entry
        for entry in self.entries:
            if entry.supports(char=char):
                return entry
        return self.entries[0]

    @property
    def primary_font(self) -> FontType:
        """Returns the primary font used for baseline metrics and fast-path drawing."""
        return self.entries[0].font

    def supports(self, *, char: str) -> bool:
        """Returns True if any font in the stack declares support for `char`."""
        return any(entry.supports(char=char) for entry in self.entries)

    def split_runs(self, *, text: str) -> list[tuple[FontType, str]]:
        """Groups consecutive characters into `(font, substring)` runs sharing the same font."""
        if not text:
            return []

        runs: list[tuple[FontType, str]] = []
        current_entry: FontEntry | None = None
        current_chars: list[str] = []

        for ch in text:
            chosen = self._select_entry_for_char(char=ch, prev_entry=current_entry)
            if current_entry is None:
                current_entry = chosen
                current_chars = [ch]
            elif chosen is current_entry:
                current_chars.append(ch)
            else:
                runs.append((current_entry.font, "".join(current_chars)))
                current_entry = chosen
                current_chars = [ch]

        if current_entry is not None and current_chars:
            runs.append((current_entry.font, "".join(current_chars)))
        return runs

    def getlength(self, text: str) -> float:
        """Measures the total horizontal pixel width of `text` across all font fallback runs."""
        if not text:
            return 0.0
        return sum(font.getlength(run) for font, run in self.split_runs(text=text))


def _is_variation_selector(*, codepoint: int) -> bool:
    """Returns True for Unicode variation selectors that have no standalone visual glyph."""
    return (0xFE00 <= codepoint <= 0xFE0F) or (0xE0100 <= codepoint <= 0xE01EF)


def _is_letter_or_number(*, char: str) -> bool:
    """Returns True when `char` is a Unicode letter (`L*`) or number (`N*`)."""
    return unicodedata.category(char)[0] in {"L", "N"}


def _resolve_loaded_font_path(*, candidate: str, font: ImageFont.FreeTypeFont) -> str | None:
    """Returns a readable filesystem path for a loaded FreeType font, if one exists."""
    candidate_path = Path(candidate)
    if candidate_path.is_file():
        return str(candidate_path.resolve())
    raw_font_path = getattr(font, "path", None)
    if isinstance(raw_font_path, str):
        resolved = Path(raw_font_path)
        if resolved.is_file():
            return str(resolved.resolve())
    return None


def _build_font_candidate_list(
    *,
    bold: bool,
    bundled_font_path: Path,
    bold_candidates: Sequence[str],
    regular_candidates: Sequence[str],
) -> list[str]:
    """Builds a deduplicated ordered list of bundled and system font candidates."""
    raw_candidates: list[str] = []
    if bundled_font_path.is_file():
        raw_candidates.append(str(bundled_font_path))
    raw_candidates.extend(bold_candidates if bold else regular_candidates)

    deduped: list[str] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        path_obj = Path(candidate)
        key = str(path_obj.resolve()) if path_obj.is_file() else candidate
        if key in seen:
            continue
        seen.add(key)
        deduped.append(candidate)
    return deduped


def _emit_sanitized_fallback(
    *,
    char: str,
    font_stack: CardFontStack,
    out: list[str],
    has_base_char: bool,
) -> tuple[bool, bool]:
    """Attempts small-caps ASCII mapping or NFKC folding; returns `(has_base_char, dropped_unsupported)`."""
    mapped = _SMALL_CAPS_ASCII_MAP.get(char)
    if mapped is not None and font_stack.supports(char=mapped):
        out.append(mapped)
        return True, False

    # Fold mathematical bold/script and fullwidth letters down to renderable ASCII or Latin glyphs.
    folded = unicodedata.normalize("NFKC", char)
    if folded != char:
        emitted_visible = False
        dropped_any = False
        for fch in folded:
            if fch.isspace():
                out.append(" ")
                has_base_char = False
                continue
            fch_category = unicodedata.category(fch)
            is_mark = _is_combining_mark(category=fch_category)
            if font_stack.supports(char=fch):
                if is_mark and not has_base_char:
                    continue
                out.append(fch)
                emitted_visible = True
                if not is_mark:
                    has_base_char = True
            elif not is_mark:
                has_base_char = False
                dropped_any = True
        return has_base_char, (dropped_any or not emitted_visible)

    # Reset base tracking when an unsupported glyph is dropped so trailing combining marks drop with it.
    if not _is_combining_mark(category=unicodedata.category(char)):
        return False, True
    return has_base_char, False


@lru_cache(maxsize=64)
def extract_font_cmap_codepoints(*, font_path: str) -> frozenset[int]:
    """Reads supported Unicode code points from a TTF/OTF/TTC font's best `cmap` table via `fontTools`."""
    try:
        # Open lazily so only the `cmap` table is parsed and close immediately to keep RAM low.
        with TTFont(font_path, fontNumber=0, lazy=True) as font:
            cmap = font.getBestCmap()
    except (OSError, TTLibError, ValueError, KeyError, EOFError, struct.error):
        return frozenset()
    if not cmap:
        return frozenset()
    return frozenset(cmap.keys())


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


def load_font_stack(
    *,
    size: int,
    bold: bool = False,
    bundled_font_path: Path = BUNDLED_FONT_PATH,
    bold_candidates: Sequence[str] = BOLD_FONT_CANDIDATES,
    regular_candidates: Sequence[str] = REGULAR_FONT_CANDIDATES,
) -> CardFontStack:
    """Loads primary and non-redundant fallback fonts indexed by their supported Unicode code points."""
    candidates = _build_font_candidate_list(
        bold=bold,
        bundled_font_path=bundled_font_path,
        bold_candidates=bold_candidates,
        regular_candidates=regular_candidates,
    )

    entries: list[FontEntry] = []
    covered: set[int] = set()
    first_unknown_entry: FontEntry | None = None

    for candidate in candidates:
        try:
            font = ImageFont.truetype(candidate, size=size)
            apply_variable_weight(font=font, size=size, bold=bold)
        except OSError:
            continue

        resolved_path = _resolve_loaded_font_path(candidate=candidate, font=font)
        codepoints = extract_font_cmap_codepoints(font_path=resolved_path) if resolved_path is not None else frozenset()
        if not codepoints:
            # Defer fonts without readable cmap tables so they never shadow later fallback fonts.
            if first_unknown_entry is None:
                first_unknown_entry = FontEntry(font=font, codepoints=None)
            continue

        # Keep the primary font unconditionally; skip later fonts that add zero new code points to save RAM.
        if not entries or not codepoints.issubset(covered):
            entries.append(FontEntry(font=font, codepoints=codepoints))
            covered.update(codepoints)

    if entries:
        return CardFontStack(entries=tuple(entries))
    if first_unknown_entry is not None:
        return CardFontStack(entries=(first_unknown_entry,))
    return CardFontStack(entries=(FontEntry(font=ImageFont.load_default(size=size), codepoints=None),))


@lru_cache(maxsize=32)
def load_card_font_stack(*, size: int, bold: bool = False) -> CardFontStack:
    """Cached wrapper around `load_font_stack` using default bundled and system font candidates."""
    return load_font_stack(size=size, bold=bold)


def clear_card_font_caches() -> None:
    """Clears cached single fonts, fallback font stacks, and parsed TrueType cmap tables."""
    load_card_font.cache_clear()
    load_card_font_stack.cache_clear()
    extract_font_cmap_codepoints.cache_clear()


def sanitize_text_for_font_stack(
    *,
    text: str,
    font_stack: CardFontStack,
    fallback_text: str | None = None,
) -> str:
    """Removes or degrades glyphs unsupported by `font_stack`, falling back to `fallback_text` if unreadable."""
    original_has_alnum = any(_is_letter_or_number(char=ch) for ch in text)
    out: list[str] = []
    has_base_char = False
    dropped_unsupported = False

    # Strip control, format, and variation selector code points, then keep or degrade each visible glyph.
    for ch in text:
        category = unicodedata.category(ch)
        if category in {"Cc", "Cf"} or _is_variation_selector(codepoint=ord(ch)):
            continue
        if ch.isspace():
            out.append(" ")
            has_base_char = False
            continue
        if font_stack.supports(char=ch):
            is_mark = _is_combining_mark(category=category)
            if is_mark and not has_base_char:
                continue
            out.append(ch)
            if not is_mark:
                has_base_char = True
        else:
            has_base_char, dropped_char = _emit_sanitized_fallback(
                char=ch,
                font_stack=font_stack,
                out=out,
                has_base_char=has_base_char,
            )
            if dropped_char:
                dropped_unsupported = True

    cleaned = " ".join("".join(out).split())
    cleaned_has_alnum = any(_is_letter_or_number(char=ch) for ch in cleaned)

    # Fall back when empty, or when lost letters/numbers or dropped unsupported glyphs leave only stray punctuation.
    # Intentional fully-renderable punctuation/kaomoji names (like "!!!" or "^_^") stay intact.
    if not cleaned or ((original_has_alnum or dropped_unsupported) and not cleaned_has_alnum):
        if fallback_text is not None:
            sanitized_fallback = sanitize_text_for_font_stack(text=fallback_text, font_stack=font_stack)
            if sanitized_fallback:
                return sanitized_fallback
        return ""
    return cleaned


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
    font: TextMeasurer,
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


def draw_text_with_fallback(
    *,
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    font_stack: CardFontStack,
    fill: tuple[int, int, int, int],
    anchor: str = "ls",
) -> None:
    """Draws `text` using per-character font fallback runs aligned to a shared baseline."""
    if not text:
        return

    if anchor not in _SUPPORTED_FALLBACK_ANCHORS:
        raise ValueError(f"Unsupported anchor for fallback text drawing: {anchor!r}")

    runs = font_stack.split_runs(text=text)
    # Fast path: normal names using only the primary font render identically to direct Pillow calls.
    if len(runs) == 1 and runs[0][0] is font_stack.primary_font:
        draw.text(xy, text, font=runs[0][0], fill=fill, anchor=anchor)
        return

    # Align all runs to one baseline calculated from the primary font so mixed scripts sit evenly.
    start_x = xy[0] - font_stack.getlength(text) if anchor.startswith("r") else xy[0]
    baseline_y = (
        xy[1]
        if anchor.endswith("s")
        else compute_centered_baseline_y(draw=draw, font=font_stack.primary_font, center_y=round(xy[1]))
    )

    cursor_x = start_x
    for run_font, run_text in runs:
        draw.text((cursor_x, baseline_y), run_text, font=run_font, fill=fill, anchor="ls")
        cursor_x += run_font.getlength(run_text)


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
