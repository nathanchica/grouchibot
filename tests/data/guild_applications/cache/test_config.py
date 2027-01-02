"""Unit tests for the guild applications configuration cache."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from data import client
from data.common.errors import mark_commit_ambiguous
from data.guild_applications import executors
from data.guild_applications.cache import config as ga_config_cache_module
from data.guild_applications.cache.config import (
    GuildApplicationsConfigCache,
    ScopedConfigMutation,
    clone_server_application_guild,
)
from data.guild_applications.models import (
    ServerApplicationConfig,
    ServerApplicationGuild,
    ServerApplicationGuildQuestion,
    ServerApplicationGuildRole,
)
from data.metrics.constants import PASSIVE_METRIC_KEYS, MetricName, MetricUserType
from domain.guild_applications.constants import GuildApplicationRoleAction
from tests.data.guild_applications.cache.helpers import make_config, make_guild
from tests.data.helpers import compile_pg


def test_config_cache_metric_is_passive():
    assert MetricName.CACHE_GUILD_APPLICATIONS_CONFIG_HIT in PASSIVE_METRIC_KEYS
    assert MetricName.CACHE_GUILD_APPLICATIONS_CONFIG_MISS not in PASSIVE_METRIC_KEYS


async def test_config_cache_cloning_defaults_lookups_and_validation():
    cache = GuildApplicationsConfigCache()
    guild = make_guild(guild_config_id=11, server_id=100, world="windia", normalized_guild_name="hive")
    config = make_config(server_id=100, guilds=[guild])

    # Unpreloaded cache misses for both server and guild lookups.
    assert cache.lookup_config(server_id=100) == (False, None)
    assert cache.peek_config(server_id=100) is None
    assert cache.lookup_guild_config(server_id=100, guild_config_id=11) == (False, None)
    assert cache.lookup_guild_config_by_key(server_id=100, world="windia", normalized_guild_name="hive") == (
        False,
        None,
    )

    assert await cache.load_all(loader=AsyncMock(return_value=[config])) == 1
    assert cache.is_loaded() is True

    # Mutating the caller's object or returned clones must never mutate cached state.
    config.landing_channel_id = 999
    guild.description = "Mutated source"
    guild.roles[0].role_id = 12345
    guild.questions[0].prompt = "Mutated prompt"

    found, fetched = cache.lookup_config(server_id=100)
    assert found is True and fetched is not None
    assert fetched.landing_channel_id == 500
    assert fetched.guilds[0].description == "Friendly guild"
    assert fetched.guilds[0].roles[0].role_id == 901
    assert fetched.guilds[0].questions[0].prompt == "Why join?"
    fetched.guilds[0].description = "Mutated clone"
    fetched.guilds[0].roles.clear()
    fetched.guilds[0].questions.clear()

    found_guild, fetched_guild = cache.lookup_guild_config(server_id=100, guild_config_id=11)
    assert found_guild is True and fetched_guild is not None
    assert fetched_guild.description == "Friendly guild"
    assert len(fetched_guild.roles) == 1
    assert len(fetched_guild.questions) == 1
    fetched_guild.description = "Mutated single-guild clone"

    # Missing guild inside a cached server returns (True, None), distinct from a cache miss (False, None).
    assert cache.lookup_guild_config(server_id=100, guild_config_id=999) == (True, None)
    assert cache.lookup_guild_config_by_key(server_id=100, world="windia", normalized_guild_name="missing") == (
        True,
        None,
    )
    found_key, fetched_by_key = cache.lookup_guild_config_by_key(
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
    )
    assert found_key is True and fetched_by_key is not None and fetched_by_key.id == 11
    assert fetched_by_key.description == "Friendly guild"
    fetched_by_key.description = "Mutated key clone"
    found_again, fetched_again = cache.lookup_guild_config(server_id=100, guild_config_id=11)
    assert found_again is True and fetched_again is not None
    assert fetched_again.description == "Friendly guild"

    # Unconfigured server synthesizes an empty default in authoritative mode.
    found_default, default_cfg = cache.lookup_config(server_id=999)
    assert found_default is True and default_cfg is not None
    assert default_cfg.server_id == 999
    assert default_cfg.landing_channel_id is None
    assert default_cfg.waitlist_status_channel_id is None
    assert default_cfg.waitlist_status_message_id is None
    assert default_cfg.waitlist_role_id is None
    assert default_cfg.guilds == []

    # Consistency validation rejects mismatched server_id, duplicate guild keys, duplicate guild IDs, and servers.
    with pytest.raises(ValueError, match="expected '100'"):
        cache.put_config(config=make_config(server_id=100, guilds=[make_guild(server_id=200)]))
    with pytest.raises(ValueError, match="Duplicate guild config key"):
        cache.put_config(
            config=make_config(
                server_id=100,
                guilds=[
                    make_guild(guild_config_id=1, normalized_guild_name="hive"),
                    make_guild(guild_config_id=2, normalized_guild_name="hive"),
                ],
            )
        )
    with pytest.raises(ValueError, match="Duplicate guild_config_id"):
        cache.put_config(
            config=make_config(
                server_id=100,
                guilds=[
                    make_guild(guild_config_id=1, normalized_guild_name="hive"),
                    make_guild(guild_config_id=1, normalized_guild_name="other"),
                ],
            )
        )
    with pytest.raises(ValueError, match="Duplicate server_id"):
        await cache.load_all(loader=AsyncMock(return_value=[make_config(server_id=100), make_config(server_id=100)]))


async def test_config_cache_metrics_singleflight_lifecycle_and_tainting(monkeypatch: pytest.MonkeyPatch):
    metric_calls: list[tuple[int, str, MetricUserType]] = []
    monkeypatch.setattr(
        ga_config_cache_module,
        "increment_metric",
        lambda *, server_id, metric_key, user_type: metric_calls.append((server_id, metric_key, user_type)),
    )

    lifecycle_id = 1
    cache = GuildApplicationsConfigCache(lifecycle_state_provider=lambda: (True, lifecycle_id))
    cfg_100 = make_config(server_id=100, landing_channel_id=501)
    cfg_200 = make_config(server_id=200, landing_channel_id=502)

    # Concurrent mutation during load_all taints only the touched server.
    load_started = asyncio.Event()
    load_release = asyncio.Event()

    async def _slow_load_all() -> list[ServerApplicationConfig]:
        load_started.set()
        await load_release.wait()
        return [cfg_100, cfg_200]

    load_task = asyncio.create_task(cache.load_all(loader=_slow_load_all))
    await load_started.wait()
    assert cache.put_config(config=make_config(server_id=100, landing_channel_id=777)) is True
    load_release.set()
    assert await load_task == 2
    assert cache.lookup_config(server_id=100) == (False, None)
    found_200, loaded_200 = cache.lookup_config(server_id=200)
    assert found_200 is True and loaded_200 is not None and loaded_200.landing_channel_id == 502
    assert metric_calls == []

    # Hit emits HIT metric; miss coalesces concurrent callers under single-flight.
    hit_loader = AsyncMock(return_value=cfg_200)
    resolved_200 = await cache.get_or_load_config(server_id=200, loader=hit_loader)
    assert resolved_200.landing_channel_id == 502
    assert hit_loader.await_count == 0
    assert metric_calls == [(200, MetricName.CACHE_GUILD_APPLICATIONS_CONFIG_HIT, MetricUserType.SYSTEM)]

    miss_started = asyncio.Event()
    miss_release = asyncio.Event()
    calls = 0

    async def _slow_server_load() -> ServerApplicationConfig:
        nonlocal calls
        calls += 1
        miss_started.set()
        await miss_release.wait()
        return cfg_100

    t1 = asyncio.create_task(cache.get_or_load_config(server_id=100, loader=_slow_server_load))
    await miss_started.wait()
    t2 = asyncio.create_task(cache.get_or_load_config(server_id=100, loader=_slow_server_load))
    await asyncio.sleep(0)
    miss_release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.landing_channel_id == 501 and r2.landing_channel_id == 501
    assert calls == 1
    assert metric_calls[1:] == [
        (100, MetricName.CACHE_GUILD_APPLICATIONS_CONFIG_MISS, MetricUserType.SYSTEM),
        (100, MetricName.CACHE_GUILD_APPLICATIONS_CONFIG_HIT, MetricUserType.SYSTEM),
    ]

    # DB lifecycle change isolates stale state immediately.
    lifecycle_id = 2
    assert cache.is_loaded() is False
    assert cache.lookup_config(server_id=200) == (False, None)
    assert cache.delete_config(server_id=200, lifecycle_state=(True, 1)) is False


async def test_config_cache_single_guild_get_or_load_avoids_attaching_parent():
    cache = GuildApplicationsConfigCache()
    guild = make_guild(guild_config_id=11, server_id=100, world="windia", normalized_guild_name="hive")
    cfg = make_config(server_id=100, guilds=[guild])
    loader = AsyncMock(return_value=cfg)

    loaded_by_id = await cache.get_or_load_guild_config(server_id=100, guild_config_id=11, loader=loader)
    assert loaded_by_id is not None and loaded_by_id.id == 11
    assert "application_config" not in loaded_by_id.__dict__
    assert loader.await_count == 1

    loaded_by_key = await cache.get_or_load_guild_config_by_key(
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        loader=loader,
    )
    assert loaded_by_key is not None and loaded_by_key.id == 11
    assert "application_config" not in loaded_by_key.__dict__
    assert loader.await_count == 1

    assert await cache.get_or_load_guild_config(server_id=100, guild_config_id=999, loader=loader) is None
    assert (
        await cache.get_or_load_guild_config_by_key(
            server_id=100,
            world="windia",
            normalized_guild_name="missing",
            loader=loader,
        )
        is None
    )


async def test_config_cache_transactional_helpers(monkeypatch: pytest.MonkeyPatch):
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_tx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_transaction", _fake_tx)

    cache = GuildApplicationsConfigCache()
    saved_cfg = make_config(server_id=100, landing_channel_id=501)

    # save_through_cache writes a detached clone through on commit.
    result = await cache.save_through_cache(
        server_id=100,
        operation=AsyncMock(return_value=saved_cfg),
    )
    assert result.landing_channel_id == 501
    saved_cfg.landing_channel_id = 999
    peeked = cache.peek_config(server_id=100)
    assert peeked is not None and peeked.landing_channel_id == 501

    # Clean rollback preserves cached state.
    with pytest.raises(RuntimeError, match="clean rollback"):
        await cache.save_through_cache(
            server_id=100,
            operation=AsyncMock(side_effect=RuntimeError("clean rollback")),
        )
    assert cache.peek_config(server_id=100) is not None

    # run_transaction updates cache on commit and invokes on_ambiguous_error on ambiguous failure.
    ambiguous_states: list[tuple[bool, int]] = []
    await cache.run_transaction(
        server_id=100,
        operation=AsyncMock(return_value=601),
        on_commit=lambda new_ch, tx: tx.set(make_config(server_id=100, landing_channel_id=new_ch)),
    )
    updated = cache.peek_config(server_id=100)
    assert updated is not None and updated.landing_channel_id == 601

    ambiguous_err = mark_commit_ambiguous(RuntimeError("lost conn"))
    with pytest.raises(RuntimeError, match="lost conn"):
        await cache.save_through_cache(
            server_id=100,
            operation=AsyncMock(side_effect=ambiguous_err),
            on_ambiguous_error=ambiguous_states.append,
        )
    assert len(ambiguous_states) == 1
    assert cache.lookup_config(server_id=100) == (False, None)

    # delete_through_cache reverts server config to default in authoritative mode.
    assert (
        await cache.load_all(loader=AsyncMock(return_value=[make_config(server_id=100, landing_channel_id=501)])) == 1
    )
    assert await cache.delete_through_cache(server_id=100, operation=AsyncMock(return_value=True)) is True
    found, reverted = cache.lookup_config(server_id=100)
    assert found is True and reverted is not None and reverted.landing_channel_id is None


async def test_config_sql_predicates_compile_for_postgresql():
    session = MagicMock()
    scalars_result = MagicMock()
    scalars_result.all.return_value = []
    session.scalars = AsyncMock(return_value=scalars_result)
    session.scalar = AsyncMock(return_value=None)

    await executors.select_all_application_configs(session=session)
    all_cfg_sql, _ = compile_pg(session.scalars.await_args_list[0].args[0])
    assert "FROM server_application_configs" in all_cfg_sql

    await executors.select_application_config(session=session, server_id=100)
    one_cfg_sql, one_cfg_params = compile_pg(session.scalar.await_args_list[0].args[0])
    assert "server_application_configs.server_id =" in one_cfg_sql
    assert 100 in one_cfg_params.values()


def test_clone_server_application_guild_copies_all_columns():
    created = datetime(2026, 12, 30, 8, 0, 0, tzinfo=UTC)
    updated = datetime(2026, 12, 31, 9, 30, 0, tzinfo=UTC)
    source = ServerApplicationGuild(
        id=42,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        guild_name="Hive",
        sort_order=3,
        is_paused=True,
        description="Apply here",
        questions_revision=7,
        open_channel_id=1001,
        waitlist_channel_id=1002,
        archive_channel_id=1003,
        threads_parent_channel_id=1004,
        welcome_channel_id=1005,
        show_waitlist_position=True,
        require_timezone=True,
        require_character=True,
        min_character_level=120,
        require_preferred_name=True,
        welcome_message="Welcome {user}!",
        rejection_message="Sorry {user}.",
        launcher_message_id=2001,
        dashboard_message_id=2002,
        waitlist_index_message_id=2003,
        created_at=created,
        updated_at=updated,
        roles=[
            ServerApplicationGuildRole(
                guild_config_id=42,
                action_kind=GuildApplicationRoleAction.ACCEPT_ADD,
                role_id=3001,
                sort_order=2,
                created_at=created,
            )
        ],
        questions=[
            ServerApplicationGuildQuestion(
                id=4001,
                guild_config_id=42,
                position=1,
                prompt="Tell us about you.",
                created_at=created,
                updated_at=updated,
            )
        ],
    )

    cloned = clone_server_application_guild(guild=source)
    assert cloned is not source
    for attr in (
        "id",
        "server_id",
        "world",
        "normalized_guild_name",
        "guild_name",
        "sort_order",
        "is_paused",
        "description",
        "questions_revision",
        "open_channel_id",
        "waitlist_channel_id",
        "archive_channel_id",
        "threads_parent_channel_id",
        "welcome_channel_id",
        "show_waitlist_position",
        "require_timezone",
        "require_character",
        "min_character_level",
        "require_preferred_name",
        "welcome_message",
        "rejection_message",
        "launcher_message_id",
        "dashboard_message_id",
        "waitlist_index_message_id",
        "created_at",
        "updated_at",
    ):
        assert getattr(cloned, attr) == getattr(source, attr), f"Mismatch on {attr}"

    assert cloned.roles[0] is not source.roles[0]
    for attr in ("guild_config_id", "action_kind", "role_id", "sort_order", "created_at"):
        assert getattr(cloned.roles[0], attr) == getattr(source.roles[0], attr)
    assert cloned.questions[0] is not source.questions[0]
    for attr in ("id", "guild_config_id", "position", "prompt", "created_at", "updated_at"):
        assert getattr(cloned.questions[0], attr) == getattr(source.questions[0], attr)


async def test_config_cache_edge_paths_and_scoped_config_mutation(monkeypatch: pytest.MonkeyPatch):
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_tx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_transaction", _fake_tx)

    cache = GuildApplicationsConfigCache()
    assert (
        await cache.load_all(loader=AsyncMock(return_value=[make_config(server_id=100, landing_channel_id=501)])) == 1
    )

    # delete_config reverts authoritative entry to default; invalidate_server marks it dirty.
    assert cache.delete_config(server_id=100) is True
    found, reverted = cache.lookup_config(server_id=100)
    assert found is True and reverted is not None and reverted.landing_channel_id is None
    assert cache.invalidate_server(server_id=100) is True
    assert cache.lookup_config(server_id=100) == (False, None)

    # get_or_load_config handles None (default) and rejects mismatched server_id.
    loaded_default = await cache.get_or_load_config(server_id=100, loader=AsyncMock(return_value=None))
    assert loaded_default.server_id == 100 and loaded_default.landing_channel_id is None
    assert cache.invalidate_server(server_id=100) is True
    with pytest.raises(ValueError, match="expected '100'"):
        await cache.get_or_load_config(server_id=100, loader=AsyncMock(return_value=make_config(server_id=200)))

    # save_through_cache mismatched server_id fails post-commit and invalidates server 100.
    assert cache.put_config(config=make_config(server_id=100, landing_channel_id=501)) is True
    with pytest.raises(ValueError, match="expected '100'"):
        await cache.save_through_cache(
            server_id=100,
            operation=AsyncMock(return_value=make_config(server_id=200)),
        )
    assert cache.lookup_config(server_id=100) == (False, None)

    # ScopedConfigMutation clones set/update_if_cached inputs and validates server_id.
    observed_tx: ScopedConfigMutation | None = None
    source_cfg = make_config(server_id=100, landing_channel_id=601)

    def _on_set_commit(_res: object, tx: ScopedConfigMutation) -> None:
        nonlocal observed_tx
        observed_tx = tx
        assert tx.key == 100
        assert tx.lifecycle_state == client.get_db_lifecycle_state()
        assert tx.set(source_cfg) is True
        source_cfg.landing_channel_id = 999

    await cache.run_transaction(
        server_id=100,
        operation=AsyncMock(return_value=None),
        on_commit=_on_set_commit,
    )
    assert observed_tx is not None
    # Closed handle must refuse writes after run_transaction exits.
    with pytest.raises(RuntimeError, match="after its mutation_scope exits"):
        observed_tx.set(make_config(server_id=100, landing_channel_id=888))
    peeked = cache.peek_config(server_id=100)
    assert peeked is not None and peeked.landing_channel_id == 601

    def _mutate_and_return_none(current: ServerApplicationConfig) -> ServerApplicationConfig | None:
        current.landing_channel_id = 9999
        return None

    await cache.run_transaction(
        server_id=100,
        operation=AsyncMock(return_value=None),
        on_commit=lambda _res, tx: tx.update_if_cached(updater=_mutate_and_return_none),
    )
    still_601 = cache.peek_config(server_id=100)
    assert still_601 is not None and still_601.landing_channel_id == 601

    def _mutate_in_updater(current: ServerApplicationConfig) -> ServerApplicationConfig:
        current.landing_channel_id = 702
        return current

    await cache.run_transaction(
        server_id=100,
        operation=AsyncMock(return_value=None),
        on_commit=lambda _res, tx: tx.update_if_cached(updater=_mutate_in_updater),
    )
    peeked_after = cache.peek_config(server_id=100)
    assert peeked_after is not None and peeked_after.landing_channel_id == 702

    # delete() reverts cached server to default; invalidate() marks it dirty.
    await cache.run_transaction(
        server_id=100,
        operation=AsyncMock(return_value=None),
        on_commit=lambda _res, tx: tx.delete(),
    )
    found_del, del_cfg = cache.lookup_config(server_id=100)
    assert found_del is True and del_cfg is not None and del_cfg.landing_channel_id is None
    await cache.run_transaction(
        server_id=100,
        operation=AsyncMock(return_value=None),
        on_commit=lambda _res, tx: tx.invalidate(),
    )
    assert cache.lookup_config(server_id=100) == (False, None)

    # Wrong server_id inside run_transaction invalidates server 100 instead of storing mismatched data.
    assert cache.put_config(config=make_config(server_id=100, landing_channel_id=501)) is True
    with pytest.raises(ValueError, match="expected '100'"):
        await cache.run_transaction(
            server_id=100,
            operation=AsyncMock(return_value=None),
            on_commit=lambda _res, tx: tx.set(make_config(server_id=200)),
        )
    assert cache.lookup_config(server_id=100) == (False, None)

    # delete_through_cache preserves cache on clean rollback and invalidates on ambiguous commit.
    assert cache.put_config(config=make_config(server_id=100, landing_channel_id=501)) is True
    with pytest.raises(RuntimeError, match="clean delete rollback"):
        await cache.delete_through_cache(
            server_id=100,
            operation=AsyncMock(side_effect=RuntimeError("clean delete rollback")),
        )
    assert cache.peek_config(server_id=100) is not None
    ambiguous_states: list[tuple[bool, int]] = []
    with pytest.raises(RuntimeError, match="lost delete conn"):
        await cache.delete_through_cache(
            server_id=100,
            operation=AsyncMock(side_effect=mark_commit_ambiguous(RuntimeError("lost delete conn"))),
            on_ambiguous_error=ambiguous_states.append,
        )
    assert len(ambiguous_states) == 1
    assert cache.lookup_config(server_id=100) == (False, None)

    # run_transaction preserves cache on clean rollback and invalidates on ambiguous failure.
    assert cache.put_config(config=make_config(server_id=100, landing_channel_id=501)) is True
    with pytest.raises(RuntimeError, match="clean tx rollback"):
        await cache.run_transaction(
            server_id=100,
            operation=AsyncMock(side_effect=RuntimeError("clean tx rollback")),
            on_commit=lambda _res, _tx: None,
        )
    assert cache.peek_config(server_id=100) is not None
    with pytest.raises(RuntimeError, match="lost tx conn"):
        await cache.run_transaction(
            server_id=100,
            operation=AsyncMock(side_effect=mark_commit_ambiguous(RuntimeError("lost tx conn"))),
            on_commit=lambda _res, _tx: None,
        )
    assert cache.lookup_config(server_id=100) == (False, None)


@pytest.mark.parametrize("invalid_guild_id", [0, -1, True])
async def test_config_cache_rejects_invalid_guild_config_id(
    monkeypatch: pytest.MonkeyPatch,
    invalid_guild_id: int,
):
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_tx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_transaction", _fake_tx)

    cache = GuildApplicationsConfigCache()
    invalid_config = make_config(
        server_id=100,
        guilds=[make_guild(guild_config_id=invalid_guild_id, server_id=100)],
    )

    with pytest.raises(ValueError, match="guild_config_id"):
        cache.put_config(config=invalid_config)

    with pytest.raises(ValueError, match="guild_config_id"):
        await cache.save_through_cache(
            server_id=100,
            operation=AsyncMock(return_value=invalid_config),
        )
    assert cache.lookup_config(server_id=100) == (False, None)


@pytest.mark.parametrize(
    ("world", "normalized_guild_name", "match"),
    [
        ("Windia", "hive", "world"),
        (" windia", "hive", "world"),
        ("windia", "Hive", "normalized_guild_name"),
        ("windia", " hive ", "normalized_guild_name"),
        ("windia", "   ", "normalized_guild_name"),
    ],
)
async def test_config_cache_key_lookups_reject_invalid_keys_without_db_load(
    world: str,
    normalized_guild_name: str,
    match: str,
):
    cache = GuildApplicationsConfigCache()
    loader = AsyncMock(return_value=make_config(server_id=100))

    with pytest.raises(ValueError, match=match):
        cache.lookup_guild_config_by_key(
            server_id=100,
            world=world,
            normalized_guild_name=normalized_guild_name,
        )

    with pytest.raises(ValueError, match=match):
        await cache.get_or_load_guild_config_by_key(
            server_id=100,
            world=world,
            normalized_guild_name=normalized_guild_name,
            loader=loader,
        )

    loader.assert_not_awaited()


async def test_config_cache_clones_and_validates_waitlist_v2_fields():
    cache = GuildApplicationsConfigCache()
    config = make_config(
        server_id=100,
        landing_channel_id=500,
        waitlist_status_channel_id=510,
        waitlist_status_message_id=610,
        waitlist_role_id=710,
    )
    assert await cache.load_all(loader=AsyncMock(return_value=[config])) == 1

    # Mutating caller copy must not affect cached waitlist v2 fields.
    config.waitlist_status_channel_id = 999
    config.waitlist_status_message_id = 999
    config.waitlist_role_id = 999

    found, fetched = cache.lookup_config(server_id=100)
    assert found is True and fetched is not None
    assert fetched.waitlist_status_channel_id == 510
    assert fetched.waitlist_status_message_id == 610
    assert fetched.waitlist_role_id == 710

    for invalid_id in (0, -1, True):
        with pytest.raises(ValueError, match="landing_channel_id"):
            cache.put_config(config=make_config(server_id=100, landing_channel_id=invalid_id))
        with pytest.raises(ValueError, match="waitlist_status_channel_id"):
            cache.put_config(config=make_config(server_id=100, waitlist_status_channel_id=invalid_id))
        with pytest.raises(ValueError, match="waitlist_status_message_id"):
            cache.put_config(
                config=make_config(
                    server_id=100,
                    waitlist_status_channel_id=510,
                    waitlist_status_message_id=invalid_id,
                )
            )
        with pytest.raises(ValueError, match="waitlist_role_id"):
            cache.put_config(config=make_config(server_id=100, waitlist_role_id=invalid_id))

    with pytest.raises(ValueError, match="must differ"):
        cache.put_config(config=make_config(server_id=100, landing_channel_id=500, waitlist_status_channel_id=500))
    with pytest.raises(ValueError, match="requires waitlist_status_channel_id"):
        cache.put_config(
            config=make_config(server_id=100, waitlist_status_channel_id=None, waitlist_status_message_id=610)
        )
