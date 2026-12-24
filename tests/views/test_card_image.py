"""Unit tests for shared font fallback, glyph sanitization, and variable-font handling in `views.card_image`."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageDraw, ImageFont

from views.card_image import (
    BUNDLED_FONT_PATH,
    CardFontStack,
    FontEntry,
    apply_variable_weight,
    draw_text_with_fallback,
    extract_font_cmap_codepoints,
    load_card_font_stack,
    load_font_stack,
    sanitize_text_for_font_stack,
    truncate_text_to_width,
)

_DEJAVU_BOLD = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
_MOCHINUTS_NAME = "ᴍᴏᴄʜɪɴᴜᴛꜱ | ꜱᴇʀᴇɴɪᴛʏ ᵕ̈"


def _make_font(*, axes: list[dict[str, object]]) -> MagicMock:
    """Builds a specced FreeTypeFont mock returning the provided variation axes."""
    font = MagicMock(spec=ImageFont.FreeTypeFont)
    font.get_variation_axes = MagicMock(return_value=axes)
    font.set_variation_by_axes = MagicMock()
    return font


def test_apply_variable_weight_clamps_weight_and_optical_size_and_keeps_unknown_defaults() -> None:
    axes: list[dict[str, object]] = [
        {"name": b"Weight", "minimum": 550, "maximum": 650, "default": 600},
        {"name": b"Optical size", "minimum": 14, "maximum": 72, "default": 24},
        {"name": b"Slant", "minimum": -10, "maximum": 0, "default": -5},
    ]

    # Bold targets weight 700 (clamped to 650) and size 10 (clamped to 14), keeping Slant at its default.
    bold_font = _make_font(axes=axes)
    apply_variable_weight(font=bold_font, size=10, bold=True)
    bold_font.set_variation_by_axes.assert_called_once_with([650, 14, -5])

    # Regular targets weight 500 (clamped to 550) and keeps in-range optical size 20.
    regular_font = _make_font(axes=axes)
    apply_variable_weight(font=regular_font, size=20, bold=False)
    regular_font.set_variation_by_axes.assert_called_once_with([550, 20, -5])


def test_apply_variable_weight_falls_back_to_default_when_bounds_are_none_or_missing() -> None:
    # Explicit None bounds on Weight and Optical size fall back to each axis default.
    none_bounds_font = _make_font(
        axes=[
            {"name": b"Weight", "minimum": None, "maximum": 900, "default": 400},
            {"name": b"Optical size", "minimum": 8, "maximum": None, "default": 16},
        ]
    )
    apply_variable_weight(font=none_bounds_font, size=22, bold=True)
    none_bounds_font.set_variation_by_axes.assert_called_once_with([400, 16])

    # Partial axis dicts omitting minimum/maximum keys still resolve cleanly via .get(...).
    partial_axes_font = _make_font(
        axes=[
            {"name": b"Weight", "default": 450},
            {"name": b"Optical size", "minimum": 8, "default": 18},
            {"default": 100},
        ]
    )
    apply_variable_weight(font=partial_axes_font, size=22, bold=True)
    partial_axes_font.set_variation_by_axes.assert_called_once_with([450, 18, 100])


@pytest.mark.parametrize(
    "axes",
    [
        [{"name": b"Weight", "minimum": None, "maximum": 900, "default": None}],
        [{"name": b"Optical size", "minimum": 8, "maximum": None, "default": None}],
        [{"name": b"Slant", "minimum": -10, "maximum": 0, "default": None}],
        [{"name": b"Weight"}],
        [{}],
        [
            {"name": b"Weight", "minimum": 300, "maximum": 900, "default": 400},
            {"name": b"Optical size", "minimum": 8},
        ],
    ],
)
def test_apply_variable_weight_returns_early_when_default_missing_or_none(
    axes: list[dict[str, object]],
) -> None:
    font = _make_font(axes=axes)
    apply_variable_weight(font=font, size=20, bold=True)
    font.set_variation_by_axes.assert_not_called()


def test_apply_variable_weight_handles_empty_axes_and_freetype_errors() -> None:
    empty_font = _make_font(axes=[])
    apply_variable_weight(font=empty_font, size=20, bold=True)
    empty_font.set_variation_by_axes.assert_not_called()

    unreadable_font = _make_font(axes=[])
    unreadable_font.get_variation_axes = MagicMock(side_effect=OSError("no axes"))
    apply_variable_weight(font=unreadable_font, size=20, bold=True)
    unreadable_font.set_variation_by_axes.assert_not_called()

    failing_set_font = _make_font(axes=[{"name": b"Weight", "minimum": 300, "maximum": 900, "default": 400}])
    failing_set_font.set_variation_by_axes = MagicMock(side_effect=ValueError("unsupported"))
    apply_variable_weight(font=failing_set_font, size=20, bold=True)
    failing_set_font.set_variation_by_axes.assert_called_once_with([700])


def test_extract_font_cmap_codepoints_and_bad_files(tmp_path: Path) -> None:
    rubik_cps = extract_font_cmap_codepoints(font_path=str(BUNDLED_FONT_PATH))
    assert ord("A") in rubik_cps
    assert ord("|") in rubik_cps
    assert ord("ᴍ") not in rubik_cps
    assert ord("ᵕ") not in rubik_cps
    assert 0x0308 in rubik_cps

    if _DEJAVU_BOLD.is_file():
        dejavu_cps = extract_font_cmap_codepoints(font_path=str(_DEJAVU_BOLD))
        assert all(ord(ch) in dejavu_cps for ch in _MOCHINUTS_NAME)

    assert extract_font_cmap_codepoints(font_path=str(tmp_path / "missing.ttf")) == frozenset()
    bad_font = tmp_path / "corrupt.ttf"
    bad_font.write_bytes(b"not a valid font file")
    assert extract_font_cmap_codepoints(font_path=str(bad_font)) == frozenset()
    tiny_font = tmp_path / "tiny.ttf"
    tiny_font.write_bytes(b"tiny")
    assert extract_font_cmap_codepoints(font_path=str(tiny_font)) == frozenset()
    trunc_ttc = tmp_path / "truncated.ttc"
    trunc_ttc.write_bytes(b"ttcf\x00\x01\x00\x00\x00\x00\x00\x01")
    assert extract_font_cmap_codepoints(font_path=str(trunc_ttc)) == frozenset()


def test_card_font_stack_splits_runs_and_keeps_combining_marks_with_base_glyph() -> None:
    stack = load_card_font_stack(size=20, bold=True)
    if _DEJAVU_BOLD.is_file():
        assert len(stack.entries) >= 2
        assert all(stack.supports(char=ch) for ch in _MOCHINUTS_NAME)

        runs = stack.split_runs(text=_MOCHINUTS_NAME)
        primary = stack.primary_font
        # The pipe separator stays in the primary Rubik font, while small-caps and `ᵕ̈` stay together in DejaVu.
        assert any(font is primary and "|" in run_text for font, run_text in runs)
        assert any(font is not primary and "ᵕ\u0308" in run_text for font, run_text in runs)
        assert "".join(run_text for _, run_text in runs) == _MOCHINUTS_NAME
        assert stack.getlength(_MOCHINUTS_NAME) > 0
    assert stack.getlength("") == 0.0

    # Partially dropped or whitespace-only NFKC decompositions fall back instead of leaking stray punctuation.
    assert sanitize_text_for_font_stack(text="㈱", font_stack=stack, fallback_text="corp_user") == "corp_user"
    assert sanitize_text_for_font_stack(text="㈀", font_stack=stack, fallback_text="hangul_user") == "hangul_user"
    assert (
        sanitize_text_for_font_stack(text="\u309b | \u309b", font_stack=stack, fallback_text="kana_user") == "kana_user"
    )

    # Pure Rubik fallback stack degrades small-caps to readable ASCII uppercase and folds math bold.
    rubik_only = load_font_stack(
        size=20,
        bold=True,
        bundled_font_path=BUNDLED_FONT_PATH,
        bold_candidates=(),
        regular_candidates=(),
    )
    assert len(rubik_only.entries) == 1
    assert sanitize_text_for_font_stack(text=_MOCHINUTS_NAME, font_stack=rubik_only) == "MOCHINUTS | SERENITY"
    math_bold_mochi = "\U0001d40c\U0001d428\U0001d41c\U0001d421\U0001d422"
    assert sanitize_text_for_font_stack(text=math_bold_mochi, font_stack=rubik_only) == "Mochi"
    assert sanitize_text_for_font_stack(text="🌸✨", font_stack=rubik_only, fallback_text="sakura_99") == "sakura_99"
    assert sanitize_text_for_font_stack(text="🌸 | ✨", font_stack=rubik_only) == ""
    assert sanitize_text_for_font_stack(text="🌸 | ✨", font_stack=rubik_only, fallback_text="sakura_99") == "sakura_99"
    assert sanitize_text_for_font_stack(text="!!!", font_stack=rubik_only, fallback_text="bang_user") == "!!!"
    assert sanitize_text_for_font_stack(text="^_^", font_stack=rubik_only, fallback_text="smile_user") == "^_^"
    assert sanitize_text_for_font_stack(text="\u200d\ufe0f\u0308", font_stack=rubik_only) == ""

    # Unsupported letters with remaining punctuation still trigger fallback_text so names never become "|".
    fake_ascii_only = CardFontStack(
        entries=(FontEntry(font=rubik_only.primary_font, codepoints=frozenset(range(32, 127))),)
    )
    assert (
        sanitize_text_for_font_stack(text="한글 | テスト", font_stack=fake_ascii_only, fallback_text="hana_user")
        == "hana_user"
    )

    # Combining spacing (`Mc`) and enclosing (`Me`) marks stay with their base glyph font and drop without a base.
    base_font = rubik_only.primary_font
    alt_font = MagicMock()
    alt_font.getlength = MagicMock(return_value=10.0)
    mc_mark = "\u093e"  # Devanagari vowel sign AA (category Mc)
    me_mark = "\u20dd"  # Combining enclosing circle (category Me)
    mark_stack = CardFontStack(
        entries=(
            FontEntry(font=base_font, codepoints=frozenset({ord("A"), ord(mc_mark), ord(me_mark)})),
            FontEntry(font=alt_font, codepoints=frozenset({ord("\u0915"), ord(mc_mark), ord(me_mark)})),
        )
    )
    assert mark_stack.split_runs(text=f"\u0915{mc_mark}{me_mark}A") == [
        (alt_font, f"\u0915{mc_mark}{me_mark}"),
        (base_font, "A"),
    ]
    assert sanitize_text_for_font_stack(text=f"{mc_mark}{me_mark}", font_stack=mark_stack) == ""
    assert sanitize_text_for_font_stack(text=f"\u4e00{mc_mark}{me_mark}", font_stack=mark_stack) == ""
    assert sanitize_text_for_font_stack(text=f"\u4e00{mc_mark}A", font_stack=mark_stack) == "A"


def test_truncate_and_draw_text_with_fallback_anchors() -> None:
    stack = load_card_font_stack(size=20, bold=True)
    truncated = truncate_text_to_width(text=_MOCHINUTS_NAME, font=stack, max_width=140, ellipsis="...")
    assert truncated.endswith("...")
    assert stack.getlength(truncated) <= 140

    canvas = Image.new("RGBA", (420, 120), (20, 27, 41, 255))
    draw = ImageDraw.Draw(canvas)
    white = (255, 255, 255, 255)

    draw_text_with_fallback(draw=draw, xy=(10, 30), text="Alice", font_stack=stack, fill=white, anchor="ls")
    draw_text_with_fallback(draw=draw, xy=(10, 60), text=_MOCHINUTS_NAME, font_stack=stack, fill=white, anchor="lm")
    draw_text_with_fallback(draw=draw, xy=(410, 90), text=_MOCHINUTS_NAME, font_stack=stack, fill=white, anchor="rs")
    draw_text_with_fallback(draw=draw, xy=(410, 30), text=_MOCHINUTS_NAME, font_stack=stack, fill=white, anchor="rm")
    draw_text_with_fallback(draw=draw, xy=(10, 10), text="", font_stack=stack, fill=white, anchor="ls")

    with pytest.raises(ValueError, match="Unsupported anchor"):
        draw_text_with_fallback(draw=draw, xy=(10, 30), text="Alice", font_stack=stack, fill=white, anchor="mm")
    with pytest.raises(ValueError, match="Unsupported anchor"):
        draw_text_with_fallback(draw=draw, xy=(10, 30), text=_MOCHINUTS_NAME, font_stack=stack, fill=white, anchor="mm")

    # Confirm bright text pixels were actually drawn in the fallback region.
    if _DEJAVU_BOLD.is_file():
        assert any(canvas.getpixel((x, y)) == white for x in range(10, 260) for y in range(45, 75))
