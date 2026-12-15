import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.errors import RoleOverlapError, mark_commit_ambiguous
from data.server_config import cache as config_cache
from data.server_config import executors
from data.server_config.cache import clear_server_config_cache, load_server_config_cache
from data.server_config.constants import DEFAULT_EMBED_COLOR, EmbedColor, ServerConfigRoleType
from data.server_config.models import ServerConfig, ServerConfigRole
from data.server_config.mutations import delete_server_config, update_server_config
from data.server_config.queries import get_server_config


@pytest.fixture(autouse=True)
def _clean_config_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_server_config_cache()
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_server_config_cache()


async def test_get_server_config_defaults_and_cache_cloning(monkeypatch: pytest.MonkeyPatch):
    select_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "select_server_config", select_mock)

    first = await get_server_config(server_id="111")
    second = await get_server_config(server_id=111)
    assert first.server_id == 111
    assert first.embed_color == DEFAULT_EMBED_COLOR
    assert first.admin_role_ids == []
    assert second is not first
    assert select_mock.await_count == 1

    # Bypassing cache reads directly from DB
    stored = ServerConfig(
        server_id=111,
        embed_color=EmbedColor.BLURPLE,
        roles=[ServerConfigRole(server_id=111, role_id=222, role_type=ServerConfigRoleType.ADMIN)],
    )
    select_mock.return_value = stored
    uncached = await get_server_config(server_id=111, use_cache=False)
    assert uncached.embed_color == EmbedColor.BLURPLE
    assert uncached.admin_role_ids == [222]
    assert select_mock.await_count == 2


async def test_get_server_config_cache_scope_isolates_across_client_generations(monkeypatch: pytest.MonkeyPatch):
    gen = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_client_generation", lambda: gen)

    first_cfg = ServerConfig(server_id=111, embed_color=EmbedColor.AQUA, roles=[])
    second_cfg = ServerConfig(server_id=111, embed_color=EmbedColor.RED, roles=[])
    select_mock = AsyncMock(side_effect=[first_cfg, second_cfg])
    monkeypatch.setattr(executors, "select_server_config", select_mock)

    loaded_1 = await get_server_config(server_id=111)
    assert loaded_1.embed_color == EmbedColor.AQUA
    assert select_mock.await_count == 1

    # Advancing client generation forces a fresh DB read under the new cache scope
    gen = 2
    loaded_2 = await get_server_config(server_id=111)
    assert loaded_2.embed_color == EmbedColor.RED
    assert select_mock.await_count == 2


async def test_update_server_config_validates_syncs_roles_and_invalidates_cache(monkeypatch: pytest.MonkeyPatch):
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_tx_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_transaction", _fake_tx_ctx)

    initial = ServerConfig(server_id=111, embed_color=EmbedColor.AQUA, roles=[])
    select_mock = AsyncMock(return_value=initial)
    upsert_mock = AsyncMock(return_value=ServerConfig(server_id=111, embed_color=EmbedColor.GOLD, roles=[]))
    sync_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(executors, "select_server_config", select_mock)
    monkeypatch.setattr(executors, "upsert_server_config_row", upsert_mock)
    monkeypatch.setattr(executors, "sync_server_config_roles", sync_mock)

    # Warm cache
    cached = await get_server_config(server_id=111)
    assert cached.embed_color == EmbedColor.AQUA
    assert select_mock.await_count == 1

    updated_with_roles = ServerConfig(
        server_id=111,
        embed_color=EmbedColor.GOLD,
        roles=[
            ServerConfigRole(server_id=111, role_id=10, role_type=ServerConfigRoleType.ADMIN),
            ServerConfigRole(server_id=111, role_id=20, role_type=ServerConfigRoleType.BLOCKED),
        ],
    )
    select_mock.return_value = updated_with_roles

    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    saved = await update_server_config(
        server_id="111",
        curr_time=t0,
        embed_color="gold",
        admin_role_ids=["10", 10],
        blocked_role_ids=[20],
        fame_emoji_id="<:star:00012345>",
        defame_emoji_id="💀",
    )
    assert saved.embed_color == EmbedColor.GOLD
    assert saved.admin_role_ids == [10]
    assert saved.blocked_role_ids == [20]
    upsert_mock.assert_awaited_once()
    assert upsert_mock.await_args.kwargs["curr_time"] == t0
    assert upsert_mock.await_args.kwargs["fame_emoji_id"] == "12345"
    assert upsert_mock.await_args.kwargs["defame_emoji_id"] == "💀"
    sync_mock.assert_awaited_once()
    assert sync_mock.await_args.kwargs["curr_time"] == t0
    assert sync_mock.await_args.kwargs["admin_role_ids"] == [10]
    assert sync_mock.await_args.kwargs["blocked_role_ids"] == [20]
    fake_session.expire_all.assert_called_once_with()

    # Also test int and leading-zero string emoji normalization
    saved_int = await update_server_config(
        server_id=111,
        curr_time=t0,
        fame_emoji_id=98765,
        defame_emoji_id="00042",
    )
    assert saved_int.embed_color == EmbedColor.GOLD
    assert upsert_mock.await_args.kwargs["fame_emoji_id"] == "98765"
    assert upsert_mock.await_args.kwargs["defame_emoji_id"] == "42"

    # Write-through keeps cache warm with updated config (no extra DB read)
    refetched = await get_server_config(server_id=111)
    assert refetched.embed_color == EmbedColor.GOLD
    assert select_mock.await_count == 2


async def test_update_server_config_rejects_invalid_inputs_and_translates_pg_errors(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    with pytest.raises(RoleOverlapError):
        await update_server_config(server_id=111, curr_time=t0, admin_role_ids=[10], blocked_role_ids=["10"])

    with pytest.raises(ValueError, match="must be different"):
        await update_server_config(server_id=111, curr_time=t0, fame_emoji_id="⭐", defame_emoji_id="⭐️")

    with pytest.raises(ValueError, match="at most 25"):
        await update_server_config(server_id=111, curr_time=t0, admin_role_ids=list(range(1, 27)))

    with pytest.raises(ValueError, match="between 1 and"):
        await update_server_config(server_id=111, curr_time=t0, fame_emoji_id="<:zero:000>")

    # Translates DB check violation for distinct emojis when only one was supplied
    check_orig = SimpleNamespace(
        sqlstate="23514", diag=SimpleNamespace(constraint_name="ck_server_configs_distinct_fame_emojis")
    )
    monkeypatch.setattr(
        executors,
        "upsert_server_config_row",
        AsyncMock(side_effect=IntegrityError("stmt", {}, check_orig)),  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="must be different"):
        await update_server_config(server_id=111, curr_time=t0, fame_emoji_id="⭐")

    # Translates DB primary key violation on server_config_roles when only one role list was supplied
    monkeypatch.setattr(
        executors,
        "upsert_server_config_row",
        AsyncMock(return_value=ServerConfig(server_id=111, embed_color=EmbedColor.AQUA, roles=[])),
    )
    pk_orig = SimpleNamespace(sqlstate="23505", diag=SimpleNamespace(constraint_name="pk_server_config_roles"))
    monkeypatch.setattr(
        executors,
        "sync_server_config_roles",
        AsyncMock(side_effect=IntegrityError("stmt", {}, pk_orig)),  # type: ignore[arg-type]
    )
    with pytest.raises(RoleOverlapError):
        await update_server_config(server_id=111, curr_time=t0, admin_role_ids=[10])


async def test_delete_server_config_writes_default_through_and_invalidates_on_error(
    monkeypatch: pytest.MonkeyPatch,
):
    existing = ServerConfig(server_id=111, embed_color=EmbedColor.RED, roles=[])
    select_mock = AsyncMock(return_value=existing)
    delete_mock = AsyncMock(return_value=existing)
    monkeypatch.setattr(executors, "select_server_config", select_mock)
    monkeypatch.setattr(executors, "delete_server_config_row", delete_mock)

    await get_server_config(server_id=111)
    assert select_mock.await_count == 1

    deleted = await delete_server_config(server_id="111")
    assert deleted is existing
    delete_mock.assert_awaited_once()

    # Successful delete writes default config through to cache without extra DB read
    select_mock.return_value = None
    after = await get_server_config(server_id=111)
    assert after.embed_color == DEFAULT_EMBED_COLOR
    assert select_mock.await_count == 1

    # Clean rollback preserves cache (does not cause extra DB read)
    monkeypatch.setattr(executors, "delete_server_config_row", AsyncMock(side_effect=RuntimeError("tx failed")))
    with pytest.raises(RuntimeError, match="tx failed"):
        await delete_server_config(server_id=111)
    await get_server_config(server_id=111)
    assert select_mock.await_count == 1

    # Ambiguous commit error invalidates only that server's cache so next read reloads from DB
    monkeypatch.setattr(
        executors,
        "delete_server_config_row",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("commit ack dropped"))),
    )
    with pytest.raises(ConnectionResetError, match="commit ack dropped"):
        await delete_server_config(server_id=111)
    await get_server_config(server_id=111)
    assert select_mock.await_count == 2


async def test_update_server_config_normalizes_and_validates_curr_time(monkeypatch: pytest.MonkeyPatch):
    upsert_mock = AsyncMock(return_value=ServerConfig(server_id=111, embed_color=EmbedColor.AQUA, roles=[]))
    sync_mock = AsyncMock(return_value=None)
    select_mock = AsyncMock(return_value=ServerConfig(server_id=111, embed_color=EmbedColor.AQUA, roles=[]))
    monkeypatch.setattr(executors, "upsert_server_config_row", upsert_mock)
    monkeypatch.setattr(executors, "sync_server_config_roles", sync_mock)
    monkeypatch.setattr(executors, "select_server_config", select_mock)

    expected_utc = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    naive = datetime(2026, 12, 7, 12, 0, 0)
    pst = datetime(2026, 12, 7, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))

    await update_server_config(server_id=111, curr_time=naive, embed_color=EmbedColor.BLUE)
    assert upsert_mock.await_args.kwargs["curr_time"] == expected_utc
    assert upsert_mock.await_args.kwargs["curr_time"].tzinfo == UTC

    await update_server_config(server_id=111, curr_time=pst, admin_role_ids=[10])
    assert upsert_mock.await_args.kwargs["curr_time"] == expected_utc
    assert sync_mock.await_args.kwargs["curr_time"] == expected_utc

    with pytest.raises(ValidationError):
        await update_server_config(server_id=111, curr_time="2026-12-07T12:00:00Z")  # type: ignore[arg-type]


async def test_get_server_config_records_unified_hit_and_miss_metrics(monkeypatch: pytest.MonkeyPatch):
    from data.metrics.constants import MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    monkeypatch.setattr(executors, "select_server_config", AsyncMock(return_value=None))
    await get_server_config(server_id=111)
    await get_server_config(server_id=111)

    await collector.flush_once()
    counters, _, _ = flush_mock.await_args.args
    counter_map = {c.metric_key: (c.delta, c.user_type) for c in counters}
    assert counter_map[MetricName.CACHE_SERVER_CONFIG_MISS] == (1, MetricUserType.SYSTEM)
    assert counter_map[MetricName.CACHE_SERVER_CONFIG_HIT] == (1, MetricUserType.SYSTEM)


async def test_load_server_config_cache_authoritative_reads_and_dirty_recovery(
    monkeypatch: pytest.MonkeyPatch,
):
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    cfg_111 = ServerConfig(
        server_id=111,
        embed_color=EmbedColor.GOLD,
        roles=[ServerConfigRole(server_id=111, role_id=10, role_type=ServerConfigRoleType.ADMIN)],
    )
    select_all_mock = AsyncMock(return_value=[cfg_111])
    select_one_mock = AsyncMock(return_value=ServerConfig(server_id=111, embed_color=EmbedColor.BLUE, roles=[]))
    monkeypatch.setattr(executors, "select_all_server_configs", select_all_mock)
    monkeypatch.setattr(executors, "select_server_config", select_one_mock)

    assert config_cache.is_server_config_cache_loaded() is False
    assert await load_server_config_cache() == 1
    assert config_cache.is_server_config_cache_loaded() is True
    select_all_mock.assert_awaited_once()

    # Configured and unconfigured guilds both serve from RAM with zero DB queries
    loaded_111 = await get_server_config(server_id=111)
    loaded_222 = await get_server_config(server_id=222)
    assert loaded_111.embed_color == EmbedColor.GOLD
    assert loaded_111.admin_role_ids == [10]
    assert loaded_222.embed_color == DEFAULT_EMBED_COLOR
    assert config_cache.peek_cached_server_config(server_id=111) is not None
    assert config_cache.peek_cached_server_config(server_id=222) is not None
    select_one_mock.assert_not_awaited()

    # Ambiguous commit error marks only server 111 dirty; server 222 stays cached
    monkeypatch.setattr(
        executors,
        "upsert_server_config_row",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionResetError("commit dropped"))),
    )
    with pytest.raises(ConnectionResetError):
        await update_server_config(server_id=111, curr_time=curr_time, embed_color=EmbedColor.BLUE)

    assert config_cache.peek_cached_server_config(server_id=111) is None
    assert config_cache.peek_cached_server_config(server_id=222) is not None

    reloaded_111 = await get_server_config(server_id=111)
    assert reloaded_111.embed_color == EmbedColor.BLUE
    select_one_mock.assert_awaited_once()
    assert config_cache.peek_cached_server_config(server_id=111) is not None

    # Repeat read uses refreshed authoritative cache with no extra DB query
    assert (await get_server_config(server_id=111)).embed_color == EmbedColor.BLUE
    select_one_mock.assert_awaited_once()

    # Invalidating a dirty server while its reload is in flight discards the stale reload result
    assert config_cache.invalidate_server_config_cache(server_id=111) is True
    reload_started = asyncio.Event()
    reload_release = asyncio.Event()
    reload_calls = 0

    async def _slow_reload(*, session, server_id):
        del session
        nonlocal reload_calls
        reload_calls += 1
        if reload_calls == 1:
            reload_started.set()
            await reload_release.wait()
            return ServerConfig(server_id=server_id, embed_color=EmbedColor.RED, roles=[])
        return ServerConfig(server_id=server_id, embed_color=EmbedColor.GREEN, roles=[])

    monkeypatch.setattr(executors, "select_server_config", _slow_reload)
    reload_task = asyncio.create_task(get_server_config(server_id=111))
    await reload_started.wait()
    assert config_cache.invalidate_server_config_cache(server_id=111) is False
    reload_release.set()
    assert (await reload_task).embed_color == EmbedColor.RED
    assert config_cache.peek_cached_server_config(server_id=111) is None
    assert (await get_server_config(server_id=111)).embed_color == EmbedColor.GREEN
    assert reload_calls == 2


async def test_config_mutations_serialize_per_server_and_guard_scope_changes(
    monkeypatch: pytest.MonkeyPatch,
):
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    current_scope = (True, 1)
    monkeypatch.setattr(client, "get_client_cache_scope", lambda: current_scope)
    monkeypatch.setattr(executors, "select_all_server_configs", AsyncMock(return_value=[]))
    await load_server_config_cache()

    # Concurrent updates for the same server_id execute serially via KeyedAsyncLock (commit A -> B stays B in RAM)
    first_in_tx = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def _ordered_upsert(*, session, server_id, curr_time, embed_color, **_kwargs):
        del session, server_id, curr_time
        label = "first" if embed_color == EmbedColor.RED else "second"
        order.append(f"start:{label}")
        if label == "first":
            first_in_tx.set()
            await release_first.wait()
        order.append(f"end:{label}")
        return ServerConfig(server_id=111, embed_color=embed_color, roles=[])

    monkeypatch.setattr(executors, "upsert_server_config_row", _ordered_upsert)
    first_task = asyncio.create_task(
        update_server_config(server_id=111, curr_time=curr_time, embed_color=EmbedColor.RED)
    )
    await first_in_tx.wait()
    second_task = asyncio.create_task(
        update_server_config(server_id=111, curr_time=curr_time, embed_color=EmbedColor.GREEN)
    )
    await asyncio.sleep(0)
    assert order == ["start:first"]

    release_first.set()
    await asyncio.gather(first_task, second_task)
    assert order == ["start:first", "end:first", "start:second", "end:second"]
    assert (await get_server_config(server_id=111)).embed_color == EmbedColor.GREEN

    # Mutations started in an old client scope must not invalidate/overwrite a newer scope's cache
    new_cfg = ServerConfig(server_id=111, embed_color=EmbedColor.TEAL, roles=[])
    for step in ("update", "delete"):
        started = asyncio.Event()
        release = asyncio.Event()

        async def _failing_op(
            *_args,
            _started: asyncio.Event = started,
            _release: asyncio.Event = release,
            _step: str = step,
            **_kwargs,
        ):
            _started.set()
            await _release.wait()
            raise mark_commit_ambiguous(RuntimeError(f"{_step} failed"))

        current_scope = (True, 1)
        if step == "update":
            monkeypatch.setattr(executors, "upsert_server_config_row", _failing_op)
            op_task = asyncio.create_task(
                update_server_config(server_id=111, curr_time=curr_time, embed_color=EmbedColor.RED)
            )
        else:
            monkeypatch.setattr(executors, "delete_server_config_row", _failing_op)
            op_task = asyncio.create_task(delete_server_config(server_id=111))

        await started.wait()
        current_scope = (True, 2)
        config_cache.put_cached_server_config(config=new_cfg)
        release.set()

        with pytest.raises(RuntimeError, match=f"{step} failed"):
            await op_task

        assert config_cache.peek_cached_server_config(server_id=111) is not None
        assert config_cache.peek_cached_server_config(server_id=111).embed_color == EmbedColor.TEAL  # type: ignore[union-attr]


async def test_load_server_config_cache_marks_concurrent_same_scope_mutation_dirty(
    monkeypatch: pytest.MonkeyPatch,
):
    curr_time = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    current_scope = (True, 1)
    monkeypatch.setattr(client, "get_client_cache_scope", lambda: current_scope)

    load_started = asyncio.Event()
    load_release = asyncio.Event()
    stale_111 = ServerConfig(server_id=111, embed_color=EmbedColor.AQUA, roles=[])
    clean_222 = ServerConfig(server_id=222, embed_color=EmbedColor.GOLD, roles=[])
    fresh_111 = ServerConfig(server_id=111, embed_color=EmbedColor.PURPLE, roles=[])

    async def _slow_select_all(*, session):
        del session
        load_started.set()
        await load_release.wait()
        return [stale_111, clean_222]

    select_one_mock = AsyncMock(return_value=fresh_111)
    monkeypatch.setattr(executors, "select_all_server_configs", _slow_select_all)
    monkeypatch.setattr(executors, "select_server_config", select_one_mock)
    monkeypatch.setattr(executors, "upsert_server_config_row", AsyncMock(return_value=fresh_111))

    load_task = asyncio.create_task(load_server_config_cache())
    await load_started.wait()

    await update_server_config(server_id=111, curr_time=curr_time, embed_color=EmbedColor.PURPLE)

    load_release.set()
    assert await load_task == 2

    # Server 222 stays cached, while server 111 is marked dirty and reloads fresh state on next read
    assert (await get_server_config(server_id=222)).embed_color == EmbedColor.GOLD
    select_one_mock.assert_not_awaited()

    assert config_cache.peek_cached_server_config(server_id=111) is None
    assert (await get_server_config(server_id=111)).embed_color == EmbedColor.PURPLE
    select_one_mock.assert_awaited_once()
