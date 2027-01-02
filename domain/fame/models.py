"""Pure frozen DTOs and action specs for fame commands, boards, and reactions."""

from dataclasses import dataclass
from typing import Final, Literal

from domain.fame.constants import FameAction, FameSource

FameJoinReactionStatus = Literal["not_found", "ineligible", "ready", "error"]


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


@dataclass(frozen=True, slots=True)
class FameActionSpec:
    """Immutable configuration bundling the action verb, past tense, delta, and audit source."""

    action: FameAction
    action_past: str
    delta: int
    source: FameSource
    include_join_in_reaction: bool = False


SLASH_RAISE_FAME: Final[FameActionSpec] = FameActionSpec(
    action="raise",
    action_past="raised",
    delta=1,
    source=FameSource.FAME_RAISE_COMMAND,
    include_join_in_reaction=False,
)
SLASH_DROP_FAME: Final[FameActionSpec] = FameActionSpec(
    action="drop",
    action_past="dropped",
    delta=-1,
    source=FameSource.FAME_DROP_COMMAND,
    include_join_in_reaction=False,
)
MENTION_RAISE_FAME: Final[FameActionSpec] = FameActionSpec(
    action="raise",
    action_past="raised",
    delta=1,
    source=FameSource.FAME_MENTION_COMMAND,
    include_join_in_reaction=True,
)
MENTION_DROP_FAME: Final[FameActionSpec] = FameActionSpec(
    action="drop",
    action_past="dropped",
    delta=-1,
    source=FameSource.DEFAME_MENTION_COMMAND,
    include_join_in_reaction=False,
)


@dataclass(frozen=True, slots=True)
class FameProfileSummary:
    """Resolved fame total and server embed color for `/fame check`."""

    total_fame: int
    embed_color: int


@dataclass(frozen=True, slots=True)
class FameJoinReactionCheck:
    """Result of checking whether a reaction targets a tracked fame message and is eligible."""

    status: FameJoinReactionStatus


@dataclass(frozen=True, slots=True)
class FameReplyReactionUpdate:
    """Data required to edit a tracked fame reply message after a join-in reaction succeeds."""

    server_id: int
    channel_id: int
    reply_message_id: int
    actor_id: int
    display_target_ids: tuple[int, ...]
    emoji_display: str
    join_count: int
