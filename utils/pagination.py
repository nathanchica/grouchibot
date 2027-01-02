from dataclasses import dataclass

from utils.constants import MAX_BIGINT, MIN_BIGINT
from utils.validation import require_non_negative_int, require_positive_int, require_strict_int


@dataclass(frozen=True, slots=True, kw_only=True)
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
    # Validate inputs against strict integer types and PostgreSQL BIGINT bounds.
    validated_total = require_non_negative_int(value=total_count, name="total_count")
    if validated_total > MAX_BIGINT:
        raise ValueError(f"total_count must be at most {MAX_BIGINT}")

    validated_page = require_strict_int(value=page, name="page")
    if validated_page < MIN_BIGINT or validated_page > MAX_BIGINT:
        raise ValueError(f"page must be between {MIN_BIGINT} and {MAX_BIGINT}")

    validated_page_size = require_positive_int(value=page_size, name="page_size")
    if validated_page_size > MAX_BIGINT:
        raise ValueError(f"page_size must be at most {MAX_BIGINT}")

    if validated_total == 0:
        return PageBounds(
            page=0,
            page_size=validated_page_size,
            total_count=0,
            total_pages=1,
            offset=0,
        )

    total_pages = (validated_total + validated_page_size - 1) // validated_page_size
    clamped_page = max(0, min(validated_page, total_pages - 1))
    return PageBounds(
        page=clamped_page,
        page_size=validated_page_size,
        total_count=validated_total,
        total_pages=total_pages,
        offset=clamped_page * validated_page_size,
    )
