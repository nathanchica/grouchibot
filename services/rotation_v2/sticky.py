"""Runtime sticky claim board state and store protocol for rotation v2."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from services.rotation_v2.constants import MAX_STICKY_DISPLAY_GAPS


@dataclass(frozen=True, slots=True)
class ClaimableGapDescriptor:
    """Summary of one active or imminent OPEN or Needs Cover gap for a sticky board."""

    slot_id: UUID
    team_name: str
    slot_name: str
    gap_start_utc: datetime
    gap_end_utc: datetime
    is_needs_cover: bool = False
    fill_request_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class StickyChannelState:
    """In-memory state tracking a running rotation channel's bottom sticky claim board."""

    server_id: int
    channel_id: int
    rotation_id: UUID
    sticky_message_id: int
    last_seen_message_id: int
    claimable_gaps: tuple[ClaimableGapDescriptor, ...] = ()
    has_multiple_teams: bool = False

    @property
    def visible_gaps(self) -> tuple[ClaimableGapDescriptor, ...]:
        """Returns the first slice of gaps that fit within Discord's select-menu limit."""
        return self.claimable_gaps[:MAX_STICKY_DISPLAY_GAPS]

    @property
    def overflow_gap_count(self) -> int:
        """Returns how many additional claimable gaps exceed the visible display cap."""
        return max(0, len(self.claimable_gaps) - MAX_STICKY_DISPLAY_GAPS)


@runtime_checkable
class StickyBoardStoreProtocol(Protocol):
    """In-memory runtime store tracking sticky claim board messages per channel."""

    def peek(self, *, channel_id: int) -> StickyChannelState | None: ...

    def put(self, state: StickyChannelState) -> bool:
        """Stores `state` and evicts any prior channel entry for the same `rotation_id`."""
        ...

    def record_message_seen(self, *, channel_id: int, message_id: int) -> StickyChannelState | None: ...

    def delete(
        self,
        *,
        channel_id: int | None = None,
        rotation_id: UUID | None = None,
        server_id: int | None = None,
    ) -> bool:
        """Removes sticky entries matching any provided filter.

        Implementations must raise `ValueError` when all three filters are `None`.
        """
        ...
