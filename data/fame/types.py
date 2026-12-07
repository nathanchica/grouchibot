from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class UserFameTotalEntry:
    """Single ranked user entry on a server fame totals page."""

    user_id: int
    total_fame: int
    delta: int = 0


@dataclass(frozen=True, slots=True)
class UserFameTotalsPage:
    """Paginated slice of server fame rankings with recent transaction deltas."""

    entries: tuple[UserFameTotalEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int
