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


@dataclass(frozen=True, slots=True)
class FameMessageReactionResult:
    """Outcome of recording a join-in reaction on a tracked fame message."""

    applied: bool
    message_id: int
    reply_message_id: int | None
    server_id: int
    channel_id: int
    actor_id: int
    display_target_ids: tuple[int, ...]
    receiver_ids: tuple[int, ...]
    emoji_display: str
    join_count: int
