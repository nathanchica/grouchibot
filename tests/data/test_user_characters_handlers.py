from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from data import client
from data.common.errors import DuplicateRecordError, UserCharacterAlreadyRegisteredError, UserCharacterCapacityError
from data.user_characters import cache as user_characters_cache
from data.user_characters import executors
from data.user_characters.cache import clear_user_characters_cache, peek_cached_user_characters
from data.user_characters.models import UserCharacter
from data.user_characters.mutations import create_user_character, delete_user_character
from data.user_characters.queries import (
    get_all_registered_character_user_ids,
    get_all_user_characters,
    get_first_user_characters,
    get_user_character_by_name,
    get_user_characters,
)
from domain.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH, USER_MAX_CHARACTERS
from tests.data.helpers import FakePGError, await_args, await_kwargs


@pytest.fixture(autouse=True)
def _clean_user_characters_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_user_characters_cache()
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_user_characters_cache()


async def test_get_user_characters_caching_cloning_and_peek(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stored = [
        UserCharacter(id=1, user_id=222, name="First", normalized_name="first", created_at=t0),
        UserCharacter(
            id=2,
            user_id=222,
            name="Second",
            normalized_name="second",
            created_at=t0 + timedelta(minutes=1),
        ),
    ]
    select_mock = AsyncMock(side_effect=[[], stored, stored])
    monkeypatch.setattr(executors, "select_user_characters", select_mock)

    assert peek_cached_user_characters(user_id=222) is None

    empty = await get_user_characters(user_id=222)
    assert empty == []
    assert await get_user_characters(user_id=222) == []
    assert select_mock.await_count == 1

    peeked_empty = peek_cached_user_characters(user_id=222)
    assert peeked_empty == []

    # Bypassing cache reads directly from DB
    uncached = await get_user_characters(user_id=222, use_cache=False)
    assert [c.name for c in uncached] == ["First", "Second"]
    assert select_mock.await_count == 2

    # Clear cache, warm it, and verify list & item cloning protects cache integrity
    clear_user_characters_cache()
    cached_1 = await get_user_characters(user_id=222)
    cached_2 = await get_user_characters(user_id=222)
    assert cached_1 is not cached_2
    assert cached_1[0] is not cached_2[0]
    cached_1[0].name = "Mutated"
    cached_1.clear()

    peeked = peek_cached_user_characters(user_id=222)
    assert peeked is not None
    assert [c.name for c in peeked] == ["First", "Second"]
    assert select_mock.await_count == 3


async def test_get_user_character_by_name_normalizes_returns_match_and_validates_inputs(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    existing = UserCharacter(
        id=7,
        user_id=222,
        name="Dark Knight",
        normalized_name="dark knight",
        created_at=t0,
    )
    select_by_name_mock = AsyncMock(side_effect=[existing, None, None])
    monkeypatch.setattr(executors, "select_user_character_by_normalized_name", select_by_name_mock)

    matched = await get_user_character_by_name(name="  Dark\n\t Knight  ")
    assert matched is existing
    assert await_kwargs(select_by_name_mock)["normalized_name"] == "dark knight"

    missing = await get_user_character_by_name(name="Ghost")
    assert missing is None
    assert await_kwargs(select_by_name_mock)["normalized_name"] == "ghost"

    await get_user_character_by_name(name="Cafe\u0301 \u00df")
    assert await_kwargs(select_by_name_mock)["normalized_name"] == "caf\u00e9 ss"
    assert select_by_name_mock.await_count == 3

    for bad_name in ("", "   ", "\u200b", "\x00", "x" * (USER_CHARACTER_NAME_MAX_LENGTH + 1), 123, None):
        with pytest.raises(ValidationError):
            await get_user_character_by_name(name=bad_name)  # type: ignore[arg-type]
    assert select_by_name_mock.await_count == 3


async def test_get_user_characters_cache_scope_isolates_across_db_lifecycle_ids(monkeypatch: pytest.MonkeyPatch):
    lifecycle_id = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_db_lifecycle_id", lambda: lifecycle_id)

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    first_chars = [UserCharacter(id=1, user_id=222, name="Alpha", normalized_name="alpha", created_at=t0)]
    second_chars = [UserCharacter(id=2, user_id=222, name="Beta", normalized_name="beta", created_at=t0)]
    select_mock = AsyncMock(side_effect=[first_chars, second_chars])
    monkeypatch.setattr(executors, "select_user_characters", select_mock)

    loaded_1 = await get_user_characters(user_id=222)
    assert [c.name for c in loaded_1] == ["Alpha"]
    assert select_mock.await_count == 1

    lifecycle_id = 2
    loaded_2 = await get_user_characters(user_id=222)
    assert [c.name for c in loaded_2] == ["Beta"]
    assert select_mock.await_count == 2


async def test_create_user_character_normalizes_locks_and_invalidates_cache(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    call_order: list[str] = []

    async def _lock(**kwargs: object) -> None:
        call_order.append("lock")

    async def _select_by_name(**kwargs: object) -> UserCharacter | None:
        call_order.append("select_by_name")
        return None

    async def _select(**kwargs: object) -> list[UserCharacter]:
        call_order.append("select")
        return []

    created_row = UserCharacter(
        id=1,
        user_id=222,
        name="Dark Knight",
        normalized_name="dark knight",
        created_at=t0,
    )

    async def _insert(**kwargs: object) -> UserCharacter:
        call_order.append("insert")
        return created_row

    lock_mock = AsyncMock(side_effect=_lock)
    select_by_name_mock = AsyncMock(side_effect=_select_by_name)
    select_mock = AsyncMock(side_effect=_select)
    insert_mock = AsyncMock(side_effect=_insert)
    monkeypatch.setattr(executors, "lock_user_characters_for_update", lock_mock)
    monkeypatch.setattr(executors, "select_user_character_by_normalized_name", select_by_name_mock)
    monkeypatch.setattr(executors, "select_user_characters", select_mock)
    monkeypatch.setattr(executors, "insert_user_character_row", insert_mock)

    # Warm cache
    await get_user_characters(user_id=222)
    assert peek_cached_user_characters(user_id=222) == []
    call_order.clear()

    # Preserves display case, collapses whitespace, normalizes Unicode NFC, and builds casefolded key
    saved = await create_user_character(
        user_id=222,
        name="  Dark\n\t Knight  ",
        curr_time=t0,
    )
    assert saved is created_row
    assert call_order == ["lock", "select_by_name", "select", "insert"]
    assert await_kwargs(insert_mock) == {
        "session": await_kwargs(insert_mock)["session"],
        "user_id": 222,
        "name": "Dark Knight",
        "normalized_name": "dark knight",
        "curr_time": t0,
    }
    assert peek_cached_user_characters(user_id=222) is None

    # Combining accent NFD input normalizes to NFC and sharp-s casefolds properly
    nfd_name = "Cafe\u0301 \u00df"
    await create_user_character(user_id=222, name=nfd_name, curr_time=t0)
    assert await_kwargs(insert_mock)["name"] == "Caf\u00e9 \u00df"
    assert await_kwargs(insert_mock)["normalized_name"] == "caf\u00e9 ss"


async def test_create_user_character_enforces_uniqueness_and_capacity(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    existing_ten = [
        UserCharacter(
            id=idx + 1,
            user_id=222,
            name=f"Char {idx + 1}",
            normalized_name=f"char {idx + 1}",
            created_at=t0,
        )
        for idx in range(USER_MAX_CHARACTERS)
    ]

    monkeypatch.setattr(executors, "lock_user_characters_for_update", AsyncMock())
    monkeypatch.setattr(executors, "select_user_character_by_normalized_name", AsyncMock(return_value=existing_ten[0]))
    select_user_chars_mock = AsyncMock(return_value=existing_ten)
    monkeypatch.setattr(executors, "select_user_characters", select_user_chars_mock)
    insert_mock = AsyncMock()
    monkeypatch.setattr(executors, "insert_user_character_row", insert_mock)

    # Same-user duplicate check runs before capacity check at 10/10 and raises plain DuplicateRecordError
    with pytest.raises(DuplicateRecordError, match="already exists") as self_dup_exc:
        await create_user_character(user_id=222, name="  CHAR   1 ", curr_time=t0)
    assert type(self_dup_exc.value) is DuplicateRecordError
    insert_mock.assert_not_awaited()
    select_user_chars_mock.assert_not_awaited()

    # Cross-user duplicate raises UserCharacterAlreadyRegisteredError even at 10/10 capacity
    other_owner_char = UserCharacter(
        id=99,
        user_id=333,
        name="TakenHero",
        normalized_name="takenhero",
        created_at=t0,
    )
    monkeypatch.setattr(
        executors,
        "select_user_character_by_normalized_name",
        AsyncMock(return_value=other_owner_char),
    )
    with pytest.raises(UserCharacterAlreadyRegisteredError) as other_dup_exc:
        await create_user_character(user_id=222, name="takenhero", curr_time=t0)
    assert other_dup_exc.value.name == "takenhero"
    assert other_dup_exc.value.owner_user_id == 333
    insert_mock.assert_not_awaited()

    # Defense-in-depth self-duplicate check when select_user_character_by_normalized_name returns None
    monkeypatch.setattr(executors, "select_user_character_by_normalized_name", AsyncMock(return_value=None))
    with pytest.raises(DuplicateRecordError, match="already exists") as fallback_dup_exc:
        await create_user_character(user_id=222, name="  CHAR   1 ", curr_time=t0)
    assert type(fallback_dup_exc.value) is DuplicateRecordError
    insert_mock.assert_not_awaited()

    # Adding an 11th distinct character raises UserCharacterCapacityError
    with pytest.raises(UserCharacterCapacityError) as exc_info:
        await create_user_character(user_id=222, name="Char 11", curr_time=t0)
    assert exc_info.value.max_characters == USER_MAX_CHARACTERS
    assert exc_info.value.current_count == USER_MAX_CHARACTERS
    assert exc_info.value.requested_count == 1
    insert_mock.assert_not_awaited()

    # Concurrent DB unique violation translates to UserCharacterAlreadyRegisteredError with owner_user_id=None
    monkeypatch.setattr(executors, "select_user_characters", AsyncMock(return_value=[]))
    orig_unique = FakePGError(
        sqlstate="23505",
        constraint_name="uq_user_characters_normalized_name",
    )
    monkeypatch.setattr(
        executors,
        "insert_user_character_row",
        AsyncMock(side_effect=IntegrityError("stmt", {}, orig_unique)),
    )
    with pytest.raises(UserCharacterAlreadyRegisteredError) as race_exc:
        await create_user_character(user_id=222, name="Hero", curr_time=t0)
    assert race_exc.value.name == "Hero"
    assert race_exc.value.owner_user_id is None

    # Non-unique IntegrityError still propagates untouched
    orig_check = FakePGError(
        sqlstate="23514",
        constraint_name="ck_user_characters_name_nonempty",
    )
    monkeypatch.setattr(
        executors,
        "insert_user_character_row",
        AsyncMock(side_effect=IntegrityError("stmt", {}, orig_check)),
    )
    with pytest.raises(IntegrityError):
        await create_user_character(user_id=222, name="Hero", curr_time=t0)


async def test_create_user_character_invalidates_cache_on_failure_and_validates_inputs(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(executors, "select_user_characters", AsyncMock(return_value=[]))
    await get_user_characters(user_id=222)
    assert peek_cached_user_characters(user_id=222) is not None

    monkeypatch.setattr(executors, "lock_user_characters_for_update", AsyncMock())
    monkeypatch.setattr(executors, "select_user_character_by_normalized_name", AsyncMock(return_value=None))
    monkeypatch.setattr(executors, "insert_user_character_row", AsyncMock(side_effect=RuntimeError("db write failed")))
    with pytest.raises(RuntimeError, match="db write failed"):
        await create_user_character(user_id=222, name="Hero", curr_time=t0)
    assert peek_cached_user_characters(user_id=222) is None

    # Invalid names and user IDs rejected before DB calls
    for bad_name in ("", "   ", "\u200b", "\x00", "x" * (USER_CHARACTER_NAME_MAX_LENGTH + 1), 123, None):
        with pytest.raises(ValidationError):
            await create_user_character(user_id=222, name=bad_name, curr_time=t0)  # type: ignore[arg-type]

    for bad_user_id in (0, -1, True, "abc", None):
        with pytest.raises(ValidationError):
            await create_user_character(user_id=bad_user_id, name="Hero", curr_time=t0)  # type: ignore[arg-type]

    # Naive and non-UTC curr_time normalized to UTC
    saved = UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0)
    insert_mock = AsyncMock(return_value=saved)
    monkeypatch.setattr(executors, "insert_user_character_row", insert_mock)

    naive = datetime(2026, 12, 9, 12, 0, 0)
    pst = datetime(2026, 12, 9, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    await create_user_character(user_id=222, name="Hero", curr_time=naive)
    assert await_kwargs(insert_mock)["curr_time"] == t0
    assert await_kwargs(insert_mock)["curr_time"].tzinfo == UTC

    await create_user_character(user_id=222, name="Hero", curr_time=pst)
    assert await_kwargs(insert_mock)["curr_time"] == t0
    assert await_kwargs(insert_mock)["curr_time"].tzinfo == UTC

    with pytest.raises(ValidationError):
        await create_user_character(
            user_id=222,
            name="Hero",
            curr_time="2026-12-09T12:00:00Z",  # type: ignore[arg-type]
        )


async def test_delete_user_character_normalizes_invalidates_and_handles_missing(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    existing = UserCharacter(id=4, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=t0)
    monkeypatch.setattr(executors, "select_user_characters", AsyncMock(return_value=[existing]))
    delete_mock = AsyncMock(return_value=existing)
    monkeypatch.setattr(executors, "delete_user_character_row", delete_mock)

    await get_user_characters(user_id=222)
    assert peek_cached_user_characters(user_id=222) is not None

    deleted = await delete_user_character(user_id=222, name="  DARK   knight ")
    assert deleted is existing
    assert await_kwargs(delete_mock)["user_id"] == 222
    assert await_kwargs(delete_mock)["normalized_name"] == "dark knight"
    assert peek_cached_user_characters(user_id=222) is None

    delete_mock.return_value = None
    assert await delete_user_character(user_id=222, name="Missing") is None

    # Cache also invalidated if transaction raises
    await get_user_characters(user_id=222)
    assert peek_cached_user_characters(user_id=222) is not None
    monkeypatch.setattr(executors, "delete_user_character_row", AsyncMock(side_effect=RuntimeError("db delete failed")))
    with pytest.raises(RuntimeError, match="db delete failed"):
        await delete_user_character(user_id=222, name="Dark Knight")
    assert peek_cached_user_characters(user_id=222) is None

    for bad_name in ("", "   ", "x" * (USER_CHARACTER_NAME_MAX_LENGTH + 1), 123):
        with pytest.raises(ValidationError):
            await delete_user_character(user_id=222, name=bad_name)  # type: ignore[arg-type]


async def test_get_user_characters_records_cache_hit_and_miss_metrics(monkeypatch: pytest.MonkeyPatch):
    from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    monkeypatch.setattr(executors, "select_user_characters", AsyncMock(return_value=[]))
    await get_user_characters(user_id=222)
    await get_user_characters(user_id=222)

    await collector.flush_once()
    counters, _, _ = await_args(flush_mock)
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_USER_CHARACTERS_MISS)] == (1, MetricUserType.SYSTEM)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_USER_CHARACTERS_HIT)] == (1, MetricUserType.SYSTEM)


async def test_get_first_user_characters_validation_and_execution(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected = {
        222: UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
    }
    select_mock = AsyncMock(return_value=expected)
    monkeypatch.setattr(executors, "select_first_user_characters", select_mock)

    assert await get_first_user_characters(user_ids=[]) == {}
    select_mock.assert_not_awaited()

    result = await get_first_user_characters(user_ids=[333, 222, 222, 333])
    assert result == expected
    assert select_mock.await_count == 1
    assert await_kwargs(select_mock)["user_ids"] == [333, 222]

    for bad_input in ([0], [-1], [True], ["abc"], "222"):
        with pytest.raises(ValidationError):
            await get_first_user_characters(user_ids=bad_input)  # type: ignore[arg-type]
    assert select_mock.await_count == 1


def test_user_characters_cache_ttl_configuration():
    assert user_characters_cache.USER_CHARACTERS_CACHE_TTL_SECONDS == 21_600
    assert (
        user_characters_cache._user_characters_cache._cache.ttl
        == user_characters_cache.USER_CHARACTERS_CACHE_TTL_SECONDS
    )


async def test_get_all_user_characters_reads_all_rows(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    expected = [
        UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
        UserCharacter(id=2, user_id=333, name="Bishop", normalized_name="bishop", created_at=t0),
    ]
    select_mock = AsyncMock(return_value=expected)
    monkeypatch.setattr(executors, "select_all_user_characters", select_mock)

    result = await get_all_user_characters()
    assert result == expected
    assert select_mock.await_count == 1


async def test_get_all_registered_character_user_ids_reads_distinct_ids(monkeypatch: pytest.MonkeyPatch):
    select_mock = AsyncMock(return_value={222, 333})
    monkeypatch.setattr(executors, "select_all_registered_character_user_ids", select_mock)

    result = await get_all_registered_character_user_ids()
    assert result == {222, 333}
    assert select_mock.await_count == 1
