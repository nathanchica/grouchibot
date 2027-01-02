"""Multi-level async lock registry and lock-ordering helpers for guild applications.

Lock hierarchy (strictly enforced by callers to prevent AB/BA deadlocks and DB-across-HTTP stalls):

1. Outer Discord-delivery and cross-guild locks (may wrap short DB transactions that acquire
   inner locks; must NEVER be acquired while holding `server_config_locks` or `guild_locks`):
   - `apply_locks`: per `(server_id, world, normalized_guild_name, applicant_user_id)`
     serializing concurrent `Apply` reservations and private-thread setup.
   - `delivery_locks`: per `application_id` serializing Discord card post/edit/delete delivery
     without holding a DB session.
   - `waitlist_role_locks`: per `(server_id, user_id)` serializing cross-guild Waitlist Role
     authoritative reads and Discord role add/remove reconciliation.

2. Inner DB-state locks (must NEVER be held across Discord HTTP calls or while acquiring outer
   locks):
   - `server_config_locks`: per `server_id` serializing server-level config mutations, the
     10-guild cap, cross-slot channel validation, and `Remove Guild` / `Reset`.
   - `guild_locks`: per `(server_id, world, normalized_guild_name)` serializing guild-scoped
     application and waitlist DB transitions.

When an operation needs both inner levels, acquire `server_config_locks` first, then acquire
`guild_locks` in deterministic sorted key order. Use `acquire_server_and_guilds` when target
guild key(s) are known upfront (such as `Remove Guild`). When the target guild set must be
discovered authoritatively under `server_config_locks` (such as `Reset`), enter
`acquire_server_config`, perform an authoritative `use_cache=False` read, and then enter
`acquire_guilds`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Self

from domain.guild_applications.models import GuildApplicationKey
from utils.lock import KeyedAsyncLock
from utils.validation import require_positive_int


@dataclass(frozen=True, slots=True, kw_only=True, order=True)
class GuildApplicationsGuildLockKey:
    """Composite inner lock key for a single registered guild within a Discord server."""

    server_id: int
    world: str
    normalized_guild_name: str

    def __post_init__(self) -> None:
        require_positive_int(value=self.server_id, name="server_id")
        # Delegate world and normalized guild name checks so lock keys match data-layer canonical keys.
        GuildApplicationKey(world=self.world, normalized_guild_name=self.normalized_guild_name)

    @classmethod
    def from_guild_key(cls, *, server_id: int, guild_key: GuildApplicationKey) -> Self:
        """Builds a guild lock key from a validated `GuildApplicationKey`."""
        validated_guild_key = _require_guild_key(value=guild_key, name="guild_key")
        return cls(
            server_id=server_id,
            world=validated_guild_key.world,
            normalized_guild_name=validated_guild_key.normalized_guild_name,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class GuildApplicationApplyLockKey:
    """Composite outer lock key serializing concurrent `Apply` flows per applicant and guild."""

    server_id: int
    world: str
    normalized_guild_name: str
    applicant_user_id: int

    def __post_init__(self) -> None:
        require_positive_int(value=self.server_id, name="server_id")
        GuildApplicationKey(world=self.world, normalized_guild_name=self.normalized_guild_name)
        require_positive_int(value=self.applicant_user_id, name="applicant_user_id")

    @classmethod
    def from_guild_key(
        cls,
        *,
        server_id: int,
        guild_key: GuildApplicationKey,
        applicant_user_id: int,
    ) -> Self:
        """Builds an apply lock key from a validated `GuildApplicationKey`."""
        validated_guild_key = _require_guild_key(value=guild_key, name="guild_key")
        return cls(
            server_id=server_id,
            world=validated_guild_key.world,
            normalized_guild_name=validated_guild_key.normalized_guild_name,
            applicant_user_id=applicant_user_id,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class WaitlistRoleReconciliationLockKey:
    """Composite outer lock key serializing Waitlist Role add/remove reconciliation per server member."""

    server_id: int
    user_id: int

    def __post_init__(self) -> None:
        require_positive_int(value=self.server_id, name="server_id")
        require_positive_int(value=self.user_id, name="user_id")


def _require_guild_key(*, value: object, name: str) -> GuildApplicationKey:
    if not isinstance(value, GuildApplicationKey):
        raise ValueError(f"{name} must be a GuildApplicationKey instance")
    return value


def _require_guild_keys_iterable(*, value: object) -> Iterable[object]:
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise ValueError("guild_keys must be an iterable of GuildApplicationKey instances")
    return value


def _build_sorted_guild_lock_keys(
    *,
    server_id: int,
    guild_keys: Iterable[GuildApplicationKey],
) -> tuple[GuildApplicationsGuildLockKey, ...]:
    """Validates, deduplicates, and sorts per-guild lock keys for deterministic acquisition order."""
    validated_iterable = _require_guild_keys_iterable(value=guild_keys)
    validated_server_id = require_positive_int(value=server_id, name="server_id")
    unique_keys: set[GuildApplicationsGuildLockKey] = set()
    for guild_key in validated_iterable:
        validated_guild_key = _require_guild_key(value=guild_key, name="guild_keys entries")
        unique_keys.add(
            GuildApplicationsGuildLockKey(
                server_id=validated_server_id,
                world=validated_guild_key.world,
                normalized_guild_name=validated_guild_key.normalized_guild_name,
            )
        )
    return tuple(sorted(unique_keys))


_default_locks: GuildApplicationsLockRegistry | None = None


def get_guild_applications_locks() -> GuildApplicationsLockRegistry:
    """Returns the process-wide guild applications lock registry."""
    global _default_locks
    if _default_locks is None:
        _default_locks = GuildApplicationsLockRegistry()
    return _default_locks


def clear_guild_applications_locks() -> None:
    """Resets the process-wide guild applications lock registry (used by test teardown)."""
    global _default_locks
    _default_locks = None


class GuildApplicationsLockRegistry:
    """Holds all five keyed async locks for guild applications and exposes hierarchy-safe helpers."""

    def __init__(self) -> None:
        self._server_config_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
        self._guild_locks: KeyedAsyncLock[GuildApplicationsGuildLockKey] = KeyedAsyncLock()
        self._apply_locks: KeyedAsyncLock[GuildApplicationApplyLockKey] = KeyedAsyncLock()
        self._delivery_locks: KeyedAsyncLock[int] = KeyedAsyncLock()
        self._waitlist_role_locks: KeyedAsyncLock[WaitlistRoleReconciliationLockKey] = KeyedAsyncLock()

    @property
    def server_config_locks(self) -> KeyedAsyncLock[int]:
        """Inner lock keyed by `server_id` for server-level configuration mutations."""
        return self._server_config_locks

    @property
    def guild_locks(self) -> KeyedAsyncLock[GuildApplicationsGuildLockKey]:
        """Inner lock keyed by `(server_id, world, normalized_guild_name)` for guild mutations."""
        return self._guild_locks

    @property
    def apply_locks(self) -> KeyedAsyncLock[GuildApplicationApplyLockKey]:
        """Outer lock keyed by `(server_id, world, normalized_guild_name, applicant_user_id)`."""
        return self._apply_locks

    @property
    def delivery_locks(self) -> KeyedAsyncLock[int]:
        """Outer lock keyed by `application_id` for Discord card delivery."""
        return self._delivery_locks

    @property
    def waitlist_role_locks(self) -> KeyedAsyncLock[WaitlistRoleReconciliationLockKey]:
        """Outer lock keyed by `(server_id, user_id)` for Waitlist Role reconciliation."""
        return self._waitlist_role_locks

    @asynccontextmanager
    async def acquire_server_config(self, *, server_id: int) -> AsyncIterator[None]:
        """Acquires the inner per-server config lock (`server_id`).

        Never hold this lock across Discord HTTP calls or while acquiring outer locks
        (`apply_locks`, `delivery_locks`, or `waitlist_role_locks`).
        """
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        async with self._server_config_locks.acquire(validated_server_id):
            yield

    @asynccontextmanager
    async def acquire_guild(
        self,
        *,
        server_id: int,
        world: str,
        normalized_guild_name: str,
    ) -> AsyncIterator[None]:
        """Acquires the inner per-guild lock (`(server_id, world, normalized_guild_name)`).

        Never hold this lock across Discord HTTP calls, while acquiring `server_config_locks`,
        or while acquiring outer locks (`apply_locks`, `delivery_locks`, or `waitlist_role_locks`).
        """
        key = GuildApplicationsGuildLockKey(
            server_id=server_id,
            world=world,
            normalized_guild_name=normalized_guild_name,
        )
        async with self._guild_locks.acquire(key):
            yield

    @asynccontextmanager
    async def acquire_guilds(
        self,
        *,
        server_id: int,
        guild_keys: Iterable[GuildApplicationKey],
    ) -> AsyncIterator[None]:
        """Acquires inner per-guild locks for one server in deterministic sorted order.

        Deduplicates repeated keys to avoid self-deadlocks. Callers that also need the
        per-server config lock must hold `acquire_server_config` before entering this helper
        (or use `acquire_server_and_guilds` directly).
        """
        # Validate and sort all guild keys before acquiring any lock so invalid inputs fail fast.
        sorted_keys = _build_sorted_guild_lock_keys(server_id=server_id, guild_keys=guild_keys)
        async with AsyncExitStack() as stack:
            for key in sorted_keys:
                await stack.enter_async_context(self._guild_locks.acquire(key))
            yield

    @asynccontextmanager
    async def acquire_server_and_guilds(
        self,
        *,
        server_id: int,
        guild_keys: Iterable[GuildApplicationKey] = (),
    ) -> AsyncIterator[None]:
        """Acquires the inner `server_id` lock followed by sorted per-guild lock(s).

        Use this for operations whose target guild key(s) are known upfront (such as
        `Remove Guild`). For operations whose guild set must be discovered authoritatively
        under `server_config_locks` (such as `Reset`), enter `acquire_server_config`,
        perform an authoritative `use_cache=False` read, and then enter `acquire_guilds`.
        """
        validated_server_id = require_positive_int(value=server_id, name="server_id")
        # Validate and sort guild keys before acquiring server_id so bad inputs never contend on locks.
        sorted_keys = _build_sorted_guild_lock_keys(server_id=validated_server_id, guild_keys=guild_keys)
        async with self._server_config_locks.acquire(validated_server_id), AsyncExitStack() as stack:
            for key in sorted_keys:
                await stack.enter_async_context(self._guild_locks.acquire(key))
            yield

    @asynccontextmanager
    async def acquire_apply(
        self,
        *,
        server_id: int,
        world: str,
        normalized_guild_name: str,
        applicant_user_id: int,
    ) -> AsyncIterator[None]:
        """Acquires the outer per-applicant `Apply` lock.

        Sits strictly outside `server_config_locks` and `guild_locks`; may wrap short DB
        transactions that acquire inner locks, but must never be acquired inside them.
        """
        key = GuildApplicationApplyLockKey(
            server_id=server_id,
            world=world,
            normalized_guild_name=normalized_guild_name,
            applicant_user_id=applicant_user_id,
        )
        async with self._apply_locks.acquire(key):
            yield

    @asynccontextmanager
    async def acquire_delivery(self, *, application_id: int) -> AsyncIterator[None]:
        """Acquires the outer per-application card delivery lock (`application_id`).

        Sits strictly outside `server_config_locks` and `guild_locks`; must never be
        acquired inside them and must never hold a DB session across Discord HTTP calls.
        """
        validated_application_id = require_positive_int(value=application_id, name="application_id")
        async with self._delivery_locks.acquire(validated_application_id):
            yield

    @asynccontextmanager
    async def acquire_waitlist_role(self, *, server_id: int, user_id: int) -> AsyncIterator[None]:
        """Acquires the outer per-user Waitlist Role reconciliation lock (`(server_id, user_id)`).

        Sits strictly outside `server_config_locks` and `guild_locks`; must never be
        acquired inside them.
        """
        key = WaitlistRoleReconciliationLockKey(server_id=server_id, user_id=user_id)
        async with self._waitlist_role_locks.acquire(key):
            yield
