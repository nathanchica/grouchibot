from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import NoResultFound

from data import client
from data.daily_levelup import executors
from data.daily_levelup.constants import (
    DAILY_LEVELUP_MAX_ALLOWED_ROLES,
    DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
)
from data.daily_levelup.models import ServerDailyLevelupConfig, ServerDailyLevelupRole
from data.daily_levelup.mutations import delete_daily_levelup_config, update_daily_levelup_config
from data.daily_levelup.queries import get_active_daily_levelup_configs, get_daily_levelup_config
from tests.data.helpers import await_kwargs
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


async def test_get_daily_levelup_config_returns_row_or_none_and_validates_server_id(
    monkeypatch: pytest.MonkeyPatch,
):
    stored = ServerDailyLevelupConfig(
        server_id=111,
        channel_id=555,
        message="Gz!",
        roles=[ServerDailyLevelupRole(server_id=111, role_id=10)],
    )
    select_mock = AsyncMock(side_effect=[stored, None])
    monkeypatch.setattr(executors, "select_daily_levelup_config", select_mock)

    loaded = await get_daily_levelup_config(server_id=111)
    assert loaded is not None
    assert loaded is stored
    assert loaded.allowed_role_ids == [10]
    assert select_mock.await_args_list[0].kwargs["server_id"] == 111

    missing = await get_daily_levelup_config(server_id=999)
    assert missing is None

    with pytest.raises(ValidationError):
        await get_daily_levelup_config(server_id=0)


async def test_get_active_daily_levelup_configs_returns_executor_results(
    monkeypatch: pytest.MonkeyPatch,
):
    cfg = ServerDailyLevelupConfig(
        server_id=111,
        channel_id=555,
        message=None,
        roles=[ServerDailyLevelupRole(server_id=111, role_id=10)],
    )
    list_mock = AsyncMock(return_value=[cfg])
    monkeypatch.setattr(executors, "select_active_daily_levelup_configs", list_mock)

    result = await get_active_daily_levelup_configs()
    assert result == [cfg]
    list_mock.assert_awaited_once()


async def test_update_daily_levelup_config_validates_and_syncs_roles(
    monkeypatch: pytest.MonkeyPatch,
    _fake_db_sessions: MagicMock,
):
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    saved_without_roles = ServerDailyLevelupConfig(
        server_id=111,
        channel_id=555,
        message="Gz <:star:123>!\nKeep grinding",
        roles=[],
    )
    saved_with_roles = ServerDailyLevelupConfig(
        server_id=111,
        channel_id=555,
        message="Gz <:star:123>!\nKeep grinding",
        roles=[
            ServerDailyLevelupRole(server_id=111, role_id=10),
            ServerDailyLevelupRole(server_id=111, role_id=20),
        ],
    )
    upsert_mock = AsyncMock(return_value=saved_without_roles)
    sync_mock = AsyncMock(return_value=None)
    select_mock = AsyncMock(return_value=saved_with_roles)
    monkeypatch.setattr(executors, "upsert_daily_levelup_config_row", upsert_mock)
    monkeypatch.setattr(executors, "sync_daily_levelup_roles", sync_mock)
    monkeypatch.setattr(executors, "select_daily_levelup_config", select_mock)

    # Full update trims message, preserves internal newlines, and deduplicates roles in order
    saved = await update_daily_levelup_config(
        server_id=111,
        curr_time=t0,
        channel_id=555,
        message="  Gz <:star:123>!\r\nKeep grinding  ",
        allowed_role_ids=[10, 20, 10],
        show_streaks=False,
    )
    assert saved is saved_with_roles
    assert await_kwargs(upsert_mock) == {
        "session": _fake_db_sessions,
        "server_id": 111,
        "curr_time": t0,
        "channel_id": 555,
        "message": "Gz <:star:123>!\nKeep grinding",
        "show_streaks": False,
    }
    assert await_kwargs(sync_mock) == {
        "session": _fake_db_sessions,
        "server_id": 111,
        "curr_time": t0,
        "allowed_role_ids": [10, 20],
    }
    _fake_db_sessions.expire_all.assert_called_once_with()
    select_mock.assert_awaited_once_with(session=_fake_db_sessions, server_id=111)

    # Partial update with UNSET roles skips role sync and reload
    upsert_mock.reset_mock()
    sync_mock.reset_mock()
    select_mock.reset_mock()
    _fake_db_sessions.expire_all.reset_mock()

    partial_saved = ServerDailyLevelupConfig(server_id=111, channel_id=None, message=None, roles=[])
    upsert_mock.return_value = partial_saved

    res_partial = await update_daily_levelup_config(
        server_id=111,
        curr_time=t0,
        channel_id=None,
        message=None,
    )
    assert res_partial is partial_saved
    assert await_kwargs(upsert_mock)["channel_id"] is None
    assert await_kwargs(upsert_mock)["message"] is None
    sync_mock.assert_not_awaited()
    _fake_db_sessions.expire_all.assert_not_called()
    select_mock.assert_not_awaited()

    # Passing UNSET for optional fields forwards UNSET to executor
    upsert_mock.reset_mock()
    await update_daily_levelup_config(server_id=111, curr_time=t0, allowed_role_ids=[])
    assert await_kwargs(upsert_mock)["channel_id"] is UNSET
    assert await_kwargs(upsert_mock)["message"] is UNSET
    assert await_kwargs(upsert_mock)["show_streaks"] is UNSET
    assert await_kwargs(sync_mock)["allowed_role_ids"] == []


async def test_update_daily_levelup_config_normalizes_curr_time_and_rejects_invalid_inputs(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    upsert_mock = AsyncMock(return_value=ServerDailyLevelupConfig(server_id=111, roles=[]))
    monkeypatch.setattr(executors, "upsert_daily_levelup_config_row", upsert_mock)

    naive = datetime(2026, 12, 15, 12, 0, 0)
    pst = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))

    await update_daily_levelup_config(server_id=111, curr_time=naive)
    assert await_kwargs(upsert_mock)["curr_time"] == t0
    assert await_kwargs(upsert_mock)["curr_time"].tzinfo == UTC

    await update_daily_levelup_config(server_id=111, curr_time=pst)
    assert await_kwargs(upsert_mock)["curr_time"] == t0

    with pytest.raises(ValidationError):
        await update_daily_levelup_config(server_id=111, curr_time="2026-12-15T12:00:00Z")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        await update_daily_levelup_config(server_id=0, curr_time=t0)

    with pytest.raises(ValidationError):
        await update_daily_levelup_config(server_id=111, curr_time=t0, channel_id=0)

    with pytest.raises(ValidationError, match="non-empty"):
        await update_daily_levelup_config(server_id=111, curr_time=t0, message="")

    with pytest.raises(ValidationError, match="non-empty"):
        await update_daily_levelup_config(server_id=111, curr_time=t0, message="   \n\t  ")

    with pytest.raises(ValidationError, match="non-empty"):
        await update_daily_levelup_config(server_id=111, curr_time=t0, message="\u200b")

    with pytest.raises(ValidationError, match=f"at most {DAILY_LEVELUP_MESSAGE_MAX_LENGTH}"):
        await update_daily_levelup_config(
            server_id=111,
            curr_time=t0,
            message="x" * (DAILY_LEVELUP_MESSAGE_MAX_LENGTH + 1),
        )

    with pytest.raises(ValidationError):
        await update_daily_levelup_config(server_id=111, curr_time=t0, message=123)  # type: ignore[arg-type]

    with pytest.raises(ValidationError, match=f"at most {DAILY_LEVELUP_MAX_ALLOWED_ROLES}"):
        await update_daily_levelup_config(
            server_id=111,
            curr_time=t0,
            allowed_role_ids=list(range(1, DAILY_LEVELUP_MAX_ALLOWED_ROLES + 2)),
        )

    with pytest.raises(ValidationError):
        await update_daily_levelup_config(
            server_id=111,
            curr_time=t0,
            allowed_role_ids="123",  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        await update_daily_levelup_config(
            server_id=111,
            curr_time=t0,
            show_streaks=1,  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        await update_daily_levelup_config(
            server_id=111,
            curr_time=t0,
            show_streaks=None,  # type: ignore[arg-type]
        )


async def test_update_daily_levelup_config_raises_if_reload_missing_after_role_sync(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(
        executors,
        "upsert_daily_levelup_config_row",
        AsyncMock(return_value=ServerDailyLevelupConfig(server_id=111, roles=[])),
    )
    monkeypatch.setattr(executors, "sync_daily_levelup_roles", AsyncMock(return_value=None))
    monkeypatch.setattr(executors, "select_daily_levelup_config", AsyncMock(return_value=None))

    with pytest.raises(NoResultFound, match="ServerDailyLevelupConfig missing after upsert"):
        await update_daily_levelup_config(server_id=111, curr_time=t0, allowed_role_ids=[10])


async def test_delete_daily_levelup_config_returns_deleted_or_none_and_validates_server_id(
    monkeypatch: pytest.MonkeyPatch,
    _fake_db_sessions: MagicMock,
):
    existing = ServerDailyLevelupConfig(server_id=111, channel_id=555, message="Gz!", roles=[])
    delete_mock = AsyncMock(side_effect=[existing, None])
    monkeypatch.setattr(executors, "delete_daily_levelup_config_row", delete_mock)

    deleted = await delete_daily_levelup_config(server_id=111)
    assert deleted is existing
    delete_mock.assert_awaited_with(session=_fake_db_sessions, server_id=111)

    missing = await delete_daily_levelup_config(server_id=999)
    assert missing is None

    with pytest.raises(ValidationError):
        await delete_daily_levelup_config(server_id=-1)
