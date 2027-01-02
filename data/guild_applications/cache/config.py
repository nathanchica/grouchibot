"""Startup-preloaded authoritative cache for server and guild application configurations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.cache import AuthoritativeCache, ScopedKeyMutation
from data.common.cache_mutations import (
    delete_through_cache,
    run_cached_transaction,
    save_through_cache,
)
from data.common.retry import run_read
from data.guild_applications import executors
from data.guild_applications.models import (
    ServerApplicationConfig,
    ServerApplicationGuild,
    ServerApplicationGuildQuestion,
    ServerApplicationGuildRole,
)
from data.metrics.constants import MetricName, MetricUserType
from domain.guild_applications.models import GuildApplicationKey
from utils.metrics import increment_metric
from utils.validation import require_positive_int


def _require_consistent_config(*, config: ServerApplicationConfig) -> ServerApplicationConfig:
    require_positive_int(value=config.server_id, name="server_id")
    if config.landing_channel_id is not None:
        require_positive_int(value=config.landing_channel_id, name="landing_channel_id")
    if config.waitlist_status_channel_id is not None:
        require_positive_int(value=config.waitlist_status_channel_id, name="waitlist_status_channel_id")
    if config.waitlist_status_message_id is not None:
        require_positive_int(value=config.waitlist_status_message_id, name="waitlist_status_message_id")
    if config.waitlist_role_id is not None:
        require_positive_int(value=config.waitlist_role_id, name="waitlist_role_id")
    if (
        config.landing_channel_id is not None
        and config.waitlist_status_channel_id is not None
        and config.landing_channel_id == config.waitlist_status_channel_id
    ):
        raise ValueError(
            f"landing_channel_id and waitlist_status_channel_id must differ for server '{config.server_id}'"
        )
    if config.waitlist_status_message_id is not None and config.waitlist_status_channel_id is None:
        raise ValueError(
            f"waitlist_status_message_id requires waitlist_status_channel_id for server '{config.server_id}'"
        )
    seen_guild_keys: set[tuple[str, str]] = set()
    seen_guild_ids: set[int] = set()
    for guild in config.guilds:
        if guild.server_id != config.server_id:
            raise ValueError(
                f"Guild config '{guild.world}:{guild.normalized_guild_name}' belongs to server "
                f"'{guild.server_id}', expected '{config.server_id}'"
            )
        guild_key = (guild.world, guild.normalized_guild_name)
        if guild_key in seen_guild_keys:
            raise ValueError(
                f"Duplicate guild config key '{guild.world}:{guild.normalized_guild_name}' "
                f"for server '{config.server_id}'"
            )
        seen_guild_keys.add(guild_key)
        # Read from __dict__ because SQLAlchemy types `id` as int even when transient objects hold None.
        guild_id: int | None = guild.__dict__.get("id")
        if guild_id is not None:
            validated_guild_id = require_positive_int(value=guild_id, name="guild_config_id")
            if validated_guild_id in seen_guild_ids:
                raise ValueError(f"Duplicate guild_config_id '{validated_guild_id}' for server '{config.server_id}'")
            seen_guild_ids.add(validated_guild_id)
    return config


def default_server_application_config(*, server_id: int) -> ServerApplicationConfig:
    """Returns an unsaved default `ServerApplicationConfig` for `server_id`."""
    validated_server_id = require_positive_int(value=server_id, name="server_id")
    return ServerApplicationConfig(
        server_id=validated_server_id,
        landing_channel_id=None,
        waitlist_status_channel_id=None,
        waitlist_status_message_id=None,
        waitlist_role_id=None,
        guilds=[],
    )


def clone_server_application_guild(*, guild: ServerApplicationGuild) -> ServerApplicationGuild:
    """Returns a detached copy of `ServerApplicationGuild` with cloned `roles` and `questions`."""
    # Copy only scalar columns and loaded roles/questions so lazy="raise" relationships are never touched.
    cloned_roles = [
        ServerApplicationGuildRole(
            guild_config_id=role.guild_config_id,
            action_kind=role.action_kind,
            role_id=role.role_id,
            sort_order=role.sort_order,
            created_at=role.created_at,
        )
        for role in guild.roles
    ]
    cloned_questions = [
        ServerApplicationGuildQuestion(
            id=question.id,
            guild_config_id=question.guild_config_id,
            position=question.position,
            prompt=question.prompt,
            created_at=question.created_at,
            updated_at=question.updated_at,
        )
        for question in guild.questions
    ]
    return ServerApplicationGuild(
        id=guild.id,
        server_id=guild.server_id,
        world=guild.world,
        normalized_guild_name=guild.normalized_guild_name,
        guild_name=guild.guild_name,
        sort_order=guild.sort_order,
        is_paused=guild.is_paused,
        description=guild.description,
        questions_revision=guild.questions_revision,
        open_channel_id=guild.open_channel_id,
        waitlist_channel_id=guild.waitlist_channel_id,
        archive_channel_id=guild.archive_channel_id,
        threads_parent_channel_id=guild.threads_parent_channel_id,
        welcome_channel_id=guild.welcome_channel_id,
        show_waitlist_position=guild.show_waitlist_position,
        require_timezone=guild.require_timezone,
        require_character=guild.require_character,
        min_character_level=guild.min_character_level,
        require_preferred_name=guild.require_preferred_name,
        welcome_message=guild.welcome_message,
        rejection_message=guild.rejection_message,
        launcher_message_id=guild.launcher_message_id,
        dashboard_message_id=guild.dashboard_message_id,
        waitlist_index_message_id=guild.waitlist_index_message_id,
        created_at=guild.created_at,
        updated_at=guild.updated_at,
        roles=cloned_roles,
        questions=cloned_questions,
    )


def clone_server_application_config(*, config: ServerApplicationConfig) -> ServerApplicationConfig:
    """Returns a detached copy of `ServerApplicationConfig` so callers cannot mutate cached objects."""
    return ServerApplicationConfig(
        server_id=config.server_id,
        landing_channel_id=config.landing_channel_id,
        waitlist_status_channel_id=config.waitlist_status_channel_id,
        waitlist_status_message_id=config.waitlist_status_message_id,
        waitlist_role_id=config.waitlist_role_id,
        created_at=config.created_at,
        updated_at=config.updated_at,
        guilds=[clone_server_application_guild(guild=guild) for guild in config.guilds],
    )


class ScopedConfigMutation:
    """Cloned, consistency-checked mutation handle passed to `GuildApplicationsConfigCache.run_transaction`."""

    __slots__ = ("_tx",)

    def __init__(self, *, tx: ScopedKeyMutation[int, ServerApplicationConfig]) -> None:
        self._tx = tx

    def _prepare(self, *, config: ServerApplicationConfig) -> ServerApplicationConfig:
        _require_consistent_config(config=config)
        if config.server_id != self._tx.key:
            raise ValueError(f"Config belongs to server '{config.server_id}', expected '{self._tx.key}'")
        return clone_server_application_config(config=config)

    @property
    def key(self) -> int:
        """Returns the locked `server_id` for this mutation scope."""
        return self._tx.key

    @property
    def lifecycle_state(self) -> DbLifecycleState:
        """Returns the DB lifecycle state captured when the mutation lock was acquired."""
        return self._tx.lifecycle_state

    def set(self, config: ServerApplicationConfig) -> bool:
        """Stores a validated, detached clone of `config` for the locked server."""
        return self._tx.set(self._prepare(config=config))

    def delete(self) -> bool:
        """Removes the locked server's persisted config (reverting to default)."""
        return self._tx.delete()

    def update_if_cached(
        self,
        *,
        updater: Callable[[ServerApplicationConfig], ServerApplicationConfig | None],
    ) -> bool:
        """Runs `updater` against a detached clone and stores a validated clone if it returns a config."""

        def _apply(current: ServerApplicationConfig) -> ServerApplicationConfig | None:
            updated = updater(clone_server_application_config(config=current))
            if updated is None:
                return None
            return self._prepare(config=updated)

        return self._tx.update_if_cached(updater=_apply)

    def invalidate(self) -> bool:
        """Marks the locked server dirty (or evicts its fallback entry)."""
        return self._tx.invalidate()


class GuildApplicationsConfigCache:
    """Authoritative in-memory cache storing server and per-guild application configurations."""

    def __init__(
        self,
        *,
        lifecycle_state_provider: Callable[[], DbLifecycleState] | None = None,
    ) -> None:
        self._cache: AuthoritativeCache[int, ServerApplicationConfig] = AuthoritativeCache(
            default_factory=lambda server_id: default_server_application_config(server_id=server_id),
            lifecycle_state_provider=lifecycle_state_provider,
        )

    async def _load_all_from_db(self) -> list[ServerApplicationConfig]:
        async def _read(session: AsyncSession) -> list[ServerApplicationConfig]:
            return await executors.select_all_application_configs(session=session)

        return await run_read(_read, operation_name="guild_applications.load_all_configs")

    async def _load_server_from_db(self, *, server_id: int) -> ServerApplicationConfig | None:
        async def _read(session: AsyncSession) -> ServerApplicationConfig | None:
            return await executors.select_application_config(session=session, server_id=server_id)

        return await run_read(_read, operation_name="guild_applications.load_server_config")

    async def _get_or_load_raw_config(
        self,
        *,
        server_id: int,
        loader: Callable[[], Awaitable[ServerApplicationConfig | None]] | None = None,
    ) -> ServerApplicationConfig:
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        effective_loader = (
            loader if loader is not None else (lambda: self._load_server_from_db(server_id=validated_server_id))
        )

        async def _load() -> ServerApplicationConfig | None:
            loaded = await effective_loader()
            if loaded is None:
                return None
            _require_consistent_config(config=loaded)
            if loaded.server_id != validated_server_id:
                raise ValueError(
                    f"Loaded config belongs to server '{loaded.server_id}', expected '{validated_server_id}'"
                )
            return clone_server_application_config(config=loaded)

        return await self._cache.get_or_load(
            validated_server_id,
            loader=_load,
            on_hit=lambda: increment_metric(
                server_id=validated_server_id,
                metric_key=MetricName.CACHE_GUILD_APPLICATIONS_CONFIG_HIT,
                user_type=MetricUserType.SYSTEM,
            ),
            on_miss=lambda: increment_metric(
                server_id=validated_server_id,
                metric_key=MetricName.CACHE_GUILD_APPLICATIONS_CONFIG_MISS,
                user_type=MetricUserType.SYSTEM,
            ),
        )

    def is_loaded(self) -> bool:
        """Returns True when the startup snapshot is loaded for the active DB lifecycle state."""
        return self._cache.is_loaded()

    def lookup_config(
        self,
        *,
        server_id: int,
    ) -> tuple[Literal[True], ServerApplicationConfig] | tuple[Literal[False], None]:
        """Synchronously returns `(True, cloned_config)` on cache hit, or `(False, None)` on miss."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        peek = self._cache.peek(validated_server_id)
        if peek[0] is False:
            return False, None
        return True, clone_server_application_config(config=peek[1])

    def peek_config(self, *, server_id: int) -> ServerApplicationConfig | None:
        """Synchronously returns a cloned `ServerApplicationConfig` from memory, or `None` on miss."""
        found, config = self.lookup_config(server_id=server_id)
        return config if found else None

    def lookup_guild_config(
        self,
        *,
        server_id: int,
        guild_config_id: int,
    ) -> tuple[Literal[True], ServerApplicationGuild | None] | tuple[Literal[False], None]:
        """Synchronously returns `(True, cloned_guild_or_none)` on server hit, or `(False, None)` on miss."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        validated_guild_id = require_positive_int(value=guild_config_id, name="guild_config_id")
        peek = self._cache.peek(validated_server_id)
        if peek[0] is False:
            return False, None
        # Clone only the matched guild rather than copying all sibling guilds on hot lookup paths.
        for guild in peek[1].guilds:
            if guild.id == validated_guild_id:
                return True, clone_server_application_guild(guild=guild)
        return True, None

    def lookup_guild_config_by_key(
        self,
        *,
        server_id: int,
        world: str,
        normalized_guild_name: str,
    ) -> tuple[Literal[True], ServerApplicationGuild | None] | tuple[Literal[False], None]:
        """Synchronously looks up a guild config by `(world, normalized_guild_name)` inside a cached server."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        key = GuildApplicationKey(world=world, normalized_guild_name=normalized_guild_name)
        peek = self._cache.peek(validated_server_id)
        if peek[0] is False:
            return False, None
        for guild in peek[1].guilds:
            if guild.world == key.world and guild.normalized_guild_name == key.normalized_guild_name:
                return True, clone_server_application_guild(guild=guild)
        return True, None

    def put_config(
        self,
        *,
        config: ServerApplicationConfig,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Stores a detached clone of `config` when `lifecycle_state` still matches."""
        _require_consistent_config(config=config)
        return self._cache.set(
            config.server_id,
            value=clone_server_application_config(config=config),
            lifecycle_state=lifecycle_state,
        )

    def delete_config(
        self,
        *,
        server_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Removes `server_id`'s persisted config (reverting to default) when `lifecycle_state` still matches."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        return self._cache.delete(validated_server_id, lifecycle_state=lifecycle_state)

    def invalidate_server(
        self,
        *,
        server_id: int,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> bool:
        """Marks `server_id` dirty in authoritative mode or drops its fallback entry."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        return self._cache.invalidate(validated_server_id, lifecycle_state=lifecycle_state)

    def clear(self, *, lifecycle_state: DbLifecycleState | None = None) -> bool:
        """Clears all authoritative and fallback config cache entries."""
        return self._cache.clear(lifecycle_state=lifecycle_state)

    async def load_all(
        self,
        *,
        loader: Callable[[], Awaitable[Sequence[ServerApplicationConfig]]] | None = None,
    ) -> int:
        """Loads all persisted server application configs into the authoritative cache."""
        effective_loader = loader if loader is not None else self._load_all_from_db
        loaded_count = 0

        async def _load() -> dict[int, ServerApplicationConfig]:
            nonlocal loaded_count
            rows = await effective_loader()
            by_server: dict[int, ServerApplicationConfig] = {}
            for row in rows:
                _require_consistent_config(config=row)
                if row.server_id in by_server:
                    raise ValueError(f"Duplicate server_id '{row.server_id}' in application config cache load")
                by_server[row.server_id] = clone_server_application_config(config=row)
            loaded_count = len(by_server)
            return by_server

        committed = await self._cache.load_all(loader=_load)
        return loaded_count if committed else 0

    async def get_or_load_config(
        self,
        *,
        server_id: int,
        loader: Callable[[], Awaitable[ServerApplicationConfig | None]] | None = None,
    ) -> ServerApplicationConfig:
        """Returns a cloned cached `ServerApplicationConfig`, loading from DB on miss or dirty state."""
        resolved = await self._get_or_load_raw_config(server_id=server_id, loader=loader)
        return clone_server_application_config(config=resolved)

    async def get_or_load_guild_config(
        self,
        *,
        server_id: int,
        guild_config_id: int,
        loader: Callable[[], Awaitable[ServerApplicationConfig | None]] | None = None,
    ) -> ServerApplicationGuild | None:
        """Returns a single-guild clone by ID (without attaching `application_config`), loading on miss."""
        validated_guild_id = require_positive_int(value=guild_config_id, name="guild_config_id")
        resolved = await self._get_or_load_raw_config(server_id=server_id, loader=loader)
        # Clone only the matched guild to match DB executor shape and avoid copying sibling guilds.
        for guild in resolved.guilds:
            if guild.id == validated_guild_id:
                return clone_server_application_guild(guild=guild)
        return None

    async def get_or_load_guild_config_by_key(
        self,
        *,
        server_id: int,
        world: str,
        normalized_guild_name: str,
        loader: Callable[[], Awaitable[ServerApplicationConfig | None]] | None = None,
    ) -> ServerApplicationGuild | None:
        """Returns a single-guild clone by key (without attaching `application_config`), loading on miss."""
        key = GuildApplicationKey(world=world, normalized_guild_name=normalized_guild_name)
        resolved = await self._get_or_load_raw_config(server_id=server_id, loader=loader)
        for guild in resolved.guilds:
            if guild.world == key.world and guild.normalized_guild_name == key.normalized_guild_name:
                return clone_server_application_guild(guild=guild)
        return None

    async def run_transaction[R](
        self,
        *,
        server_id: int,
        operation: Callable[[AsyncSession], Awaitable[R]],
        on_commit: Callable[[R, ScopedConfigMutation], object],
        idempotent: bool = False,
        operation_name: str | None = None,
        on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
    ) -> R:
        """Serializes a `server_id` transaction under the config cache lock and updates or invalidates safely."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        return await run_cached_transaction(
            self._cache,
            validated_server_id,
            operation=operation,
            on_commit=lambda result, tx: on_commit(result, ScopedConfigMutation(tx=tx)),
            idempotent=idempotent,
            operation_name=operation_name,
            on_ambiguous_error=on_ambiguous_error,
        )

    async def save_through_cache(
        self,
        *,
        server_id: int,
        operation: Callable[[AsyncSession], Awaitable[ServerApplicationConfig]],
        idempotent: bool = False,
        operation_name: str | None = None,
        on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
    ) -> ServerApplicationConfig:
        """Serializes a `server_id` config save and stores a detached clone on commit."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")

        def _to_cache_value(saved: ServerApplicationConfig) -> ServerApplicationConfig:
            _require_consistent_config(config=saved)
            if saved.server_id != validated_server_id:
                raise ValueError(
                    f"Saved config belongs to server '{saved.server_id}', expected '{validated_server_id}'"
                )
            return clone_server_application_config(config=saved)

        return await save_through_cache(
            self._cache,
            validated_server_id,
            operation=operation,
            to_cache_value=_to_cache_value,
            idempotent=idempotent,
            operation_name=operation_name,
            on_ambiguous_error=on_ambiguous_error,
        )

    async def delete_through_cache[R](
        self,
        *,
        server_id: int,
        operation: Callable[[AsyncSession], Awaitable[R]],
        idempotent: bool = False,
        operation_name: str | None = None,
        on_ambiguous_error: Callable[[DbLifecycleState], object] | None = None,
    ) -> R:
        """Serializes a `server_id` config deletion and reverts cache to default on commit."""
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        return await delete_through_cache(
            self._cache,
            validated_server_id,
            operation=operation,
            idempotent=idempotent,
            operation_name=operation_name,
            on_ambiguous_error=on_ambiguous_error,
        )


_default_config_cache: Final[GuildApplicationsConfigCache] = GuildApplicationsConfigCache()


def get_guild_applications_config_cache() -> GuildApplicationsConfigCache:
    """Returns the process-wide default `GuildApplicationsConfigCache` instance."""
    return _default_config_cache


async def load_guild_applications_config_cache() -> int:
    """Preloads all server application configs into the process-wide default cache."""
    return await _default_config_cache.load_all()


def clear_guild_applications_config_cache(*, lifecycle_state: DbLifecycleState | None = None) -> bool:
    """Clears the process-wide default `GuildApplicationsConfigCache` instance."""
    return _default_config_cache.clear(lifecycle_state=lifecycle_state)
