from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, NoResultFound

from data import client
from data.classicrank import executors as classicrank_executors
from data.classicrank.models import ClassicRankGuildRosterSnapshotRecord
from data.common.errors import DuplicateRecordError, GuildRosterWatchCapacityError
from data.guild_roster_watch import executors
from data.guild_roster_watch.models import (
    GuildRosterWatchPostRecord,
    ServerGuildRosterWatchConfig,
    ServerGuildRosterWatchGuild,
)
from data.guild_roster_watch.mutations import (
    create_guild_roster_watch_post,
    delete_guild_roster_watch_config,
    register_watched_guild,
    remove_watched_guild,
    update_guild_roster_watch_config,
)
from data.guild_roster_watch.queries import (
    get_active_guild_roster_watch_configs,
    get_guild_roster_watch_config,
    get_guild_roster_watch_post_server_ids,
)
from domain.classicrank.constants import ClassicRankGuildSnapshotKind
from domain.classicrank.models import ClassicRankGuild, ClassicRankGuildRosterMember
from domain.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from tests.data.helpers import FakePGError, await_kwargs
from utils.types import UNSET


@pytest.fixture(autouse=True)
def _fake_db_sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield fake_session


def _sample_guild(*, name: str = "ChaneI", world: str = "windia") -> ClassicRankGuild:
    return ClassicRankGuild(
        world=world,
        name=name,
        members=1,
        roster=(ClassicRankGuildRosterMember(name="Lumi", world=world, level=54, probably_left=True),),
    )


async def test_guild_roster_watch_queries_and_config_mutations(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    cfg = ServerGuildRosterWatchConfig(server_id=111, channel_id=555, guilds=[])

    monkeypatch.setattr(executors, "select_guild_roster_watch_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr(executors, "select_active_guild_roster_watch_configs", AsyncMock(return_value=[cfg]))
    monkeypatch.setattr(executors, "select_guild_roster_watch_post_server_ids", AsyncMock(return_value={111}))
    lock_mock = AsyncMock()
    upsert_mock = AsyncMock(return_value=cfg)
    delete_mock = AsyncMock(return_value=cfg)
    monkeypatch.setattr(executors, "lock_guild_roster_watch_for_update", lock_mock)
    monkeypatch.setattr(executors, "upsert_guild_roster_watch_config_row", upsert_mock)
    monkeypatch.setattr(executors, "delete_guild_roster_watch_config_row", delete_mock)

    assert await get_guild_roster_watch_config(server_id=111) is cfg
    assert await get_active_guild_roster_watch_configs() == [cfg]
    assert await get_guild_roster_watch_post_server_ids(utc_day=date(2026, 12, 22)) == {111}
    assert await update_guild_roster_watch_config(server_id=111, curr_time=t0, channel_id=555) is cfg
    assert await_kwargs(upsert_mock)["channel_id"] == 555
    assert await delete_guild_roster_watch_config(server_id=111) is cfg
    assert lock_mock.await_count == 2

    with pytest.raises(ValidationError):
        await get_guild_roster_watch_config(server_id=0)
    with pytest.raises(ValidationError):
        await update_guild_roster_watch_config(server_id=111, curr_time=t0, channel_id=-1)


async def test_register_watched_guild_persists_baseline_and_enforces_limits(
    monkeypatch: pytest.MonkeyPatch,
    _fake_db_sessions: MagicMock,
):
    t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    guild = _sample_guild()
    reloaded = ServerGuildRosterWatchConfig(
        server_id=111,
        channel_id=555,
        guilds=[
            ServerGuildRosterWatchGuild(
                server_id=111,
                world="windia",
                normalized_guild_name="chanei",
                guild_name="ChaneI",
                baseline_snapshot_id=42,
            )
        ],
    )
    lock_mock = AsyncMock()
    select_mock = AsyncMock(side_effect=[None, reloaded])
    upsert_cfg_mock = AsyncMock(return_value=ServerGuildRosterWatchConfig(server_id=111, guilds=[]))
    upsert_guild_mock = AsyncMock()
    replace_roster_mock = AsyncMock()
    insert_snap_mock = AsyncMock(return_value=ClassicRankGuildRosterSnapshotRecord(id=42))
    insert_watch_mock = AsyncMock()

    monkeypatch.setattr(executors, "lock_guild_roster_watch_for_update", lock_mock)
    monkeypatch.setattr(executors, "select_guild_roster_watch_config", select_mock)
    monkeypatch.setattr(executors, "upsert_guild_roster_watch_config_row", upsert_cfg_mock)
    monkeypatch.setattr(classicrank_executors, "upsert_classicrank_guild_row", upsert_guild_mock)
    monkeypatch.setattr(classicrank_executors, "replace_classicrank_guild_roster_members", replace_roster_mock)
    monkeypatch.setattr(classicrank_executors, "insert_classicrank_guild_roster_snapshot_row", insert_snap_mock)
    monkeypatch.setattr(executors, "insert_watched_guild_row", insert_watch_mock)

    # Non-UTC curr_time is normalized to UTC before deriving the baseline snapshot utc_day.
    non_utc_time = datetime(2026, 12, 21, 20, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
    saved = await register_watched_guild(server_id=111, guild=guild, curr_time=non_utc_time)
    assert saved is reloaded
    lock_mock.assert_awaited_once()
    assert await_kwargs(upsert_cfg_mock)["channel_id"] is UNSET
    assert await_kwargs(upsert_cfg_mock)["load_guilds"] is False
    assert await_kwargs(insert_snap_mock)["snapshot_kind"] is ClassicRankGuildSnapshotKind.REGISTRATION
    assert await_kwargs(insert_snap_mock)["utc_day"] == date(2026, 12, 22)
    assert await_kwargs(insert_snap_mock)["member_names"] == ["Lumi"]
    assert await_kwargs(insert_watch_mock)["baseline_snapshot_id"] == 42
    _fake_db_sessions.expire_all.assert_called_once_with()

    # Duplicate guild on same server raises DuplicateRecordError.
    monkeypatch.setattr(executors, "select_guild_roster_watch_config", AsyncMock(return_value=reloaded))
    with pytest.raises(DuplicateRecordError):
        await register_watched_guild(server_id=111, guild=_sample_guild(name="chanei"), curr_time=t0)

    # Reaching 10 guilds raises GuildRosterWatchCapacityError.
    full_cfg = ServerGuildRosterWatchConfig(
        server_id=111,
        guilds=[
            ServerGuildRosterWatchGuild(
                server_id=111,
                world="windia",
                normalized_guild_name=f"guild{i}",
                guild_name=f"Guild{i}",
                baseline_snapshot_id=i,
            )
            for i in range(1, GUILD_ROSTER_WATCH_MAX_GUILDS + 1)
        ],
    )
    monkeypatch.setattr(executors, "select_guild_roster_watch_config", AsyncMock(return_value=full_cfg))
    with pytest.raises(GuildRosterWatchCapacityError) as cap_exc:
        await register_watched_guild(server_id=111, guild=_sample_guild(name="Eleventh"), curr_time=t0)
    assert cap_exc.value.max_guilds == GUILD_ROSTER_WATCH_MAX_GUILDS

    # Unique violation IntegrityError maps to DuplicateRecordError.
    monkeypatch.setattr(executors, "select_guild_roster_watch_config", AsyncMock(side_effect=[None, reloaded]))
    monkeypatch.setattr(
        executors,
        "insert_watched_guild_row",
        AsyncMock(side_effect=IntegrityError("stmt", {}, FakePGError(sqlstate="23505"))),
    )
    with pytest.raises(DuplicateRecordError):
        await register_watched_guild(server_id=111, guild=guild, curr_time=t0)

    with pytest.raises(ValidationError):
        await register_watched_guild(server_id=111, guild=_sample_guild(name="Bad/Guild"), curr_time=t0)

    # Non-unique IntegrityError (e.g. FK violation 23503) is re-raised untouched.
    monkeypatch.setattr(executors, "select_guild_roster_watch_config", AsyncMock(return_value=None))
    monkeypatch.setattr(
        executors,
        "insert_watched_guild_row",
        AsyncMock(side_effect=IntegrityError("stmt", {}, FakePGError(sqlstate="23503"))),
    )
    with pytest.raises(IntegrityError):
        await register_watched_guild(server_id=111, guild=guild, curr_time=t0)

    # Missing registration snapshot or missing reloaded config raises NoResultFound.
    monkeypatch.setattr(executors, "select_guild_roster_watch_config", AsyncMock(return_value=None))
    monkeypatch.setattr(
        classicrank_executors,
        "insert_classicrank_guild_roster_snapshot_row",
        AsyncMock(return_value=None),
    )
    with pytest.raises(NoResultFound, match="Registration snapshot missing"):
        await register_watched_guild(server_id=111, guild=guild, curr_time=t0)

    monkeypatch.setattr(
        classicrank_executors,
        "insert_classicrank_guild_roster_snapshot_row",
        AsyncMock(return_value=ClassicRankGuildRosterSnapshotRecord(id=42)),
    )
    monkeypatch.setattr(executors, "insert_watched_guild_row", AsyncMock())
    monkeypatch.setattr(executors, "select_guild_roster_watch_config", AsyncMock(side_effect=[None, None]))
    with pytest.raises(NoResultFound, match="ServerGuildRosterWatchConfig missing"):
        await register_watched_guild(server_id=111, guild=guild, curr_time=t0)


async def test_remove_watched_guild_and_create_post(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    removed_row = ServerGuildRosterWatchGuild(
        server_id=111,
        world="windia",
        normalized_guild_name="chanei",
        guild_name="ChaneI",
        baseline_snapshot_id=42,
    )
    monkeypatch.setattr(executors, "lock_guild_roster_watch_for_update", AsyncMock())
    monkeypatch.setattr(executors, "delete_watched_guild_row", AsyncMock(side_effect=[removed_row, None]))
    touch_mock = AsyncMock()
    monkeypatch.setattr(executors, "upsert_guild_roster_watch_config_row", touch_mock)

    assert await remove_watched_guild(server_id=111, guild_name="  CHANEI  ", curr_time=t0) is removed_row
    touch_mock.assert_awaited_once()
    assert await_kwargs(touch_mock)["channel_id"] is UNSET
    assert await_kwargs(touch_mock)["load_guilds"] is False

    # Removal remains permissive so any legacy non-path-safe guild name can still be cleaned up.
    touch_mock.reset_mock()
    monkeypatch.setattr(executors, "delete_watched_guild_row", AsyncMock(return_value=None))
    assert await remove_watched_guild(server_id=111, guild_name="Legacy/Name", curr_time=t0) is None
    touch_mock.assert_not_awaited()

    touch_mock.reset_mock()
    assert await remove_watched_guild(server_id=111, guild_name="Missing", curr_time=t0) is None
    touch_mock.assert_not_awaited()

    post = GuildRosterWatchPostRecord(
        server_id=111,
        utc_day=date(2026, 12, 22),
        departed_count=0,
        missing_guild_count=0,
        posted_at=t0,
    )
    monkeypatch.setattr(executors, "insert_guild_roster_watch_post_row", AsyncMock(side_effect=[post, None]))
    assert (
        await create_guild_roster_watch_post(
            server_id=111,
            utc_day=date(2026, 12, 22),
            departed_count=0,
            missing_guild_count=0,
            posted_at=t0,
        )
        is post
    )
    assert (
        await create_guild_roster_watch_post(
            server_id=111,
            utc_day=date(2026, 12, 22),
            departed_count=0,
            missing_guild_count=0,
            posted_at=t0,
        )
        is None
    )
    with pytest.raises(ValidationError):
        await create_guild_roster_watch_post(
            server_id=0,
            utc_day=date(2026, 12, 22),
            departed_count=0,
            missing_guild_count=0,
            posted_at=t0,
        )
    with pytest.raises(ValidationError):
        await create_guild_roster_watch_post(
            server_id=111,
            utc_day=date(2026, 12, 22),
            departed_count=-1,
            missing_guild_count=0,
            posted_at=t0,
        )
    with pytest.raises(ValidationError):
        await create_guild_roster_watch_post(
            server_id=111,
            utc_day=date(2026, 12, 22),
            departed_count=0,
            missing_guild_count=-1,
            posted_at=t0,
        )

    invalid_day: Any = t0
    with pytest.raises(ValidationError):
        await get_guild_roster_watch_post_server_ids(utc_day=invalid_day)
    with pytest.raises(ValidationError):
        await create_guild_roster_watch_post(
            server_id=111,
            utc_day=invalid_day,
            departed_count=0,
            missing_guild_count=0,
            posted_at=t0,
        )
