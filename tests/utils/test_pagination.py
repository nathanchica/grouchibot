import dataclasses
from typing import Any

import pytest

from utils.constants import MAX_BIGINT, MIN_BIGINT
from utils.pagination import PageBounds, compute_page_bounds


def test_page_bounds_is_frozen_and_kw_only() -> None:
    bounds = PageBounds(page=0, page_size=25, total_count=10, total_pages=1, offset=0)
    assert dataclasses.is_dataclass(bounds)
    with pytest.raises(dataclasses.FrozenInstanceError):
        bounds.page = 1  # type: ignore[misc]
    with pytest.raises(TypeError):
        PageBounds(0, 25, 10, 1, 0)  # type: ignore[misc]


@pytest.mark.parametrize("page", [-5, 0, 1, 5, MIN_BIGINT, MAX_BIGINT])
def test_compute_page_bounds_empty_total_count(page: int) -> None:
    bounds = compute_page_bounds(total_count=0, page=page, page_size=25)
    assert bounds == PageBounds(page=0, page_size=25, total_count=0, total_pages=1, offset=0)


@pytest.mark.parametrize(
    ("total_count", "page", "page_size", "expected"),
    [
        # Exact multiple
        (50, 0, 25, PageBounds(page=0, page_size=25, total_count=50, total_pages=2, offset=0)),
        (50, 1, 25, PageBounds(page=1, page_size=25, total_count=50, total_pages=2, offset=25)),
        (50, 2, 25, PageBounds(page=1, page_size=25, total_count=50, total_pages=2, offset=25)),
        # +1 overflow onto next page
        (51, 2, 25, PageBounds(page=2, page_size=25, total_count=51, total_pages=3, offset=50)),
        # Clamping low and high
        (51, -3, 25, PageBounds(page=0, page_size=25, total_count=51, total_pages=3, offset=0)),
        (51, 99, 25, PageBounds(page=2, page_size=25, total_count=51, total_pages=3, offset=50)),
        (51, MIN_BIGINT, 25, PageBounds(page=0, page_size=25, total_count=51, total_pages=3, offset=0)),
        (51, MAX_BIGINT, 25, PageBounds(page=2, page_size=25, total_count=51, total_pages=3, offset=50)),
        # Large BIGINT values
        (
            9007199254740993,
            9007199254740992,
            1,
            PageBounds(
                page=9007199254740992,
                page_size=1,
                total_count=9007199254740993,
                total_pages=9007199254740993,
                offset=9007199254740992,
            ),
        ),
        (
            MAX_BIGINT,
            MAX_BIGINT,
            MAX_BIGINT,
            PageBounds(page=0, page_size=MAX_BIGINT, total_count=MAX_BIGINT, total_pages=1, offset=0),
        ),
        (
            MAX_BIGINT,
            MAX_BIGINT,
            1,
            PageBounds(
                page=MAX_BIGINT - 1, page_size=1, total_count=MAX_BIGINT, total_pages=MAX_BIGINT, offset=MAX_BIGINT - 1
            ),
        ),
    ],
)
def test_compute_page_bounds_math_and_clamping(
    total_count: int,
    page: int,
    page_size: int,
    expected: PageBounds,
) -> None:
    assert compute_page_bounds(total_count=total_count, page=page, page_size=page_size) == expected


@pytest.mark.parametrize("bad_total", [-1, MAX_BIGINT + 1, True, False, 1.0, "1", None])
def test_compute_page_bounds_rejects_invalid_total_count(bad_total: Any) -> None:
    with pytest.raises(ValueError, match="total_count"):
        compute_page_bounds(total_count=bad_total, page=0, page_size=25)


@pytest.mark.parametrize("bad_page", [MIN_BIGINT - 1, MAX_BIGINT + 1, True, False, 1.0, "1", None])
def test_compute_page_bounds_rejects_invalid_page(bad_page: Any) -> None:
    with pytest.raises(ValueError, match="page"):
        compute_page_bounds(total_count=10, page=bad_page, page_size=25)


@pytest.mark.parametrize("bad_page_size", [0, -1, MAX_BIGINT + 1, True, False, 1.0, "1", None])
def test_compute_page_bounds_rejects_invalid_page_size(bad_page_size: Any) -> None:
    with pytest.raises(ValueError, match="page_size"):
        compute_page_bounds(total_count=10, page=0, page_size=bad_page_size)
