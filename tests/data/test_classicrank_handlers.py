import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from data import client
from data.classicrank import executors
from data.classicrank.cache import clear_classicrank_character_cache, peek_cached_classicrank_character
from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankDailyHistoryRecord,
    DailyLevelupPostRecord,
)
from data.classicrank.mutations import (
    create_classicrank_daily_histories,
    create_classicrank_daily_history,
    create_daily_levelup_post,
    delete_classicrank_character,
    delete_classicrank_characters,
    upsert_classicrank_character,
    upsert_classicrank_characters,
    upsert_classicrank_daily_history,
)
from data.classicrank.queries import (
    get_classicrank_character,
    get_classicrank_characters,
    get_classicrank_daily_history_for_day,
    get_classicrank_daily_history_in_range,
    get_daily_levelup_post_server_ids,
    get_latest_prior_classicrank_history,
)
from data.classicrank.types import ClassicRankCharacter
from tests.data.helpers import await_args, await_kwargs


@pytest.fixture(autouse=True)
def _clean_classicrank_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_classicrank_character_cache()
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(client, "get_transaction", _fake_session_ctx)
    yield
    clear_classicrank_character_cache()


def _make_record(
    *,
    name: str = "Asianeu",
    normalized_name: str = "asianeu",
    world: str = "windia",
    level: int = 94,
    fame: int = 220,
    fetched_at: datetime | None = None,
) -> ClassicRankCharacterRecord:
    ts = fetched_at or datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    return ClassicRankCharacterRecord(
        world=world,
        normalized_name=normalized_name,
        name=name,
        display_name=name,
        level=level,
        job="Hunter",
        job_tier=2,
        job_tier_label="2nd Job",
        family="Bowman",
        fame=fame,
        overall_rank=1,
        job_rank=1,
        fame_rank=295,
        photo_url=f"https://classicrank.com/api/avatar/{world}/{name}",
        verified=True,
        last_checked=ts,
        level_updated=ts,
        profile_url=f"https://classicrank.com/user/{world}/{name}",
        source_as_of=ts,
        fetched_at=ts,
        created_at=ts,
        updated_at=ts,
    )


async def test_get_classicrank_character_caching_cloning_and_generation_scoping(monkeypatch: pytest.MonkeyPatch):
    stored = _make_record(name="Asianeu", normalized_name="asianeu")
    select_mock = AsyncMock(side_effect=[None, stored, stored])
    monkeypatch.setattr(executors, "select_classicrank_character", select_mock)

    assert peek_cached_classicrank_character(world="windia", normalized_name="asianeu") == (False, None)

    assert await get_classicrank_character(name="  ASIANEU  ") is None
    assert await get_classicrank_character(name="asianeu") is None
    assert select_mock.await_count == 1
    assert peek_cached_classicrank_character(world="windia", normalized_name="asianeu") == (True, None)

    # Bypassing cache reads directly from DB without poisoning L1
    uncached = await get_classicrank_character(name="Asianeu", use_cache=False)
    assert uncached is stored
    assert select_mock.await_count == 2

    # Warm L1 and verify cloning isolates callers from cached state
    clear_classicrank_character_cache()
    c1 = await get_classicrank_character(name="Asianeu")
    c2 = await get_classicrank_character(name="asianeu")
    assert c1 is not None and c2 is not None
    assert c1 is not c2
    c1.level = 1

    found, peeked = peek_cached_classicrank_character(world="windia", normalized_name="asianeu")
    assert found is True
    assert peeked is not None and peeked.level == 94

    # DB lifecycle ID changes isolate cache scopes
    lifecycle_id = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_db_lifecycle_id", lambda: lifecycle_id)
    select_gen = AsyncMock(
        side_effect=[
            _make_record(name="Hero", normalized_name="hero", level=50),
            _make_record(name="Hero", normalized_name="hero", level=60),
        ]
    )
    monkeypatch.setattr(executors, "select_classicrank_character", select_gen)
    r1 = await get_classicrank_character(name="Hero")
    assert r1 is not None and r1.level == 50
    lifecycle_id = 2
    r2 = await get_classicrank_character(name="Hero")
    assert r2 is not None and r2.level == 60
    assert select_gen.await_count == 2


async def test_get_classicrank_characters_batch_partial_cache_hit(monkeypatch: pytest.MonkeyPatch):
    assert await get_classicrank_characters(names=[]) == []

    alpha = _make_record(name="Alpha", normalized_name="alpha", level=50)
    beta = _make_record(name="Beta", normalized_name="beta", level=60)
    select_one = AsyncMock(return_value=alpha)
    select_batch = AsyncMock(return_value=[beta])
    monkeypatch.setattr(executors, "select_classicrank_character", select_one)
    monkeypatch.setattr(executors, "select_classicrank_characters", select_batch)

    # Warm alpha in L1
    assert (await get_classicrank_character(name="Alpha")) is not None

    # Query alpha (L1 hit), beta (DB hit), missing (DB miss -> cached as None)
    loaded = await get_classicrank_characters(names=["beta", "Alpha", "Missing", "alpha"])
    assert [row.normalized_name for row in loaded] == ["alpha", "beta"]
    assert select_batch.await_count == 1
    assert await_kwargs(select_batch)["normalized_names"] == ["beta", "missing"]

    # Second call hits L1 for all three (including negative DB hit for missing) -> 0 DB calls
    loaded_again = await get_classicrank_characters(names=["alpha", "beta", "missing"])
    assert [row.normalized_name for row in loaded_again] == ["alpha", "beta"]
    assert select_batch.await_count == 1


async def test_upsert_classicrank_character_and_batch_write_through_and_invalidation(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    pst = datetime(2026, 12, 9, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))

    saved = _make_record(name="Asianeu", normalized_name="asianeu", fame=-10, fetched_at=t0)
    upsert_one = AsyncMock(return_value=saved)
    monkeypatch.setattr(executors, "upsert_classicrank_character_row", upsert_one)

    res = await upsert_classicrank_character(
        character=ClassicRankCharacter(
            world="  WINDIA  ",
            name="  Asianeu ",
            display_name="Asianeu",
            level=94,
            fame=-10,
            photo_url="https://classicrank.com/api/avatar/windia/Asianeu",
        ),
        curr_time=pst,
        source_as_of=pst,
    )
    assert res.fame == -10
    assert await_kwargs(upsert_one)["curr_time"] == t0
    assert await_kwargs(upsert_one)["source_as_of"] == t0
    found, peeked = peek_cached_classicrank_character(world="windia", normalized_name="asianeu")
    assert found is True
    assert peeked is not None and peeked is not res and peeked.fame == -10

    # Failure invalidates L1 entry
    monkeypatch.setattr(executors, "upsert_classicrank_character_row", AsyncMock(side_effect=RuntimeError("db down")))
    with pytest.raises(RuntimeError, match="db down"):
        await upsert_classicrank_character(
            character=ClassicRankCharacter(
                world="windia",
                name="Asianeu",
                display_name="Asianeu",
                level=95,
                fame=0,
            ),
            curr_time=t0,
        )
    assert peek_cached_classicrank_character(world="windia", normalized_name="asianeu") == (False, None)

    # Batch upsert deduplicates keeping last occurrence
    assert await upsert_classicrank_characters(characters=[], curr_time=t0) == []
    saved_batch = [_make_record(name="Alpha", normalized_name="alpha", level=77, fetched_at=t0)]
    upsert_batch = AsyncMock(return_value=saved_batch)
    monkeypatch.setattr(executors, "upsert_classicrank_character_rows", upsert_batch)

    batch_res = await upsert_classicrank_characters(
        characters=[
            ClassicRankCharacter(world="windia", name="Alpha", display_name="Alpha", level=70, fame=1),
            ClassicRankCharacter(world="windia", name="alpha", display_name="Alpha", level=77, fame=2),
        ],
        curr_time=t0,
        source_as_of=t0,
    )
    assert len(batch_res) == 1
    assert len(await_kwargs(upsert_batch)["characters"]) == 1
    assert await_kwargs(upsert_batch)["characters"][0].level == 77
    assert await_kwargs(upsert_batch)["source_as_of"] == t0
    assert peek_cached_classicrank_character(world="windia", normalized_name="alpha")[0] is True


async def test_classicrank_data_validators_and_metrics(monkeypatch: pytest.MonkeyPatch):
    from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    with pytest.raises(ValidationError):
        await get_classicrank_character(name="", world="windia")
    with pytest.raises(ValidationError):
        await get_classicrank_character(name="Asianeu", world="Bad World!")
    with pytest.raises(ValidationError):
        await upsert_classicrank_character(
            character=ClassicRankCharacter(
                world="windia",
                name="Asianeu",
                display_name="Asianeu",
                level=-1,
                fame=0,
            ),
            curr_time=t0,
        )
    with pytest.raises(ValidationError):
        await upsert_classicrank_character(
            character=ClassicRankCharacter(
                world="windia",
                name="Asianeu",
                display_name="Asianeu",
                level=10,
                fame=0,
                photo_url="ftp://bad.example/a.png",
            ),
            curr_time=t0,
        )

    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    monkeypatch.setattr(executors, "select_classicrank_character", AsyncMock(return_value=None))
    await get_classicrank_character(name="Missing")
    await get_classicrank_character(name="Missing")

    await collector.flush_once()
    counters, _, _ = await_args(flush_mock)
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_CLASSICRANK_HIT)] == (1, MetricUserType.SYSTEM)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_CLASSICRANK_MISS)] == (1, MetricUserType.SYSTEM)

    # Strict bool validation rejects non-bool values
    invalid_verified: Any = 1
    with pytest.raises(ValidationError):
        await upsert_classicrank_character(
            character=ClassicRankCharacter(
                world="windia",
                name="Asianeu",
                display_name="Asianeu",
                level=10,
                fame=0,
                verified=invalid_verified,
            ),
            curr_time=t0,
        )

    # guild_name trims whitespace, normalizes blanks to None, and enforces max length.
    from data.classicrank.constants import CLASSICRANK_TEXT_FIELD_MAX_LENGTH
    from data.classicrank.validators import ValidatedClassicRankCharacterUpsert

    trimmed_guild = ValidatedClassicRankCharacterUpsert.from_character(
        item=ClassicRankCharacter(
            world="windia",
            name="Asianeu",
            display_name="Asianeu",
            level=10,
            fame=0,
            guild_name="  Hive  ",
        )
    )
    assert trimmed_guild.guild_name == "Hive"

    blank_guild = ValidatedClassicRankCharacterUpsert.from_character(
        item=ClassicRankCharacter(
            world="windia",
            name="Asianeu",
            display_name="Asianeu",
            level=10,
            fame=0,
            guild_name="   ",
        )
    )
    assert blank_guild.guild_name is None

    with pytest.raises(ValidationError):
        ValidatedClassicRankCharacterUpsert.from_character(
            item=ClassicRankCharacter(
                world="windia",
                name="Asianeu",
                display_name="Asianeu",
                level=10,
                fame=0,
                guild_name="G" * (CLASSICRANK_TEXT_FIELD_MAX_LENGTH + 1),
            )
        )


async def test_classicrank_batch_read_coalescing_and_concurrent_upsert_wins(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    started = asyncio.Event()
    release = asyncio.Event()
    stale_row = _make_record(name="Alpha", normalized_name="alpha", level=50, fetched_at=t0)
    fresh_row = _make_record(name="Alpha", normalized_name="alpha", level=99, fetched_at=t0 + timedelta(seconds=5))

    async def _slow_select_batch(*, session, world: str, normalized_names):
        started.set()
        await release.wait()
        return [stale_row]

    select_batch_mock = AsyncMock(side_effect=_slow_select_batch)
    monkeypatch.setattr(executors, "select_classicrank_characters", select_batch_mock)
    monkeypatch.setattr(executors, "upsert_classicrank_character_row", AsyncMock(return_value=fresh_row))

    batch_task = asyncio.create_task(get_classicrank_characters(names=["Alpha"]))
    await started.wait()

    # Coalesce a concurrent single read onto the in-flight batch load
    single_task = asyncio.create_task(get_classicrank_character(name="alpha"))
    await asyncio.sleep(0)

    # Concurrent upsert completes while batch read is still in flight; newer upsert must win in L1
    await upsert_classicrank_character(
        character=ClassicRankCharacter(
            world="windia",
            name="Alpha",
            display_name="Alpha",
            level=99,
            fame=220,
        ),
        curr_time=t0 + timedelta(seconds=5),
    )

    release.set()
    batch_rows = await batch_task
    single_row = await single_task
    assert [row.level for row in batch_rows] == [50]
    assert single_row is not None and single_row.level == 50
    assert select_batch_mock.await_count == 1

    found, peeked = peek_cached_classicrank_character(world="windia", normalized_name="alpha")
    assert found is True
    assert peeked is not None and peeked.level == 99


async def test_classicrank_inflight_upsert_across_generation_change_does_not_pollute_new_scope(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    lifecycle_id = 1
    monkeypatch.setattr(client, "is_client_initialized", lambda: True)
    monkeypatch.setattr(client, "get_db_lifecycle_id", lambda: lifecycle_id)

    started = asyncio.Event()
    release = asyncio.Event()
    old_row = _make_record(name="Hero", normalized_name="hero", level=50, fetched_at=t0)

    async def _slow_upsert(*, session, character, curr_time: datetime, source_as_of: datetime | None = None):
        started.set()
        await release.wait()
        return old_row

    monkeypatch.setattr(executors, "upsert_classicrank_character_row", AsyncMock(side_effect=_slow_upsert))

    task = asyncio.create_task(
        upsert_classicrank_character(
            character=ClassicRankCharacter(
                world="windia",
                name="Hero",
                display_name="Hero",
                level=50,
                fame=10,
            ),
            curr_time=t0,
        )
    )
    await started.wait()

    # Simulate DB client re-init advancing db_lifecycle_id while upsert is in flight
    lifecycle_id = 2
    release.set()
    await task
    assert peek_cached_classicrank_character(world="windia", normalized_name="hero") == (False, None)


async def test_delete_classicrank_character_invalidates_cache_and_validates_inputs(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stored = _make_record(name="Asianeu", normalized_name="asianeu", fetched_at=t0)

    # Warm L1 cache
    monkeypatch.setattr(executors, "select_classicrank_character", AsyncMock(return_value=stored))
    assert await get_classicrank_character(name="Asianeu") is not None
    assert peek_cached_classicrank_character(world="windia", normalized_name="asianeu")[0] is True

    # Delete returns deleted record and invalidates L1
    delete_mock = AsyncMock(return_value=stored)
    monkeypatch.setattr(executors, "delete_classicrank_character_row", delete_mock)
    deleted = await delete_classicrank_character(name="  ASIANEU  ", world="  WINDIA ")
    assert deleted is stored
    assert await_kwargs(delete_mock)["world"] == "windia"
    assert await_kwargs(delete_mock)["normalized_name"] == "asianeu"
    assert peek_cached_classicrank_character(world="windia", normalized_name="asianeu") == (False, None)

    # Missing row returns None cleanly
    monkeypatch.setattr(executors, "delete_classicrank_character_row", AsyncMock(return_value=None))
    assert await delete_classicrank_character(name="Missing") is None

    # DB failure still invalidates L1
    monkeypatch.setattr(executors, "select_classicrank_character", AsyncMock(return_value=stored))
    assert await get_classicrank_character(name="Asianeu") is not None
    monkeypatch.setattr(
        executors,
        "delete_classicrank_character_row",
        AsyncMock(side_effect=RuntimeError("db error")),
    )
    with pytest.raises(RuntimeError, match="db error"):
        await delete_classicrank_character(name="Asianeu")
    assert peek_cached_classicrank_character(world="windia", normalized_name="asianeu") == (False, None)

    # Input validation
    with pytest.raises(ValidationError):
        await delete_classicrank_character(name="")
    with pytest.raises(ValidationError):
        await delete_classicrank_character(name="Asianeu", world="bad world!")


async def test_classicrank_inflight_upsert_across_cache_clear_does_not_repopulate_l1(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    single_started = asyncio.Event()
    single_release = asyncio.Event()
    single_row = _make_record(name="SingleClear", normalized_name="singleclear", level=50, fetched_at=t0)

    async def _slow_single_upsert(*, session, character, curr_time: datetime, source_as_of: datetime | None = None):
        single_started.set()
        await single_release.wait()
        return single_row

    monkeypatch.setattr(executors, "upsert_classicrank_character_row", AsyncMock(side_effect=_slow_single_upsert))
    single_task = asyncio.create_task(
        upsert_classicrank_character(
            character=ClassicRankCharacter(
                world="windia",
                name="SingleClear",
                display_name="SingleClear",
                level=50,
                fame=10,
            ),
            curr_time=t0,
        )
    )
    await single_started.wait()
    clear_classicrank_character_cache()
    single_release.set()
    saved_single = await single_task
    assert saved_single.name == "SingleClear"
    assert peek_cached_classicrank_character(world="windia", normalized_name="singleclear") == (False, None)

    batch_started = asyncio.Event()
    batch_release = asyncio.Event()
    batch_row = _make_record(name="BatchClear", normalized_name="batchclear", level=70, fetched_at=t0)

    async def _slow_batch_upsert(*, session, characters, curr_time: datetime, source_as_of: datetime | None = None):
        batch_started.set()
        await batch_release.wait()
        return [batch_row]

    monkeypatch.setattr(executors, "upsert_classicrank_character_rows", AsyncMock(side_effect=_slow_batch_upsert))
    batch_task = asyncio.create_task(
        upsert_classicrank_characters(
            characters=[
                ClassicRankCharacter(
                    world="windia",
                    name="BatchClear",
                    display_name="BatchClear",
                    level=70,
                    fame=20,
                )
            ],
            curr_time=t0,
        )
    )
    await batch_started.wait()
    clear_classicrank_character_cache()
    batch_release.set()
    saved_batch = await batch_task
    assert [row.name for row in saved_batch] == ["BatchClear"]
    assert peek_cached_classicrank_character(world="windia", normalized_name="batchclear") == (False, None)


async def test_delete_classicrank_characters_bulk_invalidates_l1_and_handles_empty(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    assert await delete_classicrank_characters(names=[]) == 0

    alpha = _make_record(name="Alpha", normalized_name="alpha", fetched_at=t0)
    beta = _make_record(name="Beta", normalized_name="beta", fetched_at=t0)
    monkeypatch.setattr(executors, "select_classicrank_characters", AsyncMock(return_value=[alpha, beta]))
    assert len(await get_classicrank_characters(names=["Alpha", "Beta"])) == 2
    assert peek_cached_classicrank_character(world="windia", normalized_name="alpha")[0] is True
    assert peek_cached_classicrank_character(world="windia", normalized_name="beta")[0] is True

    delete_rows_spy = AsyncMock(return_value=2)
    monkeypatch.setattr(executors, "delete_classicrank_character_rows", delete_rows_spy)
    deleted = await delete_classicrank_characters(names=["  ALPHA ", "beta", "alpha"], world="  WINDIA ")
    assert deleted == 2
    assert await_kwargs(delete_rows_spy)["world"] == "windia"
    assert await_kwargs(delete_rows_spy)["normalized_names"] == ["alpha", "beta"]
    assert peek_cached_classicrank_character(world="windia", normalized_name="alpha") == (False, None)
    assert peek_cached_classicrank_character(world="windia", normalized_name="beta") == (False, None)


async def test_daily_history_queries_validate_and_normalize_inputs(monkeypatch: pytest.MonkeyPatch):
    today = date(2026, 12, 15)
    t0 = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    day_row = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="asianeu",
        utc_day=today,
        level=95,
        fame=220,
        overall_rank=1,
        recorded_at=t0,
    )
    prior_row = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="asianeu",
        utc_day=date(2026, 12, 13),
        level=94,
        fame=219,
        overall_rank=2,
        recorded_at=t0 - timedelta(days=2),
    )

    for_day_mock = AsyncMock(return_value={"asianeu": day_row})
    prior_mock = AsyncMock(return_value={"asianeu": prior_row})
    range_mock = AsyncMock(return_value={"asianeu": [prior_row]})
    posted_mock = AsyncMock(return_value={111, 222})
    monkeypatch.setattr(executors, "select_classicrank_daily_history_for_day", for_day_mock)
    monkeypatch.setattr(executors, "select_latest_prior_classicrank_history", prior_mock)
    monkeypatch.setattr(executors, "select_classicrank_daily_history_in_range", range_mock)
    monkeypatch.setattr(executors, "select_daily_levelup_post_server_ids", posted_mock)

    # Empty name lists short-circuit without touching executors.
    assert await get_classicrank_daily_history_for_day(normalized_names=[], utc_day=today) == {}
    assert await get_latest_prior_classicrank_history(normalized_names=[], before_day=today) == {}
    assert (
        await get_classicrank_daily_history_in_range(
            normalized_names=[],
            start_day=date(2026, 12, 1),
            end_day=date(2026, 12, 13),
        )
        == {}
    )
    for_day_mock.assert_not_awaited()
    prior_mock.assert_not_awaited()
    range_mock.assert_not_awaited()

    res_day = await get_classicrank_daily_history_for_day(
        normalized_names=["  Asianeu ", "ASIANEU", "beta"],
        utc_day=today,
        world="  WINDIA ",
    )
    assert res_day == {"asianeu": day_row}
    assert await_kwargs(for_day_mock)["world"] == "windia"
    assert await_kwargs(for_day_mock)["normalized_names"] == ["asianeu", "beta"]
    assert await_kwargs(for_day_mock)["utc_day"] == today

    res_prior = await get_latest_prior_classicrank_history(
        normalized_names=["Asianeu", "asianeu"],
        before_day=today,
    )
    assert res_prior == {"asianeu": prior_row}
    assert await_kwargs(prior_mock)["world"] == "windia"
    assert await_kwargs(prior_mock)["normalized_names"] == ["asianeu"]
    assert await_kwargs(prior_mock)["before_day"] == today

    res_range = await get_classicrank_daily_history_in_range(
        normalized_names=["  Asianeu ", "ASIANEU"],
        start_day=date(2026, 12, 1),
        end_day=date(2026, 12, 13),
        world="  WINDIA ",
    )
    assert res_range == {"asianeu": [prior_row]}
    assert await_kwargs(range_mock)["world"] == "windia"
    assert await_kwargs(range_mock)["normalized_names"] == ["asianeu"]
    assert await_kwargs(range_mock)["start_day"] == date(2026, 12, 1)
    assert await_kwargs(range_mock)["end_day"] == date(2026, 12, 13)

    res_posted = await get_daily_levelup_post_server_ids(utc_day=today)
    assert res_posted == {111, 222}
    assert await_kwargs(posted_mock)["utc_day"] == today

    # PlainDate rejects datetime instances so callers cannot confuse dates with timestamps.
    invalid_day: Any = t0
    invalid_names: Any = "asianeu"
    with pytest.raises(ValidationError):
        await get_classicrank_daily_history_for_day(normalized_names=["asianeu"], utc_day=invalid_day)
    with pytest.raises(ValidationError):
        await get_latest_prior_classicrank_history(normalized_names=["asianeu"], before_day=invalid_day)
    with pytest.raises(ValidationError):
        await get_classicrank_daily_history_in_range(
            normalized_names=["asianeu"],
            start_day=invalid_day,
            end_day=today,
        )
    with pytest.raises(ValidationError):
        await get_classicrank_daily_history_in_range(
            normalized_names=["asianeu"],
            start_day=today,
            end_day=date(2026, 12, 14),
        )
    with pytest.raises(ValidationError):
        await get_classicrank_daily_history_in_range(
            normalized_names=invalid_names,
            start_day=date(2026, 12, 1),
            end_day=today,
        )
    with pytest.raises(ValidationError):
        await get_daily_levelup_post_server_ids(utc_day=invalid_day)
    with pytest.raises(ValidationError):
        await get_classicrank_daily_history_for_day(normalized_names=invalid_names, utc_day=today)
    with pytest.raises(ValidationError):
        await get_classicrank_daily_history_for_day(normalized_names=["   "], utc_day=today)


async def test_daily_history_and_post_mutations_validate_dedupe_and_normalize_tz(monkeypatch: pytest.MonkeyPatch):
    today = date(2026, 12, 15)
    eastern = timezone(timedelta(hours=-5))
    recorded_local = datetime(2026, 12, 14, 19, 0, 5, tzinfo=eastern)
    recorded_utc = recorded_local.astimezone(UTC)

    upsert_mock = AsyncMock(return_value=[])
    create_batch_mock = AsyncMock(return_value=[])
    seed_mock = AsyncMock(return_value=None)
    post_mock = AsyncMock()
    monkeypatch.setattr(executors, "upsert_classicrank_daily_history_rows", upsert_mock)
    monkeypatch.setattr(executors, "insert_classicrank_daily_history_rows", create_batch_mock)
    monkeypatch.setattr(executors, "insert_classicrank_daily_history_row", seed_mock)
    monkeypatch.setattr(executors, "insert_daily_levelup_post_row", post_mock)

    # Empty snapshots list returns without starting a transaction.
    assert await upsert_classicrank_daily_history(snapshots=[], utc_day=today, recorded_at=recorded_local) == []
    upsert_mock.assert_not_awaited()
    assert await create_classicrank_daily_histories(snapshots=[], utc_day=today, recorded_at=recorded_local) == []
    create_batch_mock.assert_not_awaited()

    first_char = ClassicRankCharacter(world="WINDIA", name="Alpha", display_name="Alpha", level=50, fame=10)
    newer_char = ClassicRankCharacter(world="windia", name="  alpha ", display_name="Alpha", level=51, fame=11)
    saved_history = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="alpha",
        utc_day=today,
        level=51,
        fame=11,
        overall_rank=None,
        recorded_at=recorded_utc,
    )
    upsert_mock.return_value = [saved_history]

    result = await upsert_classicrank_daily_history(
        snapshots=[first_char, newer_char],
        utc_day=today,
        recorded_at=recorded_local,
    )
    assert result == [saved_history]
    assert len(await_kwargs(upsert_mock)["snapshots"]) == 1
    assert await_kwargs(upsert_mock)["snapshots"][0].level == 51
    assert await_kwargs(upsert_mock)["utc_day"] == today
    assert await_kwargs(upsert_mock)["recorded_at"] == recorded_utc

    first_saved_history = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="alpha",
        utc_day=today,
        level=50,
        fame=10,
        overall_rank=None,
        recorded_at=recorded_utc,
    )
    create_batch_mock.return_value = [first_saved_history]
    created_batch = await create_classicrank_daily_histories(
        snapshots=[first_char, newer_char],
        utc_day=today,
        recorded_at=recorded_local,
    )
    assert created_batch == [first_saved_history]
    assert len(await_kwargs(create_batch_mock)["snapshots"]) == 1
    assert await_kwargs(create_batch_mock)["snapshots"][0].level == 50
    assert await_kwargs(create_batch_mock)["utc_day"] == today
    assert await_kwargs(create_batch_mock)["recorded_at"] == recorded_utc

    seed_mock.return_value = saved_history
    seeded = await create_classicrank_daily_history(snapshot=newer_char, utc_day=today, recorded_at=recorded_local)
    assert seeded is saved_history
    assert await_kwargs(seed_mock)["snapshot"].normalized_name == "alpha"
    assert await_kwargs(seed_mock)["recorded_at"] == recorded_utc

    post_row = DailyLevelupPostRecord(server_id=111, utc_day=today, levelup_count=3, posted_at=recorded_utc)
    post_mock.return_value = post_row
    posted = await create_daily_levelup_post(
        server_id=111,
        utc_day=today,
        levelup_count=3,
        posted_at=recorded_local,
    )
    assert posted is post_row
    post_kwargs = await_kwargs(post_mock)
    assert post_kwargs == {
        "session": post_kwargs["session"],
        "server_id": 111,
        "utc_day": today,
        "levelup_count": 3,
        "posted_at": recorded_utc,
    }

    invalid_utc_day: Any = recorded_utc
    with pytest.raises(ValidationError):
        await upsert_classicrank_daily_history(
            snapshots=[newer_char], utc_day=invalid_utc_day, recorded_at=recorded_utc
        )
    with pytest.raises(ValidationError):
        await create_classicrank_daily_histories(
            snapshots=[newer_char], utc_day=invalid_utc_day, recorded_at=recorded_utc
        )
    with pytest.raises(ValidationError):
        await create_daily_levelup_post(server_id=0, utc_day=today, levelup_count=1, posted_at=recorded_utc)
    with pytest.raises(ValidationError):
        await create_daily_levelup_post(server_id=111, utc_day=today, levelup_count=-1, posted_at=recorded_utc)


async def test_classicrank_guild_handlers_and_validation(monkeypatch: pytest.MonkeyPatch):
    from sqlalchemy.exc import NoResultFound

    from data.classicrank.constants import ClassicRankGuildSnapshotKind
    from data.classicrank.models import (
        ClassicRankGuildRecord,
        ClassicRankGuildRosterSnapshotRecord,
    )
    from data.classicrank.mutations import (
        record_classicrank_guild_daily_snapshot,
        upsert_classicrank_guild,
    )
    from data.classicrank.queries import (
        get_classicrank_guild,
        get_classicrank_guild_daily_snapshots_for_day,
        get_classicrank_guild_roster_snapshots_by_ids,
        get_latest_prior_classicrank_guild_daily_snapshots,
    )
    from data.classicrank.types import (
        ClassicRankGuild,
        ClassicRankGuildPower,
        ClassicRankGuildRosterMember,
    )

    t0 = datetime(2026, 12, 22, 0, 5, 0, tzinfo=UTC)
    today = date(2026, 12, 22)
    guild = ClassicRankGuild(
        world="windia",
        name="ChaneI",
        display_name="Chanel",
        members=1,
        guild_power=ClassicRankGuildPower(score=41.27, rank=415),
        roster=(ClassicRankGuildRosterMember(name="Lumi", world="windia", level=54),),
    )
    guild_row = ClassicRankGuildRecord(world="windia", normalized_name="chanei", name="ChaneI", members=1)
    snap_row = ClassicRankGuildRosterSnapshotRecord(
        id=1,
        world="windia",
        normalized_guild_name="chanei",
        snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
        utc_day=today,
        captured_at=t0,
        member_count=1,
        member_names=["Lumi"],
    )

    monkeypatch.setattr(executors, "select_classicrank_guild", AsyncMock(return_value=guild_row))
    monkeypatch.setattr(
        executors,
        "select_classicrank_guild_daily_snapshots_for_day",
        AsyncMock(return_value={"chanei": snap_row}),
    )
    monkeypatch.setattr(
        executors,
        "select_latest_prior_classicrank_guild_daily_snapshots",
        AsyncMock(return_value={"chanei": snap_row}),
    )
    monkeypatch.setattr(
        executors,
        "select_classicrank_guild_roster_snapshots_by_ids",
        AsyncMock(return_value={1: snap_row}),
    )
    monkeypatch.setattr(executors, "upsert_classicrank_guild_row", AsyncMock(return_value=guild_row))
    monkeypatch.setattr(executors, "replace_classicrank_guild_roster_members", AsyncMock())
    monkeypatch.setattr(executors, "insert_classicrank_guild_roster_snapshot_row", AsyncMock(return_value=snap_row))

    assert await get_classicrank_guild(name="  chanei  ", include_roster=True) is guild_row
    assert await get_classicrank_guild_daily_snapshots_for_day(normalized_guild_names=[], utc_day=today) == {}
    assert await get_classicrank_guild_daily_snapshots_for_day(
        normalized_guild_names=["ChaneI"],
        utc_day=today,
    ) == {"chanei": snap_row}
    assert await get_latest_prior_classicrank_guild_daily_snapshots(normalized_guild_names=[], before_day=today) == {}
    assert await get_latest_prior_classicrank_guild_daily_snapshots(
        normalized_guild_names=["ChaneI"],
        before_day=today,
    ) == {"chanei": snap_row}
    assert await get_classicrank_guild_roster_snapshots_by_ids(snapshot_ids=[]) == {}
    assert await get_classicrank_guild_roster_snapshots_by_ids(snapshot_ids=[1, 1]) == {1: snap_row}

    assert await upsert_classicrank_guild(guild=guild, curr_time=t0) is guild_row
    assert await record_classicrank_guild_daily_snapshot(guild=guild, utc_day=today, curr_time=t0) is snap_row

    # Reload missing after guild upsert raises NoResultFound.
    monkeypatch.setattr(executors, "select_classicrank_guild", AsyncMock(return_value=None))
    with pytest.raises(NoResultFound, match="ClassicRankGuildRecord missing after upsert"):
        await upsert_classicrank_guild(guild=guild, curr_time=t0)

    # Validation checks: roster world mismatch, non-finite float, invalid URL, bad snapshot IDs.
    with pytest.raises(ValidationError, match="world"):
        await upsert_classicrank_guild(
            guild=ClassicRankGuild(
                world="windia",
                name="ChaneI",
                roster=(ClassicRankGuildRosterMember(name="Lumi", world="zenith"),),
            ),
            curr_time=t0,
        )
    with pytest.raises(ValidationError):
        await upsert_classicrank_guild(
            guild=ClassicRankGuild(
                world="windia",
                name="ChaneI",
                guild_power=ClassicRankGuildPower(score=float("nan")),
            ),
            curr_time=t0,
        )
    with pytest.raises(ValidationError):
        await upsert_classicrank_guild(
            guild=ClassicRankGuild(world="windia", name="ChaneI", url="javascript:alert(1)"),
            curr_time=t0,
        )
    with pytest.raises(ValidationError):
        await get_classicrank_guild_roster_snapshots_by_ids(snapshot_ids=[0])

    # Dict inputs are rejected on iterable fields, overflowing ints raise ValidationError, and invisible
    # optional display names clear to None.
    with pytest.raises(ValidationError, match="normalized_guild_names must be an iterable"):
        await get_classicrank_guild_daily_snapshots_for_day(
            normalized_guild_names={"chanei": 1},  # type: ignore[arg-type]
            utc_day=today,
        )
    with pytest.raises(ValidationError, match="snapshot_ids must be an iterable"):
        await get_classicrank_guild_roster_snapshots_by_ids(snapshot_ids={1: "a"})  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="guild_masters must be an iterable"):
        await upsert_classicrank_guild(
            guild=ClassicRankGuild(world="windia", name="ChaneI", guild_masters={"Leader": 1}),  # type: ignore[arg-type]
            curr_time=t0,
        )
    with pytest.raises(ValidationError, match="roster must be an iterable"):
        await upsert_classicrank_guild(
            guild=ClassicRankGuild(world="windia", name="ChaneI", roster={"Lumi": 1}),  # type: ignore[arg-type]
            curr_time=t0,
        )
    with pytest.raises(ValidationError):
        await upsert_classicrank_guild(
            guild=ClassicRankGuild(
                world="windia",
                name="ChaneI",
                guild_power=ClassicRankGuildPower(score=10**400),
            ),
            curr_time=t0,
        )
    from data.classicrank.validators import ValidatedClassicRankGuildUpsert

    cleared_display = ValidatedClassicRankGuildUpsert.from_guild(
        item=ClassicRankGuild(world="windia", name="ChaneI", display_name="\u200b")
    )
    assert cleared_display.display_name is None

    # Canonical guild name enforces URL-path safety, while banner display_name stays permissive.
    banner_display = ValidatedClassicRankGuildUpsert.from_guild(
        item=ClassicRankGuild(world="windia", name="ChaneI", display_name="Chanel / NA #1?")
    )
    assert banner_display.display_name == "Chanel / NA #1?"
    for unsafe_name in (
        "Bad/Name",
        "Bad\\Name",
        "Bad?Name",
        "Bad#Name",
        "Bad%Name",
        ".",
        "..",
        "tab\tname",
        "nbsp\u00a0name",
        "ctrl\x00char",
        "zwj\u200dchar",
    ):
        with pytest.raises(ValidationError):
            await upsert_classicrank_guild(
                guild=ClassicRankGuild(world="windia", name=unsafe_name),
                curr_time=t0,
            )

    # Read lookup by guild name stays permissive so legacy rows can still be queried.
    monkeypatch.setattr(executors, "select_classicrank_guild", AsyncMock(return_value=guild_row))
    assert await get_classicrank_guild(name="Legacy/Name") is guild_row

    # PlainDate rejects datetime inputs across guild snapshot queries and mutations.
    invalid_day: Any = t0
    with pytest.raises(ValidationError):
        await get_classicrank_guild_daily_snapshots_for_day(normalized_guild_names=["chanei"], utc_day=invalid_day)
    with pytest.raises(ValidationError):
        await get_latest_prior_classicrank_guild_daily_snapshots(
            normalized_guild_names=["chanei"],
            before_day=invalid_day,
        )
    with pytest.raises(ValidationError):
        await record_classicrank_guild_daily_snapshot(guild=guild, utc_day=invalid_day, curr_time=t0)
