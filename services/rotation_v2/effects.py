"""Post-commit side-effect descriptors emitted by rotation v2 service operations."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import RotationStatus, RotationWakeKind
from data.rotation_v2.types import CachedRotationChannelBinding


@dataclass(frozen=True, slots=True)
class PutChannelBindingEffect:
    """Post-commit effect storing or replacing one cached rotation channel binding."""

    binding: CachedRotationChannelBinding

    @property
    def server_id(self) -> int:
        """Returns the server ID owning `binding`."""
        return self.binding.server_id


@dataclass(frozen=True, slots=True)
class SetChannelBindingStatusEffect:
    """Post-commit effect updating a cached rotation's running or stopped status."""

    server_id: int
    rotation_id: UUID
    status: RotationStatus


@dataclass(frozen=True, slots=True)
class DeleteChannelBindingEffect:
    """Post-commit effect removing cached channel bindings matching `rotation_id` or `channel_id`."""

    server_id: int
    rotation_id: UUID | None = None
    channel_id: int | None = None

    def __post_init__(self) -> None:
        """Requires at least one target selector so post-commit cache eviction always has a key."""
        if self.rotation_id is None and self.channel_id is None:
            raise ValueError("DeleteChannelBindingEffect requires rotation_id or channel_id")


@dataclass(frozen=True, slots=True)
class InvalidateServerChannelBindingsEffect:
    """Post-commit effect dropping all cached channel bindings for one server."""

    server_id: int


type ChannelBindingEffect = (
    PutChannelBindingEffect
    | SetChannelBindingStatusEffect
    | DeleteChannelBindingEffect
    | InvalidateServerChannelBindingsEffect
)


@dataclass(frozen=True, slots=True)
class StickyBoardEffect:
    """Post-commit signal to refresh or remove a rotation channel's sticky claim board."""

    server_id: int
    channel_id: int
    rotation_id: UUID
    remove: bool = False


@dataclass(frozen=True, slots=True)
class SchedulerWakeEffect:
    """Post-commit nudge advising the background scheduler of an earlier wake timestamp."""

    wake_kind: RotationWakeKind
    wake_at_utc: datetime
    rotation_id: UUID | None = None

    def __post_init__(self) -> None:
        """Normalizes `wake_at_utc` to timezone-aware UTC."""
        object.__setattr__(self, "wake_at_utc", ensure_utc_datetime(self.wake_at_utc))


type RotationPostCommitEffect = ChannelBindingEffect | StickyBoardEffect | SchedulerWakeEffect
