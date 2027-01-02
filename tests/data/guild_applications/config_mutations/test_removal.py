"""Unit tests for guild-removal and server-reset config mutations."""

from unittest.mock import AsyncMock

import pytest

from data.common.errors import mark_commit_ambiguous
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.config import get_guild_applications_config_cache
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutations import (
    remove_application_guild,
    reset_server_application_config,
)
from domain.guild_applications.constants import GuildApplicationStatus
from tests.data.guild_applications.cache.helpers import (
    make_config,
    make_guild,
    make_index_row,
    make_thread,
)
from tests.data.guild_applications.config_mutations.helpers import NOW, make_app


async def test_remove_guild_and_reset_evict_only_transitioned_apps_and_preserve_resolved(
    monkeypatch: pytest.MonkeyPatch,
):
    guild = make_guild(guild_config_id=1, server_id=100)
    guild.archive_channel_id = 999
    cfg = make_config(server_id=100, guilds=[guild])
    empty_cfg = make_config(server_id=100, guilds=[])

    active_app = make_app(app_id=10, server_id=100, applicant_user_id=200, status=GuildApplicationStatus.OPEN)
    resolved_app_id = 20
    resolved_thread_id = 800

    # Preload caches with both active app (10) and 7-day resolved app (20).
    await get_guild_applications_config_cache().load_all(loader=AsyncMock(return_value=[cfg]))
    await get_tracked_thread_index().load_all(
        loader=AsyncMock(
            return_value=[
                make_thread(thread_id=700, server_id=100, application_id=10, applicant_user_id=200),
                make_thread(thread_id=resolved_thread_id, server_id=100, application_id=resolved_app_id),
            ]
        )
    )
    await get_active_applicant_index().load_all(
        loader=AsyncMock(
            return_value=[
                make_index_row(application_id=10, server_id=100, applicant_user_id=200, thread_id=700),
                make_index_row(application_id=resolved_app_id, server_id=100, applicant_user_id=200, thread_id=800),
            ]
        )
    )

    transitioned = make_app(
        app_id=10,
        server_id=100,
        applicant_user_id=200,
        status=GuildApplicationStatus.GUILD_REMOVED,
        thread_id=700,
    )
    call_order: list[str] = []

    async def _transition(**_kwargs: object) -> tuple[GuildApplication, ...]:
        call_order.append("transition")
        return (transitioned,)

    async def _delete_guild(**_kwargs: object) -> None:
        call_order.append("delete_guild")

    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[cfg, empty_cfg]))
    monkeypatch.setattr(
        mutation_executors,
        "select_active_guild_applications_for_update",
        AsyncMock(return_value=[active_app]),
    )
    monkeypatch.setattr(mutation_executors, "transition_applications_to_guild_removed", _transition)
    monkeypatch.setattr(mutation_executors, "delete_application_guild_row", _delete_guild)
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", AsyncMock())

    removed = await remove_application_guild(server_id=100, guild_config_id=1, curr_time=NOW)
    assert removed is not None
    # Active apps MUST transition and flush before deleting parent guild config.
    assert call_order == ["transition", "delete_guild"]
    cached_after_remove = get_guild_applications_config_cache().peek_config(server_id=100)
    assert cached_after_remove is not None and cached_after_remove.guilds == []
    assert get_tracked_thread_index().peek_thread(thread_id=700) is None
    assert get_tracked_thread_index().peek_thread(thread_id=resolved_thread_id) is not None
    assert get_active_applicant_index().peek_applicant_application_ids(
        server_id=100,
        applicant_user_id=200,
    ) == frozenset({resolved_app_id})

    # Reset deletes parent config and invalidates server indexes on ambiguous commit error.
    await get_guild_applications_config_cache().load_all(loader=AsyncMock(return_value=[cfg]))
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr(mutation_executors, "delete_server_application_config_row", AsyncMock(return_value=None))
    reset_result = await reset_server_application_config(server_id=100, curr_time=NOW)
    assert reset_result is not None
    reset_cached = get_guild_applications_config_cache().peek_config(server_id=100)
    assert reset_cached is not None and reset_cached.guilds == [] and reset_cached.landing_channel_id is None
    assert get_tracked_thread_index().peek_thread(thread_id=resolved_thread_id) is not None

    # Ambiguous commit failure invalidates cache and both lookup indexes.
    monkeypatch.setattr(
        mutation_executors,
        "delete_server_application_config_row",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionError("lost during commit"))),
    )
    with pytest.raises(ConnectionError):
        await reset_server_application_config(server_id=100, curr_time=NOW)
    assert get_guild_applications_config_cache().peek_config(server_id=100) is None
    assert get_tracked_thread_index().lookup_thread(thread_id=resolved_thread_id) == (False, None)
    assert get_active_applicant_index().lookup_applicant(server_id=100, applicant_user_id=200) == (False, None)


async def test_remove_and_reset_missing_rows_and_sorted_locks(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=None))
    assert await remove_application_guild(server_id=100, guild_config_id=99, curr_time=NOW) is None
    assert await reset_server_application_config(server_id=100, curr_time=NOW) is None

    g1 = make_guild(guild_config_id=1, server_id=100, normalized_guild_name="zeta", guild_name="Zeta")
    g2 = make_guild(guild_config_id=2, server_id=100, normalized_guild_name="alpha", guild_name="Alpha")
    cfg = make_config(server_id=100, landing_channel_id=500, guilds=[g1, g2])
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))

    # Reset acquires per-guild advisory locks in sorted (world, normalized_guild_name) order.
    locked_order: list[tuple[str, str]] = []

    async def _record_guild_lock(**kwargs: object) -> None:
        locked_order.append((str(kwargs["world"]), str(kwargs["normalized_guild_name"])))

    monkeypatch.setattr(mutation_executors, "lock_guild_applications_for_update", _record_guild_lock)
    monkeypatch.setattr(mutation_executors, "select_active_guild_applications_for_update", AsyncMock(return_value=[]))
    monkeypatch.setattr(mutation_executors, "transition_applications_to_guild_removed", AsyncMock(return_value=()))
    monkeypatch.setattr(mutation_executors, "delete_server_application_config_row", AsyncMock(return_value=None))
    assert await reset_server_application_config(server_id=100, curr_time=NOW) is not None
    assert locked_order == [("windia", "alpha"), ("windia", "zeta")]
