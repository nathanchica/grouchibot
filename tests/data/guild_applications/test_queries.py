"""Unit tests for guild applications public query entrypoints and cache routing."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from data import client
from data.guild_applications import executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.config import get_guild_applications_config_cache
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.constants import GuildApplicationStatus
from data.guild_applications.models import GuildApplication
from data.guild_applications.queries import (
    get_active_applications_for_thread_health_check,
    get_active_guild_application,
    get_all_indexed_application_rows,
    get_all_server_application_configs,
    get_applicant_applications,
    get_applicant_indexed_applications,
    get_application_guild_config,
    get_application_guild_config_by_key,
    get_applications_due_for_keepalive,
    get_applications_due_for_thread_deletion,
    get_applications_pending_removal_card_cleanup,
    get_applications_pending_removal_thread_cleanup,
    get_applications_pending_removal_waitlist_role_cleanup,
    get_expired_draft_applications,
    get_expired_waitlist_pending_applications,
    get_guild_application,
    get_guild_application_by_thread,
    get_guild_application_status_counts,
    get_guild_applications_by_status,
    get_guild_waitlist_entries,
    get_indexed_applicant_application_ids,
    get_resolved_applications_with_open_threads,
    get_server_active_application_counts,
    get_server_application_config,
    get_tracked_application_thread,
    get_waitlist_pending_applications_needing_reminder,
    has_active_waitlist_with_role,
)
from data.guild_applications.types import (
    GuildApplicationStatusCounts,
    ServerActiveApplicationCounts,
)
from tests.data.guild_applications.cache.helpers import (
    make_config,
    make_guild,
    make_index_row,
    make_thread,
)
from tests.data.helpers import await_kwargs


@pytest.fixture(autouse=True)
def _fake_db_session(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    yield fake_session


async def test_config_queries_respect_use_cache_and_default_fallback(monkeypatch: pytest.MonkeyPatch):
    guild = make_guild(guild_config_id=11, server_id=100, world="windia", normalized_guild_name="hive")
    cfg = make_config(server_id=100, guilds=[guild])
    assert await get_guild_applications_config_cache().load_all(loader=AsyncMock(return_value=[cfg])) == 1

    db_select_cfg = AsyncMock(return_value=None)
    db_select_all = AsyncMock(return_value=[cfg])
    db_select_guild_id = AsyncMock(return_value=guild)
    db_select_guild_key = AsyncMock(return_value=guild)
    monkeypatch.setattr(executors, "select_application_config", db_select_cfg)
    monkeypatch.setattr(executors, "select_all_application_configs", db_select_all)
    monkeypatch.setattr(executors, "select_application_guild_by_id", db_select_guild_id)
    monkeypatch.setattr(executors, "select_application_guild_by_key", db_select_guild_key)

    # Cached hits bypass PostgreSQL executors and return single-guild clones without parent back-pointer.
    cached_cfg = await get_server_application_config(server_id=100, use_cache=True)
    assert cached_cfg.server_id == 100 and len(cached_cfg.guilds) == 1
    cached_by_id = await get_application_guild_config(server_id=100, guild_config_id=11, use_cache=True)
    assert cached_by_id is not None and cached_by_id.id == 11
    assert "application_config" not in cached_by_id.__dict__
    cached_by_key = await get_application_guild_config_by_key(
        server_id=100,
        normalized_guild_name="HIVE",
        use_cache=True,
    )
    assert cached_by_key is not None and cached_by_key.id == 11
    assert "application_config" not in cached_by_key.__dict__
    assert await get_application_guild_config(server_id=100, guild_config_id=999, use_cache=True) is None
    assert (
        await get_application_guild_config_by_key(server_id=100, normalized_guild_name="missing", use_cache=True)
        is None
    )
    db_select_cfg.assert_not_awaited()
    db_select_guild_id.assert_not_awaited()
    db_select_guild_key.assert_not_awaited()

    # use_cache=False hits DB and synthesizes a default config when absent.
    fallback = await get_server_application_config(server_id=100, use_cache=False)
    assert fallback.server_id == 100
    assert fallback.landing_channel_id is None
    assert fallback.guilds == []

    # use_cache=False returns persisted row when present.
    db_select_cfg.return_value = cfg
    assert await get_server_application_config(server_id=100, use_cache=False) is cfg

    assert await get_all_server_application_configs() == [cfg]
    assert await get_application_guild_config(server_id=100, guild_config_id=11, use_cache=False) is guild
    assert (
        await get_application_guild_config_by_key(server_id=100, normalized_guild_name="HIVE", use_cache=False) is guild
    )
    assert await_kwargs(db_select_guild_key)["normalized_guild_name"] == "hive"
    assert await_kwargs(db_select_guild_key)["world"] == "windia"
    assert db_select_cfg.await_count == 2
    db_select_all.assert_awaited_once()
    db_select_guild_id.assert_awaited_once()
    db_select_guild_key.assert_awaited_once()


async def test_index_queries_respect_use_cache(monkeypatch: pytest.MonkeyPatch):
    thread_entry = make_thread(thread_id=700, server_id=100, application_id=10, applicant_user_id=200)
    index_row = make_index_row(application_id=10, server_id=100, applicant_user_id=200, thread_id=700)
    assert await get_tracked_thread_index().load_all(loader=AsyncMock(return_value=[thread_entry])) == 1
    assert await get_active_applicant_index().load_all(loader=AsyncMock(return_value=[index_row])) == 1

    db_select_thread = AsyncMock(return_value=thread_entry)
    db_select_ids = AsyncMock(return_value=frozenset({10, 11}))
    db_select_rows = AsyncMock(return_value=(index_row,))
    monkeypatch.setattr(executors, "select_tracked_thread", db_select_thread)
    monkeypatch.setattr(executors, "select_indexed_applicant_application_ids", db_select_ids)
    monkeypatch.setattr(executors, "select_indexed_applications", db_select_rows)

    assert await get_tracked_application_thread(thread_id=700, use_cache=True) == thread_entry
    assert await get_indexed_applicant_application_ids(server_id=100, applicant_user_id=200, use_cache=True) == (
        frozenset({10})
    )
    db_select_thread.assert_not_awaited()
    db_select_ids.assert_not_awaited()

    assert await get_tracked_application_thread(thread_id=700, use_cache=False) == thread_entry
    assert await get_indexed_applicant_application_ids(server_id=100, applicant_user_id=200, use_cache=False) == (
        frozenset({10, 11})
    )
    assert await get_all_indexed_application_rows(server_id=100, require_thread_id=True) == (index_row,)
    assert await_kwargs(db_select_rows)["server_id"] == 100
    assert await_kwargs(db_select_rows)["require_thread_id"] is True
    db_select_thread.assert_awaited_once()
    db_select_ids.assert_awaited_once()
    db_select_rows.assert_awaited_once()


async def test_application_waitlist_count_and_maintenance_queries(monkeypatch: pytest.MonkeyPatch):
    offset_now = datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected_utc = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    app_row = GuildApplication(
        id=10,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=200,
        status=GuildApplicationStatus.OPEN,
    )
    counts = GuildApplicationStatusCounts(open=1)
    server_counts = ServerActiveApplicationCounts(server_id=100, by_guild={}, totals=GuildApplicationStatusCounts())

    active_mock = AsyncMock(return_value=app_row)
    waitlist_mock = AsyncMock(return_value=[])
    card_cleanup_mock = AsyncMock(return_value=[])
    applicant_mock = AsyncMock(return_value=[app_row])
    by_status_mock = AsyncMock(return_value=[app_row])
    keepalive_mock = AsyncMock(return_value=[])

    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=app_row))
    monkeypatch.setattr(executors, "select_guild_application_by_thread", AsyncMock(return_value=app_row))
    monkeypatch.setattr(executors, "select_active_guild_application", active_mock)
    monkeypatch.setattr(executors, "select_resolved_applications_with_open_threads", AsyncMock(return_value=[app_row]))
    monkeypatch.setattr(executors, "select_applicant_applications", applicant_mock)
    monkeypatch.setattr(executors, "select_applicant_indexed_applications", AsyncMock(return_value=[app_row]))
    monkeypatch.setattr(executors, "select_guild_applications_by_status", by_status_mock)
    monkeypatch.setattr(executors, "select_guild_waitlist_entries", waitlist_mock)
    monkeypatch.setattr(executors, "select_guild_application_status_counts", AsyncMock(return_value=counts))
    monkeypatch.setattr(executors, "select_server_active_application_counts", AsyncMock(return_value=server_counts))
    monkeypatch.setattr(executors, "select_applications_pending_removal_card_cleanup", card_cleanup_mock)
    monkeypatch.setattr(executors, "select_applications_pending_removal_thread_cleanup", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        executors,
        "select_applications_pending_removal_waitlist_role_cleanup",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(executors, "select_has_active_waitlist_with_role", AsyncMock(return_value=True))
    monkeypatch.setattr(executors, "select_active_applications_for_thread_health_check", AsyncMock(return_value=[]))
    monkeypatch.setattr(executors, "select_expired_draft_applications", AsyncMock(return_value=[]))
    monkeypatch.setattr(executors, "select_expired_waitlist_pending_applications", AsyncMock(return_value=[]))
    monkeypatch.setattr(executors, "select_waitlist_pending_applications_needing_reminder", AsyncMock(return_value=[]))
    monkeypatch.setattr(executors, "select_applications_due_for_keepalive", keepalive_mock)
    monkeypatch.setattr(executors, "select_applications_due_for_thread_deletion", AsyncMock(return_value=[]))

    assert await get_guild_application(application_id=10, server_id=100) is app_row
    assert await get_guild_application_by_thread(thread_id=700, server_id=100) is app_row
    assert (
        await get_active_guild_application(server_id=100, normalized_guild_name="HIVE", applicant_user_id=200)
        is app_row
    )
    assert await_kwargs(active_mock)["normalized_guild_name"] == "hive"
    assert await_kwargs(active_mock)["world"] == "windia"

    assert await get_resolved_applications_with_open_threads(
        server_id=100,
        normalized_guild_name="HIVE",
        applicant_user_id=200,
    ) == [app_row]
    assert await get_applicant_indexed_applications(server_id=100, applicant_user_id=200) == [app_row]
    assert await get_guild_waitlist_entries(server_id=100, normalized_guild_name="HIVE", include_pending=False) == []
    assert await_kwargs(waitlist_mock)["normalized_guild_name"] == "hive"
    assert await_kwargs(waitlist_mock)["include_pending"] is False

    assert await get_guild_application_status_counts(server_id=100, normalized_guild_name="hive") == counts
    assert await get_server_active_application_counts(server_id=100) == server_counts
    assert await get_applications_pending_removal_card_cleanup(server_id=100, limit=5) == []
    assert await_kwargs(card_cleanup_mock)["limit"] == 5
    assert await get_applications_pending_removal_thread_cleanup(server_id=100, limit=5) == []
    assert await get_applications_pending_removal_waitlist_role_cleanup(server_id=100, limit=5) == []
    assert (
        await has_active_waitlist_with_role(
            server_id=100,
            applicant_user_id=200,
            role_id=888,
            exclude_application_id=10,
        )
        is True
    )
    assert await get_active_applications_for_thread_health_check(null_thread_created_before=offset_now) == []
    assert await get_expired_draft_applications(inactive_before=offset_now) == []
    assert await get_expired_waitlist_pending_applications(offered_before=offset_now) == []
    assert await get_waitlist_pending_applications_needing_reminder(offered_before=offset_now) == []
    assert await get_applications_due_for_thread_deletion(delete_before=offset_now) == []

    # Empty status sequences short-circuit with zero DB executor calls.
    assert await get_applicant_applications(server_id=100, applicant_user_id=200, statuses=()) == []
    assert await get_guild_applications_by_status(server_id=100, normalized_guild_name="hive", statuses=()) == []
    applicant_mock.assert_not_awaited()
    by_status_mock.assert_not_awaited()

    assert await get_applicant_applications(server_id=100, applicant_user_id=200) == [app_row]
    assert await_kwargs(applicant_mock)["statuses"] is None
    assert await get_applicant_applications(server_id=100, applicant_user_id=200, statuses=["open", "OPEN"]) == [
        app_row
    ]
    assert await_kwargs(applicant_mock)["statuses"] == (GuildApplicationStatus.OPEN,)
    assert await get_guild_applications_by_status(
        server_id=100,
        normalized_guild_name="HIVE",
        statuses=["OPEN", "open"],
    ) == [app_row]
    assert await_kwargs(by_status_mock)["normalized_guild_name"] == "hive"
    assert await_kwargs(by_status_mock)["statuses"] == (GuildApplicationStatus.OPEN,)
    assert await get_applications_due_for_keepalive(keepalive_before=offset_now) == []
    assert await_kwargs(keepalive_mock)["keepalive_before"] == expected_utc
    assert "statuses" not in await_kwargs(keepalive_mock)
    assert applicant_mock.await_count == 2
    by_status_mock.assert_awaited_once()
    keepalive_mock.assert_awaited_once()

    with pytest.raises(ValidationError):
        await get_guild_application(application_id=0)
    with pytest.raises(ValidationError):
        await get_guild_applications_by_status(server_id=100, normalized_guild_name="hive", statuses="open")
