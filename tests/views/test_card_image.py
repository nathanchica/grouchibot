"""Unit tests for shared variable-font weight handling in `views.card_image`."""

from unittest.mock import MagicMock

import pytest
from PIL import ImageFont

from views.card_image import apply_variable_weight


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
