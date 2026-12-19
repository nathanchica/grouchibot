"""Post-commit side-effect descriptors emitted by rotation v2 service operations."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Self, assert_never
from uuid import UUID

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.constants import RotationStatus, RotationWakeKind
from data.rotation_v2.types import CachedRotationChannelBinding


class ChannelBindingEffectKind(StrEnum):
    """Cache operations applied to the in-memory rotation channel-binding cache after commit."""

    PUT = "put"
    SET_STATUS = "set_status"
    DELETE = "delete"
    INVALIDATE_SERVER = "invalidate_server"


@dataclass(frozen=True, slots=True)
class ChannelBindingEffect:
    """Post-commit update to the DB-backed rotation channel-binding cache."""

    kind: ChannelBindingEffectKind
    server_id: int
    binding: CachedRotationChannelBinding | None = None
    rotation_id: UUID | None = None
    channel_id: int | None = None
    status: RotationStatus | None = None

    def __post_init__(self) -> None:
        """Validates that `kind` and variant fields form a coherent post-commit cache effect."""
        if not isinstance(self.kind, ChannelBindingEffectKind):
            raise ValueError("kind must be a ChannelBindingEffectKind value")
        match self.kind:
            case ChannelBindingEffectKind.PUT:
                # PUT replaces a server binding using `binding` only, with matching server IDs.
                if self.binding is None:
                    raise ValueError("PUT effect requires binding")
                if self.server_id != self.binding.server_id:
                    raise ValueError("PUT effect server_id must match binding.server_id")
                if self.rotation_id is not None or self.channel_id is not None or self.status is not None:
                    raise ValueError("PUT effect cannot set rotation_id, channel_id, or status")
            case ChannelBindingEffectKind.SET_STATUS:
                # SET_STATUS updates a single rotation's running/stopped status without carrying a full binding.
                if self.rotation_id is None:
                    raise ValueError("SET_STATUS effect requires rotation_id")
                if not isinstance(self.status, RotationStatus):
                    raise ValueError("SET_STATUS effect requires a RotationStatus value")
                if self.binding is not None or self.channel_id is not None:
                    raise ValueError("SET_STATUS effect cannot set binding or channel_id")
            case ChannelBindingEffectKind.DELETE:
                # DELETE must specify at least one target selector so cache dispatch never fails after commit.
                if self.rotation_id is None and self.channel_id is None:
                    raise ValueError("DELETE effect requires rotation_id or channel_id")
                if self.binding is not None or self.status is not None:
                    raise ValueError("DELETE effect cannot set binding or status")
            case ChannelBindingEffectKind.INVALIDATE_SERVER:
                # INVALIDATE_SERVER drops the entire server entry and accepts no narrower target fields.
                if (
                    self.binding is not None
                    or self.rotation_id is not None
                    or self.channel_id is not None
                    or self.status is not None
                ):
                    raise ValueError("INVALIDATE_SERVER effect cannot set binding, rotation_id, channel_id, or status")
            case _ as unreachable:
                assert_never(unreachable)

    @classmethod
    def put(cls, *, binding: CachedRotationChannelBinding) -> Self:
        return cls(
            kind=ChannelBindingEffectKind.PUT,
            server_id=binding.server_id,
            binding=binding,
        )

    @classmethod
    def set_status(cls, *, server_id: int, rotation_id: UUID, status: RotationStatus) -> Self:
        return cls(
            kind=ChannelBindingEffectKind.SET_STATUS,
            server_id=server_id,
            rotation_id=rotation_id,
            status=status,
        )

    @classmethod
    def delete(
        cls,
        *,
        server_id: int,
        rotation_id: UUID | None = None,
        channel_id: int | None = None,
    ) -> Self:
        return cls(
            kind=ChannelBindingEffectKind.DELETE,
            server_id=server_id,
            rotation_id=rotation_id,
            channel_id=channel_id,
        )

    @classmethod
    def invalidate_server(cls, *, server_id: int) -> Self:
        return cls(
            kind=ChannelBindingEffectKind.INVALIDATE_SERVER,
            server_id=server_id,
        )


@dataclass(frozen=True, slots=True)
class StickyBoardEffect:
    """Post-commit signal to refresh or remove a rotation channel's sticky claim board."""

    server_id: int
    channel_id: int
    rotation_id: UUID
    remove: bool = False

    def __post_init__(self) -> None:
        """Validates that `remove` is strictly a boolean flag."""
        if not isinstance(self.remove, bool):
            raise ValueError("remove must be a boolean")


@dataclass(frozen=True, slots=True)
class SchedulerWakeEffect:
    """Post-commit nudge advising the background scheduler of an earlier wake timestamp."""

    wake_kind: RotationWakeKind
    wake_at_utc: datetime
    rotation_id: UUID | None = None

    def __post_init__(self) -> None:
        """Validates `wake_kind` and normalizes `wake_at_utc` to timezone-aware UTC."""
        if not isinstance(self.wake_kind, RotationWakeKind):
            raise ValueError("wake_kind must be a RotationWakeKind value")
        object.__setattr__(self, "wake_at_utc", ensure_utc_datetime(self.wake_at_utc))


type RotationPostCommitEffect = ChannelBindingEffect | StickyBoardEffect | SchedulerWakeEffect
