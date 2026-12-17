import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data import client
from data.party.constants import PartyAccess, PartyCategory, PartyKind, PartyMembershipType
from data.party.models import Party
from data.rotation.constants import RotationCheckinStatus, RotationStatus
from data.rotation.executors import common as common_executors
from data.rotation.executors import hooks as hook_executors
from data.rotation.executors import roster as roster_executors
from data.rotation.executors import rotations as rotation_executors
from data.rotation.models import Rotation
from data.rotation.mutations.hooks import vacate_rotation_shifts_for_users
from data.rotation.queries import (
    get_guild_rotation_roster_members,
    get_rotation_scheduled_holder_ids,
    get_user_rotations,
)
from data.rotation.types import (
    GuildRotationMemberEntry,
    UserRotationRef,
    VacatedRotationShift,
    VacateRotationShiftsForUsersResult,
)
from data.rotation.validators import (
    GetGuildRotationRosterMembersInput,
    GetRotationScheduledHolderIdsInput,
    GetUserRotationsInput,
    VacateRotationShiftsForUsersInput,
)


class _StatefulFakeSession:
    def __init__(self) -> None:
        self.expired_all_calls: int = 0
        self.expire_all = MagicMock(side_effect=self._on_expire_all)
        self.expunge = MagicMock()
        self.flush = AsyncMock()

    def _on_expire_all(self) -> None:
        self.expired_all_calls += 1


def _compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    session.expunge = MagicMock()
    return session


def _make_rotation(*, curr_time: datetime, status: RotationStatus = RotationStatus.RUNNING) -> Rotation:
    rid = uuid4()
    party = Party(
        id=rid,
        server_id=111,
        name="Henesys",
        alias="hene",
        category=PartyCategory.TRAINING,
        access=PartyAccess.PUBLIC,
        party_kind=PartyKind.ROTATION,
        channel_id=555,
        created_by=222,
        created_at=curr_time,
        updated_at=curr_time,
        leaders=[],
        members=[],
    )
    return Rotation(
        id=rid,
        server_id=111,
        party_kind=PartyKind.ROTATION,
        status=status,
        horizon_end_utc=curr_time + timedelta(hours=24) if status is RotationStatus.RUNNING else None,
        sticky_message_id=None,
        started_at=curr_time if status is RotationStatus.RUNNING else None,
        created_at=curr_time,
        updated_at=curr_time,
        party=party,
        teams=[],
    )


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> _StatefulFakeSession:
    fake_session = _StatefulFakeSession()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[_StatefulFakeSession]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    return fake_session


def test_hook_dtos_normalize_utc_validate_fields_and_are_frozen() -> None:
    est = timezone(timedelta(hours=-5))
    started_est = datetime(2026, 12, 16, 10, 0, tzinfo=est)
    rid = uuid4()

    user_ref = UserRotationRef(
        server_id=111,
        rotation_id=rid,
        status=RotationStatus.RUNNING,
        started_at=started_est,
        is_roster_member=True,
        has_active_or_future_shift=False,
    )
    assert user_ref.started_at == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)

    guild_entry = GuildRotationMemberEntry(
        rotation_id=rid,
        status=RotationStatus.STOPPED,
        started_at=started_est,
        user_id=222,
    )
    assert guild_entry.started_at == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)

    guild_entry_none = GuildRotationMemberEntry(
        rotation_id=rid,
        status=RotationStatus.STOPPED,
        started_at=None,
        user_id=222,
    )
    assert guild_entry_none.started_at is None

    rot = _make_rotation(curr_time=datetime(2026, 12, 16, 15, 0, tzinfo=UTC))
    vacate_res = VacateRotationShiftsForUsersResult(rotation=rot)
    assert vacate_res.vacated_shifts == ()

    for obj, field_name, new_value in (
        (user_ref, "is_roster_member", False),
        (guild_entry, "user_id", 333),
        (vacate_res, "vacated_shifts", ()),
    ):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)

    with pytest.raises(ValueError, match="server_id must be a positive integer"):
        UserRotationRef(
            server_id=0,
            rotation_id=rid,
            status=RotationStatus.RUNNING,
            started_at=None,
            is_roster_member=True,
            has_active_or_future_shift=False,
        )

    with pytest.raises(ValueError, match="rotation_id must be a UUID"):
        UserRotationRef(
            server_id=111,
            rotation_id="bad-uuid",  # type: ignore[arg-type]
            status=RotationStatus.RUNNING,
            started_at=None,
            is_roster_member=True,
            has_active_or_future_shift=False,
        )

    with pytest.raises(ValueError, match="status must be a RotationStatus value"):
        UserRotationRef(
            server_id=111,
            rotation_id=rid,
            status="running",  # type: ignore[arg-type]
            started_at=None,
            is_roster_member=True,
            has_active_or_future_shift=False,
        )

    with pytest.raises(ValueError, match="rotation_id must be a UUID"):
        GuildRotationMemberEntry(
            rotation_id="bad-uuid",  # type: ignore[arg-type]
            status=RotationStatus.STOPPED,
            started_at=None,
            user_id=222,
        )

    with pytest.raises(ValueError, match="status must be a RotationStatus value"):
        GuildRotationMemberEntry(
            rotation_id=rid,
            status="stopped",  # type: ignore[arg-type]
            started_at=None,
            user_id=222,
        )

    with pytest.raises(ValueError, match="user_id must be a positive integer"):
        GuildRotationMemberEntry(
            rotation_id=rid,
            status=RotationStatus.STOPPED,
            started_at=None,
            user_id=0,
        )


def test_hook_input_validators_coerce_dedupe_and_reject_invalid() -> None:
    est = timezone(timedelta(hours=-5))
    ts_est = datetime(2026, 12, 16, 10, 0, tzinfo=est)
    rid = uuid4()

    user_rot_default = GetUserRotationsInput(user_id=222, curr_time=ts_est)
    assert user_rot_default.server_id is None

    user_rot_in = GetUserRotationsInput(user_id="222", curr_time=ts_est, server_id="111")
    assert user_rot_in.user_id == 222
    assert user_rot_in.server_id == 111
    assert user_rot_in.curr_time == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)

    guild_in = GetGuildRotationRosterMembersInput(server_id="111")
    assert guild_in.server_id == 111

    holders_in = GetRotationScheduledHolderIdsInput(rotation_id=str(rid), server_id="111", curr_time=ts_est)
    assert holders_in.rotation_id == rid
    assert holders_in.server_id == 111

    vacate_in = VacateRotationShiftsForUsersInput(
        rotation_id=str(rid),
        server_id="111",
        user_ids=["222", 333, 222],
        curr_time=ts_est,
    )
    assert vacate_in.user_ids == [222, 333]

    with pytest.raises(ValidationError):
        VacateRotationShiftsForUsersInput(
            rotation_id=rid,
            server_id=111,
            user_ids=[],
            curr_time=ts_est,
        )

    with pytest.raises(ValidationError):
        GetUserRotationsInput(user_id=0, curr_time=ts_est)

    with pytest.raises(ValidationError):
        GetGuildRotationRosterMembersInput(server_id=0)

    with pytest.raises(ValidationError):
        GetRotationScheduledHolderIdsInput(rotation_id="not-a-uuid", server_id=111, curr_time=ts_est)


async def test_select_user_rotations_sql_and_row_mapping() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    rid_both = uuid4()
    rid_roster_only = uuid4()
    rid_shift_only = uuid4()
    session = _mock_session()

    exec_res = MagicMock()
    exec_res.all.return_value = [
        SimpleNamespace(
            server_id=111,
            rotation_id=rid_both,
            status=RotationStatus.RUNNING,
            started_at=now,
            is_roster_member=True,
            has_active_or_future_shift=True,
        ),
        SimpleNamespace(
            server_id=111,
            rotation_id=rid_roster_only,
            status=RotationStatus.STOPPED,
            started_at=None,
            is_roster_member=True,
            has_active_or_future_shift=False,
        ),
        SimpleNamespace(
            server_id=222,
            rotation_id=rid_shift_only,
            status=RotationStatus.RUNNING,
            started_at=now + timedelta(hours=1),
            is_roster_member=False,
            has_active_or_future_shift=True,
        ),
    ]
    session.execute.return_value = exec_res

    refs = await hook_executors.select_user_rotations(session=session, user_id=999, curr_time=now)
    assert refs == [
        UserRotationRef(
            server_id=111,
            rotation_id=rid_both,
            status=RotationStatus.RUNNING,
            started_at=now,
            is_roster_member=True,
            has_active_or_future_shift=True,
        ),
        UserRotationRef(
            server_id=111,
            rotation_id=rid_roster_only,
            status=RotationStatus.STOPPED,
            started_at=None,
            is_roster_member=True,
            has_active_or_future_shift=False,
        ),
        UserRotationRef(
            server_id=222,
            rotation_id=rid_shift_only,
            status=RotationStatus.RUNNING,
            started_at=now + timedelta(hours=1),
            is_roster_member=False,
            has_active_or_future_shift=True,
        ),
    ]

    sql, params = _compile_pg(session.execute.await_args.args[0])
    assert "UNION ALL" in sql
    assert "JOIN parties" not in sql
    assert "bool_or(matched_user_rotations.is_roster_member)" in sql
    assert "bool_or(matched_user_rotations.has_active_or_future_shift)" in sql
    assert "party_members.membership_type =" in sql
    assert "rotation_shifts.end_utc >" in sql
    assert "ORDER BY rotations.server_id ASC, rotations.started_at ASC NULLS LAST, rotations.id ASC" in sql
    assert "rotations.server_id =" not in sql
    assert "rotation_shifts.server_id =" not in sql
    assert PartyMembershipType.PERMANENT in params.values()
    assert now in params.values()

    # Verify optional server_id filter scopes the outer rotation query and shift branch.
    exec_res.all.return_value = []
    await hook_executors.select_user_rotations(session=session, user_id=999, curr_time=now, server_id=111)
    scoped_sql, scoped_params = _compile_pg(session.execute.await_args.args[0])
    assert "rotations.server_id =" in scoped_sql
    assert "rotation_shifts.server_id =" in scoped_sql
    assert 111 in scoped_params.values()


async def test_select_guild_rotation_roster_members_and_scheduled_holders_sql() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    rid = uuid4()
    session = _mock_session()

    exec_res = MagicMock()
    exec_res.all.return_value = [
        SimpleNamespace(rotation_id=rid, status=RotationStatus.RUNNING, started_at=now, user_id=222),
        SimpleNamespace(rotation_id=rid, status=RotationStatus.RUNNING, started_at=now, user_id=333),
    ]
    session.execute.return_value = exec_res

    members = await hook_executors.select_guild_rotation_roster_members(session=session, server_id=111)
    assert members == [
        GuildRotationMemberEntry(rotation_id=rid, status=RotationStatus.RUNNING, started_at=now, user_id=222),
        GuildRotationMemberEntry(rotation_id=rid, status=RotationStatus.RUNNING, started_at=now, user_id=333),
    ]
    members_sql, members_params = _compile_pg(session.execute.await_args.args[0])
    assert "JOIN parties" not in members_sql
    assert "JOIN party_members ON party_members.party_id = rotations.id" in members_sql
    assert "rotations.server_id =" in members_sql
    assert "party_members.membership_type =" in members_sql
    assert "ORDER BY rotations.started_at ASC NULLS LAST, rotations.id ASC, party_members.user_id ASC" in members_sql
    assert list(members_params.values()) == [111, PartyMembershipType.PERMANENT]

    scalars_res = MagicMock()
    scalars_res.all.return_value = [222, 333]
    session.scalars.return_value = scalars_res
    holders = await hook_executors.select_rotation_scheduled_holder_ids(
        session=session,
        rotation_id=rid,
        curr_time=now,
    )
    assert holders == [222, 333]
    holders_sql, holders_params = _compile_pg(session.scalars.await_args.args[0])
    assert "SELECT DISTINCT rotation_shifts.user_id" in holders_sql
    assert "rotation_shifts.rotation_id =" in holders_sql
    assert "rotation_shifts.end_utc >" in holders_sql
    assert "ORDER BY rotation_shifts.user_id ASC" in holders_sql
    assert list(holders_params.values()) == [rid, now]


async def test_hook_query_handlers_delegate_and_check_rotation_existence(
    fake_client: _StatefulFakeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del fake_client
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    rid = uuid4()

    expected_refs = [
        UserRotationRef(
            server_id=111,
            rotation_id=rid,
            status=RotationStatus.RUNNING,
            started_at=now,
            is_roster_member=True,
            has_active_or_future_shift=False,
        )
    ]
    select_user_rots = AsyncMock(return_value=expected_refs)
    monkeypatch.setattr(hook_executors, "select_user_rotations", select_user_rots)
    assert await get_user_rotations(user_id="222", curr_time=now, server_id="111") == expected_refs
    assert select_user_rots.await_args.kwargs["user_id"] == 222
    assert select_user_rots.await_args.kwargs["server_id"] == 111

    expected_members = [
        GuildRotationMemberEntry(
            rotation_id=rid,
            status=RotationStatus.RUNNING,
            started_at=now,
            user_id=222,
        )
    ]
    select_guild_members = AsyncMock(return_value=expected_members)
    monkeypatch.setattr(hook_executors, "select_guild_rotation_roster_members", select_guild_members)
    assert await get_guild_rotation_roster_members(server_id="111") == expected_members
    assert select_guild_members.await_args.kwargs["server_id"] == 111

    resolve_id = AsyncMock(side_effect=[None, rid])
    select_holders = AsyncMock(return_value=[222, 333])
    monkeypatch.setattr(common_executors, "resolve_rotation_id", resolve_id)
    monkeypatch.setattr(hook_executors, "select_rotation_scheduled_holder_ids", select_holders)

    assert await get_rotation_scheduled_holder_ids(rotation_id=rid, server_id=111, curr_time=now) is None
    assert select_holders.await_count == 0

    assert await get_rotation_scheduled_holder_ids(rotation_id=rid, server_id=111, curr_time=now) == [222, 333]
    assert select_holders.await_args.kwargs["rotation_id"] == rid
    assert select_holders.await_args.kwargs["curr_time"] == now


async def test_vacate_rotation_shifts_for_users_missing_noop_and_batch(
    fake_client: _StatefulFakeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    rot_before = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)
    rot_after = _make_rotation(curr_time=now, status=RotationStatus.RUNNING)
    slot_a = uuid4()
    slot_b = uuid4()

    shift_later = VacatedRotationShift(
        shift_id=uuid4(),
        slot_id=slot_b,
        user_id=333,
        original_start_utc=now + timedelta(hours=2),
        original_end_utc=now + timedelta(hours=4),
        vacated_start_utc=now + timedelta(hours=2),
        vacated_end_utc=now + timedelta(hours=4),
        was_active=False,
        checkin_status=RotationCheckinStatus.PENDING,
    )
    shift_earlier = VacatedRotationShift(
        shift_id=uuid4(),
        slot_id=slot_a,
        user_id=222,
        original_start_utc=now - timedelta(hours=1),
        original_end_utc=now + timedelta(hours=1),
        vacated_start_utc=now,
        vacated_end_utc=now + timedelta(hours=1),
        was_active=True,
        checkin_status=RotationCheckinStatus.CONFIRMED,
        checkin_message_id=777,
    )

    lock_rot = AsyncMock(side_effect=[None, rot_before, rot_before])
    vacate_users = AsyncMock(side_effect=[[], [shift_earlier, shift_later]])
    touch_rot = AsyncMock()
    select_rot = AsyncMock(return_value=rot_after)

    monkeypatch.setattr(common_executors, "lock_rotation_for_update", lock_rot)
    monkeypatch.setattr(roster_executors, "vacate_rotation_shifts_for_users", vacate_users)
    monkeypatch.setattr(common_executors, "touch_rotation_updated_at", touch_rot)
    monkeypatch.setattr(rotation_executors, "select_rotation", select_rot)

    # Missing rotation returns None.
    assert (
        await vacate_rotation_shifts_for_users(
            rotation_id=rot_before.id,
            server_id=111,
            user_ids=(222,),
            curr_time=now,
        )
        is None
    )

    # No vacated shifts returns early without touching updated_at or reloading.
    noop_res = await vacate_rotation_shifts_for_users(
        rotation_id=rot_before.id,
        server_id=111,
        user_ids=(222,),
        curr_time=now,
    )
    assert noop_res == VacateRotationShiftsForUsersResult(rotation=rot_before, vacated_shifts=())
    assert touch_rot.await_count == 0
    assert fake_client.expired_all_calls == 0

    # Batch vacation deduplicates user_ids in one executor call, touches updated_at, and reloads.
    batch_res = await vacate_rotation_shifts_for_users(
        rotation_id=rot_before.id,
        server_id=111,
        user_ids=("333", 222, 333),
        curr_time=now,
    )
    assert batch_res is not None
    assert batch_res.rotation is rot_after
    assert batch_res.vacated_shifts == (shift_earlier, shift_later)
    assert vacate_users.await_args.kwargs["user_ids"] == [333, 222]
    assert touch_rot.await_args.kwargs["touch_party"] is True
    assert fake_client.expired_all_calls == 1

    with pytest.raises(ValidationError):
        await vacate_rotation_shifts_for_users(
            rotation_id=rot_before.id,
            server_id=111,
            user_ids=(),
            curr_time=now,
        )


async def test_peek_cached_expired_user_timeouts_authoritative_fallback_and_non_mutating(
    monkeypatch: pytest.MonkeyPatch,
    fake_client: _StatefulFakeSession,
) -> None:
    del fake_client
    from data.timeout import cache as timeout_cache
    from data.timeout import executors as timeout_executors
    from data.timeout.models import UserTimeout

    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    est = timezone(timedelta(hours=-5))
    now_est = now.astimezone(est)

    def _timeout(server_id: int, user_id: int, expires_at: datetime) -> UserTimeout:
        return UserTimeout(
            server_id=server_id,
            user_id=user_id,
            moderator_id=999,
            created_at=now - timedelta(hours=2),
            expires_at=expires_at,
        )

    # Fallback mode: populate via get_cached_user_timeout + put_cached_user_timeout.
    monkeypatch.setattr(
        timeout_executors,
        "select_server_timeouts",
        AsyncMock(return_value=[]),
    )
    await timeout_cache.get_cached_user_timeout(server_id=200, user_id=1, curr_time=now - timedelta(hours=1))
    await timeout_cache.get_cached_user_timeout(server_id=100, user_id=1, curr_time=now - timedelta(hours=1))
    assert timeout_cache.put_cached_user_timeout(timeout=_timeout(200, 30, now - timedelta(minutes=1))) is True
    assert timeout_cache.put_cached_user_timeout(timeout=_timeout(100, 20, now)) is True  # boundary == curr_time
    assert timeout_cache.put_cached_user_timeout(timeout=_timeout(100, 10, now - timedelta(seconds=1))) is True
    assert timeout_cache.put_cached_user_timeout(timeout=_timeout(100, 40, now + timedelta(seconds=1))) is True

    # Non-UTC curr_time normalizes to UTC and returns sorted (server_id, user_id) pairs.
    expected = [(100, 10), (100, 20), (200, 30)]
    assert timeout_cache.peek_cached_expired_user_timeouts(curr_time=now_est) == expected
    # Calling twice is non-mutating and subsequent prune still removes all 3.
    assert timeout_cache.peek_cached_expired_user_timeouts(curr_time=now) == expected
    assert timeout_cache.peek_cached_expired_user_timeouts(curr_time=now, scope=(True, 99999)) == []
    assert timeout_cache.prune_cached_expired_user_timeouts(curr_time=now) == 3
    assert timeout_cache.peek_cached_expired_user_timeouts(curr_time=now) == []

    # Authoritative mode: load_user_timeout_cache then advance curr_time past some expirations.
    t_load = now - timedelta(minutes=10)
    monkeypatch.setattr(
        timeout_executors,
        "select_all_active_user_timeouts",
        AsyncMock(
            return_value=[
                _timeout(300, 50, now),
                _timeout(150, 25, now - timedelta(minutes=1)),
                _timeout(150, 75, now + timedelta(minutes=5)),
            ]
        ),
    )
    assert await timeout_cache.load_user_timeout_cache(curr_time=t_load) == 3
    assert timeout_cache.peek_cached_expired_user_timeouts(curr_time=now) == [(150, 25), (300, 50)]
    assert timeout_cache.prune_cached_expired_user_timeouts(curr_time=now) == 2
    assert timeout_cache.peek_cached_expired_user_timeouts(curr_time=now) == []
