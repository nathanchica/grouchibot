"""Shared helpers for rotation v2 hook reconciler unit tests."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    RotationMemberRecord,
    UserRotationMembershipRef,
)
from tests.services.rotation_v2.shift_fakes import utc_at


def make_member(rotation_id: UUID, user_id: int) -> RotationMemberRecord:
    """Builds a `RotationMemberRecord` joined at the fixed test start."""
    return RotationMemberRecord(
        rotation_id=rotation_id,
        user_id=user_id,
        joined_at=utc_at(0, 0),
        sort_order=user_id,
    )


def make_binding(
    *,
    server_id: int = 100,
    channel_id: int = 200,
    rotation_id: UUID,
    alias: str = "rot",
    status: RotationStatus = RotationStatus.RUNNING,
) -> CachedRotationChannelBinding:
    """Builds a `CachedRotationChannelBinding` for channel-cache tests."""
    return CachedRotationChannelBinding(
        server_id=server_id,
        channel_id=channel_id,
        rotation_id=rotation_id,
        alias=alias,
        status=status,
    )


def make_empty_channel_cache(*, server_id: int = 100) -> RotationChannelCache:
    """Returns a warm `RotationChannelCache` with zero bindings for `server_id`."""
    cache = RotationChannelCache()
    cache.put_server_bindings(server_id=server_id, bindings=())
    return cache


def make_multi_server_uow_factory(
    *,
    memberships: tuple[UserRotationMembershipRef, ...],
) -> Any:
    """Returns a minimal UoW factory yielding fixed `list_user_memberships` results."""

    def _factory() -> Any:
        roster = SimpleNamespace(
            list_user_memberships=AsyncMock(return_value=memberships),
        )
        uow = SimpleNamespace(
            roster=roster,
            is_committed=False,
            commit=AsyncMock(),
            rollback=AsyncMock(),
        )

        class _Ctx:
            async def __aenter__(self) -> Any:
                return uow

            async def __aexit__(self, *_args: object) -> None:
                return None

        return _Ctx()

    return _factory
