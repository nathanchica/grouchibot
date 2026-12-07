import math
from dataclasses import dataclass

from data.common.validators import validate_int, validate_positive_int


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
    validated_count = validate_int(total_count, field_name="total_count")
    if validated_count < 0:
        raise ValueError("total_count cannot be negative")
    validated_page = validate_int(page, field_name="page")
    validated_page_size = validate_positive_int(page_size, field_name="page_size")

    if validated_count == 0:
        return PageBounds(
            page=0,
            page_size=validated_page_size,
            total_count=0,
            total_pages=1,
            offset=0,
        )

    total_pages = math.ceil(validated_count / validated_page_size)
    clamped_page = max(0, min(validated_page, total_pages - 1))
    return PageBounds(
        page=clamped_page,
        page_size=validated_page_size,
        total_count=validated_count,
        total_pages=total_pages,
        offset=clamped_page * validated_page_size,
    )
