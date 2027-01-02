import asyncio
from typing import Any, cast

import pytest

from domain.guild_applications.models import GuildApplicationKey
from services.guild_applications.locks import (
    GuildApplicationApplyLockKey,
    GuildApplicationsGuildLockKey,
    GuildApplicationsLockRegistry,
    WaitlistRoleReconciliationLockKey,
    clear_guild_applications_locks,
    get_guild_applications_locks,
)


def test_guild_lock_key_validates_and_orders_deterministically() -> None:
    key_b = GuildApplicationsGuildLockKey(server_id=10, world="artale", normalized_guild_name="beta")
    key_a = GuildApplicationsGuildLockKey(server_id=10, world="artale", normalized_guild_name="alpha")
    key_other_world = GuildApplicationsGuildLockKey(server_id=10, world="chronos", normalized_guild_name="aaa")
    key_other_server = GuildApplicationsGuildLockKey(server_id=11, world="artale", normalized_guild_name="aaa")

    assert sorted([key_other_server, key_other_world, key_b, key_a]) == [
        key_a,
        key_b,
        key_other_world,
        key_other_server,
    ]
    assert (
        GuildApplicationsGuildLockKey.from_guild_key(
            server_id=10,
            guild_key=GuildApplicationKey(world="artale", normalized_guild_name="alpha"),
        )
        == key_a
    )


@pytest.mark.parametrize(
    ("server_id", "world", "normalized_guild_name"),
    [
        (0, "artale", "maple"),
        (-1, "artale", "maple"),
        (True, "artale", "maple"),
        (10, "Artale", "maple"),
        (10, " artale ", "maple"),
        (10, "", "maple"),
        (10, "artale", "Maple"),
        (10, "artale", " maple "),
        (10, "artale", ""),
    ],
)
def test_guild_lock_key_rejects_invalid_inputs(
    server_id: Any,
    world: str,
    normalized_guild_name: str,
) -> None:
    with pytest.raises(ValueError):
        GuildApplicationsGuildLockKey(
            server_id=server_id,
            world=world,
            normalized_guild_name=normalized_guild_name,
        )


def test_lock_key_from_guild_key_rejects_non_guild_key() -> None:
    with pytest.raises(ValueError, match="GuildApplicationKey"):
        GuildApplicationsGuildLockKey.from_guild_key(
            server_id=10,
            guild_key=cast(Any, ("artale", "maple")),
        )
    with pytest.raises(ValueError, match="GuildApplicationKey"):
        GuildApplicationApplyLockKey.from_guild_key(
            server_id=10,
            guild_key=cast(Any, ("artale", "maple")),
            applicant_user_id=99,
        )


def test_apply_lock_key_validates_inputs() -> None:
    key = GuildApplicationApplyLockKey.from_guild_key(
        server_id=10,
        guild_key=GuildApplicationKey(world="artale", normalized_guild_name="maple"),
        applicant_user_id=42,
    )
    assert key == GuildApplicationApplyLockKey(
        server_id=10,
        world="artale",
        normalized_guild_name="maple",
        applicant_user_id=42,
    )

    for bad_user_id in (0, -5, True):
        with pytest.raises(ValueError):
            GuildApplicationApplyLockKey(
                server_id=10,
                world="artale",
                normalized_guild_name="maple",
                applicant_user_id=cast(Any, bad_user_id),
            )


def test_waitlist_role_lock_key_validates_inputs() -> None:
    key = WaitlistRoleReconciliationLockKey(server_id=10, user_id=42)
    assert key.server_id == 10
    assert key.user_id == 42

    for bad_id in (0, -1, True):
        with pytest.raises(ValueError):
            WaitlistRoleReconciliationLockKey(server_id=cast(Any, bad_id), user_id=42)
        with pytest.raises(ValueError):
            WaitlistRoleReconciliationLockKey(server_id=10, user_id=cast(Any, bad_id))


async def test_acquire_server_config_serializes_same_server_and_allows_parallel_other_server() -> None:
    registry = GuildApplicationsLockRegistry()
    events: list[str] = []
    first_entered = asyncio.Event()
    allow_first_exit = asyncio.Event()
    other_entered = asyncio.Event()

    async def first_task() -> None:
        async with registry.acquire_server_config(server_id=10):
            events.append("first_enter")
            first_entered.set()
            await allow_first_exit.wait()
            events.append("first_exit")

    async def second_task() -> None:
        await first_entered.wait()
        async with registry.acquire_server_config(server_id=10):
            events.append("second_enter")

    async def other_server_task() -> None:
        await first_entered.wait()
        async with registry.acquire_server_config(server_id=20):
            events.append("other_enter")
            other_entered.set()

    t1 = asyncio.create_task(first_task())
    t2 = asyncio.create_task(second_task())
    t3 = asyncio.create_task(other_server_task())

    await other_entered.wait()
    assert registry.server_config_locks.is_locked(10)
    assert "second_enter" not in events

    allow_first_exit.set()
    await asyncio.gather(t1, t2, t3)

    assert events.index("first_exit") < events.index("second_enter")
    assert len(registry.server_config_locks) == 0


async def test_acquire_guild_serializes_same_guild_and_allows_parallel_other_guild() -> None:
    registry = GuildApplicationsLockRegistry()
    events: list[str] = []
    first_entered = asyncio.Event()
    allow_first_exit = asyncio.Event()
    other_entered = asyncio.Event()

    async def first_task() -> None:
        async with registry.acquire_guild(server_id=10, world="artale", normalized_guild_name="alpha"):
            events.append("first_enter")
            first_entered.set()
            await allow_first_exit.wait()
            events.append("first_exit")

    async def second_task() -> None:
        await first_entered.wait()
        async with registry.acquire_guild(server_id=10, world="artale", normalized_guild_name="alpha"):
            events.append("second_enter")

    async def other_guild_task() -> None:
        await first_entered.wait()
        async with registry.acquire_guild(server_id=10, world="artale", normalized_guild_name="beta"):
            events.append("other_enter")
            other_entered.set()

    t1 = asyncio.create_task(first_task())
    t2 = asyncio.create_task(second_task())
    t3 = asyncio.create_task(other_guild_task())

    await other_entered.wait()
    assert "second_enter" not in events

    allow_first_exit.set()
    await asyncio.gather(t1, t2, t3)

    assert events.index("first_exit") < events.index("second_enter")
    assert len(registry.guild_locks) == 0


async def test_acquire_apply_delivery_and_waitlist_role_serialize_by_key() -> None:
    registry = GuildApplicationsLockRegistry()

    async def verify_serialization(
        acquire_same_1: Any,
        acquire_same_2: Any,
        acquire_other: Any,
    ) -> None:
        events: list[str] = []
        first_entered = asyncio.Event()
        allow_first_exit = asyncio.Event()
        other_entered = asyncio.Event()

        async def first() -> None:
            async with acquire_same_1():
                events.append("first_enter")
                first_entered.set()
                await allow_first_exit.wait()
                events.append("first_exit")

        async def second() -> None:
            await first_entered.wait()
            async with acquire_same_2():
                events.append("second_enter")

        async def other() -> None:
            await first_entered.wait()
            async with acquire_other():
                events.append("other_enter")
                other_entered.set()

        t1 = asyncio.create_task(first())
        t2 = asyncio.create_task(second())
        t3 = asyncio.create_task(other())
        await other_entered.wait()
        assert "second_enter" not in events
        allow_first_exit.set()
        await asyncio.gather(t1, t2, t3)
        assert events.index("first_exit") < events.index("second_enter")

    await verify_serialization(
        lambda: registry.acquire_apply(
            server_id=10,
            world="artale",
            normalized_guild_name="alpha",
            applicant_user_id=100,
        ),
        lambda: registry.acquire_apply(
            server_id=10,
            world="artale",
            normalized_guild_name="alpha",
            applicant_user_id=100,
        ),
        lambda: registry.acquire_apply(
            server_id=10,
            world="artale",
            normalized_guild_name="alpha",
            applicant_user_id=200,
        ),
    )
    assert len(registry.apply_locks) == 0

    await verify_serialization(
        lambda: registry.acquire_delivery(application_id=50),
        lambda: registry.acquire_delivery(application_id=50),
        lambda: registry.acquire_delivery(application_id=51),
    )
    assert len(registry.delivery_locks) == 0

    await verify_serialization(
        lambda: registry.acquire_waitlist_role(server_id=10, user_id=100),
        lambda: registry.acquire_waitlist_role(server_id=10, user_id=100),
        lambda: registry.acquire_waitlist_role(server_id=10, user_id=200),
    )
    assert len(registry.waitlist_role_locks) == 0


async def test_acquire_server_and_guilds_acquires_server_then_sorted_deduped_guilds() -> None:
    registry = GuildApplicationsLockRegistry()
    acquired_order: list[object] = []

    original_server_acquire = registry.server_config_locks.acquire
    original_guild_acquire = registry.guild_locks.acquire

    class _RecordingContext:
        def __init__(self, inner: Any, label: object) -> None:
            self._inner = inner
            self._label = label

        async def __aenter__(self) -> None:
            await self._inner.__aenter__()
            acquired_order.append(self._label)

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
            return await self._inner.__aexit__(exc_type, exc, tb)

    registry.server_config_locks.acquire = lambda key: _RecordingContext(  # type: ignore[method-assign]
        original_server_acquire(key),
        ("server", key),
    )
    registry.guild_locks.acquire = lambda key: _RecordingContext(  # type: ignore[method-assign]
        original_guild_acquire(key),
        ("guild", key.world, key.normalized_guild_name),
    )

    alpha = GuildApplicationKey(world="artale", normalized_guild_name="alpha")
    beta = GuildApplicationKey(world="artale", normalized_guild_name="beta")
    chronos_aaa = GuildApplicationKey(world="chronos", normalized_guild_name="aaa")

    async with registry.acquire_server_and_guilds(
        server_id=10,
        guild_keys=[chronos_aaa, beta, alpha, beta],
    ):
        assert registry.server_config_locks.is_locked(10)
        assert registry.guild_locks.is_locked(
            GuildApplicationsGuildLockKey.from_guild_key(server_id=10, guild_key=alpha)
        )
        assert registry.guild_locks.is_locked(
            GuildApplicationsGuildLockKey.from_guild_key(server_id=10, guild_key=beta)
        )
        assert registry.guild_locks.is_locked(
            GuildApplicationsGuildLockKey.from_guild_key(server_id=10, guild_key=chronos_aaa)
        )

    assert acquired_order == [
        ("server", 10),
        ("guild", "artale", "alpha"),
        ("guild", "artale", "beta"),
        ("guild", "chronos", "aaa"),
    ]
    assert len(registry.server_config_locks) == 0
    assert len(registry.guild_locks) == 0


async def test_acquire_guilds_opposite_input_orders_do_not_deadlock() -> None:
    registry = GuildApplicationsLockRegistry()
    alpha = GuildApplicationKey(world="artale", normalized_guild_name="alpha")
    beta = GuildApplicationKey(world="artale", normalized_guild_name="beta")
    beta_lock_key = GuildApplicationsGuildLockKey.from_guild_key(server_id=10, guild_key=beta)
    completed: list[str] = []

    alpha_held = asyncio.Event()
    release_alpha = asyncio.Event()
    worker_started = {"ab": asyncio.Event(), "ba": asyncio.Event()}

    async def hold_alpha() -> None:
        async with registry.acquire_guild(server_id=10, world="artale", normalized_guild_name="alpha"):
            alpha_held.set()
            await release_alpha.wait()

    async def worker(name: str, keys: list[GuildApplicationKey]) -> None:
        worker_started[name].set()
        async with registry.acquire_guilds(server_id=10, guild_keys=keys):
            await asyncio.sleep(0)
            completed.append(name)

    blocker = asyncio.create_task(hold_alpha())
    await alpha_held.wait()

    worker_ab = asyncio.create_task(worker("ab", [alpha, beta]))
    worker_ba = asyncio.create_task(worker("ba", [beta, alpha]))
    await asyncio.gather(worker_started["ab"].wait(), worker_started["ba"].wait())
    # Yield so both workers reach their first lock acquisition while alpha is still held.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # worker("ba") must normalize [beta, alpha] to wait on alpha first instead of grabbing beta.
    assert not registry.guild_locks.is_locked(beta_lock_key)

    release_alpha.set()
    await asyncio.wait_for(asyncio.gather(blocker, worker_ab, worker_ba), timeout=2.0)
    assert sorted(completed) == ["ab", "ba"]
    assert len(registry.guild_locks) == 0


async def test_acquire_server_and_guilds_allows_empty_guild_keys() -> None:
    registry = GuildApplicationsLockRegistry()

    async with registry.acquire_server_and_guilds(server_id=10):
        assert registry.server_config_locks.is_locked(10)
        assert len(registry.guild_locks) == 0

    async with registry.acquire_guilds(server_id=10, guild_keys=()):
        assert len(registry.guild_locks) == 0

    assert len(registry.server_config_locks) == 0


async def test_acquire_server_and_guilds_validates_inputs_before_taking_server_lock() -> None:
    registry = GuildApplicationsLockRegistry()

    # Hold the server lock so any attempt to acquire it before validation would block forever.
    async with registry.acquire_server_config(server_id=10):
        for bad_guild_keys in ("abc", b"abc", 123, [("artale", "alpha")]):
            with pytest.raises(ValueError, match="guild_keys"):
                async with registry.acquire_server_and_guilds(
                    server_id=10,
                    guild_keys=cast(Any, bad_guild_keys),
                ):
                    pass

    with pytest.raises(ValueError, match="server_id"):
        async with registry.acquire_server_config(server_id=0):
            pass

    with pytest.raises(ValueError, match="application_id"):
        async with registry.acquire_delivery(application_id=0):
            pass


async def test_acquire_server_and_guilds_releases_held_locks_on_cancellation() -> None:
    registry = GuildApplicationsLockRegistry()
    alpha = GuildApplicationKey(world="artale", normalized_guild_name="alpha")
    beta = GuildApplicationKey(world="artale", normalized_guild_name="beta")
    alpha_lock_key = GuildApplicationsGuildLockKey.from_guild_key(server_id=10, guild_key=alpha)
    beta_lock_key = GuildApplicationsGuildLockKey.from_guild_key(server_id=10, guild_key=beta)

    beta_held = asyncio.Event()
    release_beta = asyncio.Event()

    async def hold_beta() -> None:
        async with registry.acquire_guild(server_id=10, world="artale", normalized_guild_name="beta"):
            beta_held.set()
            await release_beta.wait()

    async def acquire_all() -> None:
        async with registry.acquire_server_and_guilds(server_id=10, guild_keys=[beta, alpha]):
            pass

    blocker = asyncio.create_task(hold_beta())
    await beta_held.wait()

    waiter = asyncio.create_task(acquire_all())
    # Wait until waiter has acquired server_id=10 and alpha and is blocked on beta.
    while not (registry.server_config_locks.is_locked(10) and registry.guild_locks.is_locked(alpha_lock_key)):
        # Fail immediately if waiter exits or errors before holding both locks.
        assert not waiter.done()
        await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert not registry.server_config_locks.is_locked(10)
    assert not registry.guild_locks.is_locked(alpha_lock_key)
    assert registry.guild_locks.is_locked(beta_lock_key)

    release_beta.set()
    await blocker
    assert len(registry.server_config_locks) == 0
    assert len(registry.guild_locks) == 0


def test_default_lock_registry_singleton_and_clear() -> None:
    first = get_guild_applications_locks()
    assert get_guild_applications_locks() is first

    clear_guild_applications_locks()
    second = get_guild_applications_locks()
    assert second is not first
    assert get_guild_applications_locks() is second
