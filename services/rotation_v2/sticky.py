"""Runtime sticky claim board state, store protocol, and concrete in-memory store for rotation v2."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Protocol
from uuid import UUID

from data import client
from data.client import DbLifecycleState
from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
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

    def __post_init__(self) -> None:
        """Validates labels and normalizes the gap window to aware UTC with positive duration."""
        if not self.team_name.strip():
            raise ValueError("team_name must not be blank")
        if not self.slot_name.strip():
            raise ValueError("slot_name must not be blank")
        start_utc = ensure_utc_datetime(self.gap_start_utc)
        end_utc = ensure_utc_datetime(self.gap_end_utc)
        if end_utc <= start_utc:
            raise ValueError("gap_end_utc must be after gap_start_utc")
        object.__setattr__(self, "gap_start_utc", start_utc)
        object.__setattr__(self, "gap_end_utc", end_utc)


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

    def __post_init__(self) -> None:
        """Validates Discord snowflake IDs and monotonic message tracking."""
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        validate_positive_snowflake(value=self.sticky_message_id, field_name="sticky_message_id")
        validate_positive_snowflake(value=self.last_seen_message_id, field_name="last_seen_message_id")
        if self.last_seen_message_id < self.sticky_message_id:
            raise ValueError("last_seen_message_id must be greater than or equal to sticky_message_id")

    @property
    def is_buried(self) -> bool:
        """Returns True when a newer message has been observed below the sticky board."""
        return self.last_seen_message_id > self.sticky_message_id

    @property
    def visible_gaps(self) -> tuple[ClaimableGapDescriptor, ...]:
        """Returns the first slice of gaps that fit within Discord's select-menu limit."""
        return self.claimable_gaps[:MAX_STICKY_DISPLAY_GAPS]

    @property
    def overflow_gap_count(self) -> int:
        """Returns how many additional claimable gaps exceed the visible display cap."""
        return max(0, len(self.claimable_gaps) - MAX_STICKY_DISPLAY_GAPS)


class StickyBoardStoreProtocol(Protocol):
    """In-memory runtime store tracking sticky claim board messages per channel."""

    def peek(self, *, channel_id: int) -> StickyChannelState | None: ...

    def peek_by_rotation(self, *, rotation_id: UUID) -> StickyChannelState | None: ...

    def peek_all(self, *, server_id: int | None = None) -> tuple[StickyChannelState, ...]: ...

    def put(self, state: StickyChannelState, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
        """Stores `state` and evicts any prior channel entry for the same `rotation_id`."""
        ...

    def record_message_seen(
        self,
        *,
        channel_id: int,
        message_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> StickyChannelState | None: ...

    def delete(
        self,
        *,
        channel_id: int | None = None,
        rotation_id: UUID | None = None,
        server_id: int | None = None,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Removes sticky entries matching any provided filter.

        Implementations must raise `ValueError` when all three filters are `None`.
        """
        ...

    def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool: ...


class StickyBoardStore:
    """DB-lifecycle-isolated in-memory store tracking sticky claim board messages with O(1) rotation lookup."""

    def __init__(self, *, lifecycle_state_provider: Callable[[], DbLifecycleState] | None = None) -> None:
        self._lifecycle_state_provider = lifecycle_state_provider
        self._lifecycle_state: DbLifecycleState | None = None
        self._states_by_channel: dict[int, StickyChannelState] = {}
        self._channel_by_rotation: dict[UUID, int] = {}

    def _current_lifecycle_state(self) -> DbLifecycleState:
        # Resolve dynamically from `data.client` so monkeypatches/rebinds stay aligned with AuthoritativeCache.
        if self._lifecycle_state_provider is not None:
            return self._lifecycle_state_provider()
        return client.get_db_lifecycle_state()

    def _matches_active_lifecycle_state(self, *, lifecycle_state: DbLifecycleState | None) -> DbLifecycleState | None:
        active_lifecycle_state = self._current_lifecycle_state()
        if lifecycle_state is not None and active_lifecycle_state != lifecycle_state:
            return None
        return active_lifecycle_state

    def _ensure_active_lifecycle_state(self, *, lifecycle_state: DbLifecycleState | None) -> DbLifecycleState | None:
        active_lifecycle_state = self._matches_active_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None:
            return None
        # Clear stale entries whenever the DB client lifecycle state changes (e.g. reconnect/reset).
        if self._lifecycle_state != active_lifecycle_state:
            self._states_by_channel.clear()
            self._channel_by_rotation.clear()
            self._lifecycle_state = active_lifecycle_state
        return active_lifecycle_state

    def _pop_channel(self, *, channel_id: int) -> StickyChannelState | None:
        removed = self._states_by_channel.pop(channel_id, None)
        if removed is not None and self._channel_by_rotation.get(removed.rotation_id) == channel_id:
            self._channel_by_rotation.pop(removed.rotation_id, None)
        return removed

    def peek(self, *, channel_id: int) -> StickyChannelState | None:
        """Synchronously returns the active lifecycle state sticky state for `channel_id`, or `None`."""
        if self._lifecycle_state != self._current_lifecycle_state():
            return None
        return self._states_by_channel.get(channel_id)

    def peek_by_rotation(self, *, rotation_id: UUID) -> StickyChannelState | None:
        """Synchronously returns the active lifecycle state sticky state for `rotation_id`, or `None`."""
        if self._lifecycle_state != self._current_lifecycle_state():
            return None
        channel_id = self._channel_by_rotation.get(rotation_id)
        if channel_id is None:
            return None
        return self._states_by_channel.get(channel_id)

    def peek_all(self, *, server_id: int | None = None) -> tuple[StickyChannelState, ...]:
        """Returns active lifecycle state sticky states (optionally for one server) sorted by server and channel."""
        if self._lifecycle_state != self._current_lifecycle_state():
            return ()
        states = (
            state for state in self._states_by_channel.values() if server_id is None or state.server_id == server_id
        )
        return tuple(sorted(states, key=lambda state: (state.server_id, state.channel_id)))

    def put(self, state: StickyChannelState, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
        """Stores `state`, evicting any prior entry for its `rotation_id` or `channel_id`."""
        if self._ensure_active_lifecycle_state(lifecycle_state=lifecycle_state) is None:
            return False
        # Keep both primary (channel) and secondary (rotation) indexes consistent on moves and takeovers.
        previous_channel = self._channel_by_rotation.pop(state.rotation_id, None)
        if previous_channel is not None:
            self._pop_channel(channel_id=previous_channel)
        self._pop_channel(channel_id=state.channel_id)
        self._states_by_channel[state.channel_id] = state
        self._channel_by_rotation[state.rotation_id] = state.channel_id
        return True

    def record_message_seen(
        self,
        *,
        channel_id: int,
        message_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> StickyChannelState | None:
        """Advances `last_seen_message_id` for a tracked sticky channel, returning `None` if untracked."""
        validate_positive_snowflake(value=message_id, field_name="message_id")
        active_lifecycle_state = self._matches_active_lifecycle_state(lifecycle_state=lifecycle_state)
        if active_lifecycle_state is None or self._lifecycle_state != active_lifecycle_state:
            return None
        current = self._states_by_channel.get(channel_id)
        if current is None:
            return None
        if message_id == current.sticky_message_id or message_id <= current.last_seen_message_id:
            return current
        updated = replace(current, last_seen_message_id=message_id)
        self._states_by_channel[channel_id] = updated
        return updated

    def delete(
        self,
        *,
        channel_id: int | None = None,
        rotation_id: UUID | None = None,
        server_id: int | None = None,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Removes sticky entries matching any provided filter, raising if all filters are `None`."""
        if channel_id is None and rotation_id is None and server_id is None:
            raise ValueError("At least one of channel_id, rotation_id, or server_id must be provided")
        active_lifecycle_state = self._matches_active_lifecycle_state(lifecycle_state=lifecycle_state)
        if (
            active_lifecycle_state is None
            or self._lifecycle_state != active_lifecycle_state
            or not self._states_by_channel
        ):
            return False

        # O(1) fast path for single-channel deletion.
        if channel_id is not None and rotation_id is None and server_id is None:
            return self._pop_channel(channel_id=channel_id) is not None

        # O(1) fast path for single-rotation deletion.
        if rotation_id is not None and channel_id is None and server_id is None:
            target_channel_id = self._channel_by_rotation.get(rotation_id)
            if target_channel_id is None:
                return False
            return self._pop_channel(channel_id=target_channel_id) is not None

        to_remove = [
            cached_channel_id
            for cached_channel_id, state in self._states_by_channel.items()
            if (channel_id is not None and cached_channel_id == channel_id)
            or (rotation_id is not None and state.rotation_id == rotation_id)
            or (server_id is not None and state.server_id == server_id)
        ]
        for cached_channel_id in to_remove:
            self._pop_channel(channel_id=cached_channel_id)
        return bool(to_remove)

    def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
        """Clears all sticky board entries when `lifecycle_state` still matches the active DB lifecycle state."""
        if self._matches_active_lifecycle_state(lifecycle_state=lifecycle_state) is None:
            return False
        self._states_by_channel.clear()
        self._channel_by_rotation.clear()
        self._lifecycle_state = None
        return True


_default_sticky_store: Final[StickyBoardStore] = StickyBoardStore()


def get_sticky_board_store() -> StickyBoardStore:
    """Returns the process-wide default `StickyBoardStore` instance."""
    return _default_sticky_store


def clear_sticky_board_store(*, lifecycle_state: DbLifecycleState | None = None) -> bool:
    """Clears the process-wide default `StickyBoardStore` instance."""
    return _default_sticky_store.clear(lifecycle_state=lifecycle_state)
