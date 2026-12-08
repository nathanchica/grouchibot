from dataclasses import dataclass

from data.common.validators import BigInt, DataInputModel, NonNegativeBigInt, PositiveBigInt


class _PageBoundsInput(DataInputModel):
    total_count: NonNegativeBigInt
    page: BigInt
    page_size: PositiveBigInt


@dataclass(frozen=True, slots=True)
class PageBounds:
    """Clamped zero-based pagination bounds computed from `total_count`, `page`, and `page_size`."""

    page: int
    page_size: int
    total_count: int
    total_pages: int
    offset: int


def compute_page_bounds(
    *,
    total_count: int,
    page: int,
    page_size: int,
) -> PageBounds:
    """Computes clamped zero-based page bounds and SQL offset for paginated queries."""
    params = _PageBoundsInput(
        total_count=total_count,
        page=page,
        page_size=page_size,
    )

    if params.total_count == 0:
        return PageBounds(
            page=0,
            page_size=params.page_size,
            total_count=0,
            total_pages=1,
            offset=0,
        )

    total_pages = (params.total_count + params.page_size - 1) // params.page_size
    clamped_page = max(0, min(params.page, total_pages - 1))
    return PageBounds(
        page=clamped_page,
        page_size=params.page_size,
        total_count=params.total_count,
        total_pages=total_pages,
        offset=clamped_page * params.page_size,
    )
