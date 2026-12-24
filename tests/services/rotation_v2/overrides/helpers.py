"""Shared test helpers for `tests.services.rotation_v2.overrides`."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from data.rotation_v2.types import RotationLeaderRecord, RotationMemberRecord
from tests.services.rotation_v2.shift_fakes import utc_at


def make_member(rotation_id, user_id: int) -> RotationMemberRecord:
    """Builds a roster member record for override unit tests."""
    return RotationMemberRecord(
        rotation_id=rotation_id,
        user_id=user_id,
        joined_at=utc_at(0, 0),
        sort_order=user_id,
    )


def make_leader(rotation_id, user_id: int = 1) -> RotationLeaderRecord:
    """Builds a rotation leader record for override unit tests."""
    return RotationLeaderRecord(
        rotation_id=rotation_id,
        user_id=user_id,
        promoted_at=utc_at(0, 0),
        sort_order=user_id,
    )


def make_dispatcher() -> tuple[SimpleNamespace, list[tuple[object, ...]]]:
    """Builds a fake effect dispatcher that records each dispatched effect batch."""
    dispatched: list[tuple[object, ...]] = []

    async def _dispatch(effects, **_kwargs):
        dispatched.append(tuple(effects))
        return SimpleNamespace(dispatched_count=len(effects), failed_count=0, skipped_effects=0)

    return SimpleNamespace(dispatch=AsyncMock(side_effect=_dispatch)), dispatched
