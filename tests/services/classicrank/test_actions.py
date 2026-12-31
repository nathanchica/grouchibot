import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

from data import client as db_client
from data.classicrank import executors as cr_executors
from data.classicrank.cache import get_cached_classicrank_character, peek_cached_classicrank_character
from data.classicrank.models import ClassicRankCharacterRecord
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName
from data.metrics.types import FlushUsageMetricsResult
from services.classicrank import actions as cr_actions
from services.classicrank.actions import (
    is_snapshot_fresh,
    lookup_classicrank_character,
    lookup_classicrank_characters,
)
from services.classicrank.client import ClassicRankClient
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.lookup_cache import clear_classicrank_caches, get_lookup_cache_state
from services.classicrank.types import (
    ClassicRankApiBatch,
    ClassicRankCharacter,
    ClassicRankLookupSource,
)
from utils.metrics import MetricsCollector, set_metrics_collector


def _make_dto(
    *,
    name: str = "Asianeu",
    world: str = "windia",
    level: int = 94,
    fame: int = 220,
) -> ClassicRankCharacter:
    return ClassicRankCharacter(
        world=world,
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
        last_checked=datetime(2026, 12, 9, 11, 50, 0, tzinfo=UTC),
        level_updated=datetime(2026, 12, 9, 11, 0, 0, tzinfo=UTC),
        profile_url=f"https://classicrank.com/user/{world}/{name}",
    )


def _make_record(
    *,
    name: str = "Asianeu",
    normalized_name: str | None = None,
    world: str = "windia",
    level: int = 94,
    fame: int = 220,
    fetched_at: datetime,
) -> ClassicRankCharacterRecord:
    return ClassicRankCharacterRecord(
        world=world,
        normalized_name=normalized_name or name.casefold(),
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
        last_checked=fetched_at,
        level_updated=fetched_at,
        profile_url=f"https://classicrank.com/user/{world}/{name}",
        source_as_of=fetched_at,
        fetched_at=fetched_at,
        created_at=fetched_at,
        updated_at=fetched_at,
    )


def test_is_snapshot_fresh_boundary_behavior():
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    ttl = timedelta(minutes=15)
    assert is_snapshot_fresh(fetched_at=t0, curr_time=t0 + timedelta(minutes=14, seconds=59), ttl=ttl) is True
    assert is_snapshot_fresh(fetched_at=t0, curr_time=t0 + timedelta(minutes=15), ttl=ttl) is False
    assert is_snapshot_fresh(fetched_at=t0.replace(tzinfo=None), curr_time=t0, ttl=ttl) is True


async def test_lookup_classicrank_character_cold_warm_and_refresh(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stored: dict[tuple[str, str], ClassicRankCharacterRecord] = {}

    async def fake_get(*, name: str, world: str = "windia", use_cache: bool = True):
        return stored.get((world, name.casefold()))

    async def fake_upsert(*, character, curr_time: datetime, source_as_of: datetime | None = None):
        row = _make_record(
            name=character.name,
            normalized_name=character.normalized_name,
            world=character.world,
            level=character.level,
            fame=character.fame,
            fetched_at=curr_time,
        )
        stored[(character.world, character.normalized_name)] = row
        return row

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", fake_get)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", fake_upsert)

    api_client = MagicMock(spec=ClassicRankClient)
    api_client.fetch_character = AsyncMock(
        side_effect=[
            _make_dto(level=94, fame=220),
            _make_dto(level=95, fame=225),
            _make_dto(level=96, fame=230),
        ]
    )

    # 1. Cold miss -> API fetch & DB upsert
    res1 = await lookup_classicrank_character(name="asianeu", curr_time=t0, client=api_client)
    assert res1.source is ClassicRankLookupSource.API
    assert res1.is_stale is False
    assert res1.character.level == 94
    assert res1.fetched_at == t0
    assert api_client.fetch_character.await_count == 1

    # 2. Within 15 min -> served from cache without API call
    res2 = await lookup_classicrank_character(name="ASIANEU", curr_time=t0 + timedelta(minutes=10), client=api_client)
    assert res2.source is ClassicRankLookupSource.CACHE
    assert res2.is_stale is False
    assert res2.character.level == 94
    assert api_client.fetch_character.await_count == 1

    # 3. Past 15 min -> refreshed from API
    t_stale = t0 + timedelta(minutes=15)
    res3 = await lookup_classicrank_character(name="asianeu", curr_time=t_stale, client=api_client)
    assert res3.source is ClassicRankLookupSource.API
    assert res3.character.level == 95
    assert res3.fetched_at == t_stale
    assert api_client.fetch_character.await_count == 2

    # 4. force_refresh bypasses fresh snapshot
    res4 = await lookup_classicrank_character(
        name="asianeu",
        force_refresh=True,
        curr_time=t_stale + timedelta(seconds=10),
        client=api_client,
    )
    assert res4.source is ClassicRankLookupSource.API
    assert res4.character.level == 96
    assert api_client.fetch_character.await_count == 3


async def test_lookup_classicrank_character_stale_fallback_vs_explicit_404_and_negative_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stale_row = _make_record(name="Asianeu", level=94, fame=-5, fetched_at=t0)

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=stale_row))
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", AsyncMock())

    # Transient errors fall back to stale DB snapshot
    for err in (
        ClassicRankError.rate_limited(retry_after_seconds=30.0, name="Asianeu", world="windia"),
        ClassicRankError.upstream_unavailable(status_code=503, reason="down"),
        ClassicRankError.invalid_response(reason="bad_json"),
        ClassicRankError.auth_failed(status_code=403, reason="forbidden"),
    ):
        client = MagicMock(spec=ClassicRankClient)
        client.fetch_character = AsyncMock(side_effect=err)
        res = await lookup_classicrank_character(
            name="Asianeu",
            curr_time=t0 + timedelta(minutes=20),
            client=client,
        )
        assert res.source is ClassicRankLookupSource.STALE_FALLBACK
        assert res.is_stale is True
        assert res.character.level == 94
        assert res.character.fame == -5

    # Explicit 404 NEVER falls back to stale DB data, and negative-caches subsequent lookups
    client_404 = MagicMock(spec=ClassicRankClient)
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="MissingChar", world="windia"))
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=stale_row))
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", AsyncMock(return_value=None))

    with pytest.raises(ClassicRankError) as exc_info:
        await lookup_classicrank_character(
            name="MissingChar",
            curr_time=t0 + timedelta(minutes=20),
            client=client_404,
        )
    assert exc_info.value.code is ClassicRankErrorCode.NOT_FOUND
    assert client_404.fetch_character.await_count == 1

    # Second lookup hits negative cache without calling API or DB
    with pytest.raises(ClassicRankError) as neg_exc:
        await lookup_classicrank_character(
            name="missingchar",
            curr_time=t0 + timedelta(minutes=20, seconds=5),
            client=client_404,
        )
    assert neg_exc.value.code is ClassicRankErrorCode.NOT_FOUND
    assert client_404.fetch_character.await_count == 1

    # force_refresh bypasses negative cache
    client_found = MagicMock(spec=ClassicRankClient)
    client_found.fetch_character = AsyncMock(return_value=_make_dto(name="MissingChar", level=12, fame=1))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(return_value=_make_record(name="MissingChar", level=12, fame=1, fetched_at=t0)),
    )
    recovered = await lookup_classicrank_character(
        name="MissingChar",
        force_refresh=True,
        curr_time=t0 + timedelta(minutes=20, seconds=10),
        client=client_found,
    )
    assert recovered.source is ClassicRankLookupSource.API
    assert recovered.character.level == 12


async def test_lookup_classicrank_character_coalesces_concurrent_requests(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    started = asyncio.Event()
    release = asyncio.Event()
    stored: dict[tuple[str, str], ClassicRankCharacterRecord] = {}

    async def fake_get(*, name: str, world: str = "windia", use_cache: bool = True):
        return stored.get((world, name.casefold()))

    async def fake_upsert(*, character, curr_time: datetime, source_as_of: datetime | None = None):
        row = _make_record(
            name=character.name,
            normalized_name=character.normalized_name,
            world=character.world,
            level=character.level,
            fame=character.fame,
            fetched_at=curr_time,
        )
        stored[(character.world, character.normalized_name)] = row
        return row

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", fake_get)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", fake_upsert)

    async def slow_fetch(*, name: str, world: str):
        started.set()
        await release.wait()
        return _make_dto(name="Asianeu", level=100, fame=50)

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(side_effect=slow_fetch)

    t1 = asyncio.create_task(lookup_classicrank_character(name="Asianeu", curr_time=t0, client=client))
    await started.wait()
    t2 = asyncio.create_task(lookup_classicrank_character(name="asianeu", curr_time=t0, client=client))
    await asyncio.sleep(0)
    release.set()

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.character.level == 100
    assert r2.character.level == 100
    assert client.fetch_character.await_count == 1

    # Distinct clients do not coalesce
    clear_classicrank_caches()
    c1_started = asyncio.Event()
    c1_release = asyncio.Event()

    async def slow_c1(*, name: str, world: str):
        c1_started.set()
        await c1_release.wait()
        return _make_dto(name="ClientSplit", level=10)

    client1 = MagicMock(spec=ClassicRankClient)
    client1.fetch_character = AsyncMock(side_effect=slow_c1)
    client2 = MagicMock(spec=ClassicRankClient)
    client2.fetch_character = AsyncMock(return_value=_make_dto(name="ClientSplit", level=20))

    t_c1 = asyncio.create_task(lookup_classicrank_character(name="ClientSplit", curr_time=t0, client=client1))
    await c1_started.wait()
    res_c2 = await lookup_classicrank_character(name="ClientSplit", curr_time=t0, client=client2)
    c1_release.set()
    res_c1 = await t_c1
    assert res_c1.character.level == 10
    assert res_c2.character.level == 20
    assert client1.fetch_character.await_count == 1
    assert client2.fetch_character.await_count == 1


async def test_lookup_classicrank_character_degrades_gracefully_on_db_errors(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    db_err = OperationalError("SELECT 1", {}, Exception("pg down"))
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(side_effect=db_err))
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", AsyncMock(side_effect=db_err))

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(return_value=_make_dto(name="Asianeu", level=94, fame=220))

    res = await lookup_classicrank_character(name="Asianeu", curr_time=t0, client=client)
    assert res.source is ClassicRankLookupSource.API
    assert res.character.name == "Asianeu"
    assert res.fetched_at == t0

    # ValidationError during persistence also degrades gracefully
    with pytest.raises(ValidationError) as validation_exc:
        from data.classicrank.validators import ValidatedClassicRankCharacterUpsert

        ValidatedClassicRankCharacterUpsert(
            world="windia",
            name="Bad",
            display_name="Bad",
            level=-1,
            fame=0,
        )

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(side_effect=validation_exc.value),
    )
    single_api = MagicMock(spec=ClassicRankClient)
    single_api.fetch_character = AsyncMock(return_value=_make_dto(name="Resilient", level=77))
    resilient = await lookup_classicrank_character(name="Resilient", curr_time=t0, client=single_api)
    assert resilient.source is ClassicRankLookupSource.API
    assert resilient.is_stale is False
    assert resilient.character.level == 77
    assert resilient.fetched_at == t0


async def test_lookup_classicrank_characters_mixed_fallback_and_o1_get(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    fresh_alpha = _make_record(name="Alpha", fetched_at=t0 - timedelta(minutes=5))
    stale_beta = _make_record(name="Beta", level=70, fetched_at=t0 - timedelta(minutes=30))

    stored = {"alpha": fresh_alpha, "beta": stale_beta}

    async def fake_get_batch(*, names, world: str = "windia", use_cache: bool = True):
        return [stored[n.casefold()] for n in names if n.casefold() in stored]

    async def fake_upsert_batch(*, characters, curr_time: datetime, source_as_of: datetime | None = None):
        rows = []
        for char in characters:
            row = _make_record(
                name=char.name,
                normalized_name=char.normalized_name,
                world=char.world,
                level=char.level,
                fame=char.fame,
                fetched_at=curr_time,
            )
            stored[row.normalized_name] = row
            rows.append(row)
        return rows

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", fake_get_batch)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_characters", fake_upsert_batch)

    client = MagicMock(spec=ClassicRankClient)
    client.batch_limit = 20
    client.fetch_characters = AsyncMock(
        return_value=ClassicRankApiBatch(
            characters=(
                _make_dto(name="Beta", level=72, fame=15),
                _make_dto(name="Gamma", level=88, fame=-2),
            ),
            source_as_of=t0,
        )
    )

    res = await lookup_classicrank_characters(
        names=["Alpha", "beta", "Cafe\u0301", "Gamma", "Ghost", "alpha"],
        curr_time=t0,
        client=client,
    )
    assert client.fetch_characters.await_args.kwargs["names"] == ["beta", "Caf\u00e9", "Gamma", "Ghost"]
    alpha_res = res.get(name="  alpha ")
    assert alpha_res is not None
    assert alpha_res.source is ClassicRankLookupSource.CACHE
    assert res.get(name="alpha") is alpha_res
    beta_res = res.get(name="BETA")
    assert beta_res is not None
    assert beta_res.character.level == 72
    gamma_res = res.get(name="gamma")
    assert gamma_res is not None
    assert gamma_res.character.fame == -2
    assert res.get(name="Ghost") is None
    assert res.get(name="invalid name") is None
    assert res.missing_names == ("Caf\u00e9", "Ghost")
    assert res.invalid_names == ()
    assert res.failed_names == ()
    assert res.error is None

    # Test outage fallback: Alpha is still fresh, Beta is now stale, Delta has no row
    clear_classicrank_caches()
    stored["alpha"] = _make_record(name="Alpha", fetched_at=t0 + timedelta(minutes=10))
    stored.pop("gamma", None)
    outage_client = MagicMock(spec=ClassicRankClient)
    outage_client.batch_limit = 20
    outage_client.fetch_characters = AsyncMock(
        side_effect=ClassicRankError.upstream_unavailable(status_code=503, reason="outage")
    )
    outage_res = await lookup_classicrank_characters(
        names=["Alpha", "Beta", "Delta"],
        curr_time=t0 + timedelta(minutes=20),
        client=outage_client,
    )
    outage_alpha = outage_res.get(name="Alpha")
    outage_beta = outage_res.get(name="Beta")
    assert outage_alpha is not None and outage_alpha.source is ClassicRankLookupSource.CACHE
    assert outage_beta is not None
    assert outage_beta.source is ClassicRankLookupSource.STALE_FALLBACK
    assert outage_beta.is_stale is True
    assert outage_res.failed_names == ("Delta",)
    assert outage_res.error is not None and outage_res.error.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE

    empty_res = await lookup_classicrank_characters(names=[], curr_time=t0, client=outage_client)
    assert empty_res.results == ()

    with pytest.raises(ValueError):
        await lookup_classicrank_characters(names="Asianeu")


async def test_lookup_classicrank_character_records_service_metrics(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    fresh = _make_record(name="Fresh", fetched_at=t0)
    stale = _make_record(name="Stale", fetched_at=t0 - timedelta(minutes=30))

    async def fake_get(*, name: str, world: str = "windia", use_cache: bool = True):
        if name.casefold() == "fresh":
            return fresh
        if name.casefold() == "stale":
            return stale
        return None

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", fake_get)
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(return_value=_make_record(name="ApiChar", fetched_at=t0)),
    )

    api_client = MagicMock(spec=ClassicRankClient)
    api_client.fetch_character = AsyncMock(
        side_effect=[
            _make_dto(name="ApiChar"),
            ClassicRankError.not_found(name="Missing", world="windia"),
            ClassicRankError.upstream_unavailable(status_code=503),
            ClassicRankError.upstream_unavailable(status_code=503),
        ]
    )

    await lookup_classicrank_character(name="Fresh", curr_time=t0, client=api_client)
    await lookup_classicrank_character(name="ApiChar", curr_time=t0, client=api_client)
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="Missing", curr_time=t0, client=api_client)
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="Missing", curr_time=t0, client=api_client)
    await lookup_classicrank_character(name="Stale", curr_time=t0, client=api_client)
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="ErrNoCache", curr_time=t0, client=api_client)

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): c.delta for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_CACHE_HIT)] == 1
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_API_FETCH)] == 1
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_NOT_FOUND)] == 1
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_NEGATIVE_HIT)] == 1
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_STALE_FALLBACK)] == 1
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_ERROR)] == 1


async def test_single_flight_timeout_does_not_leak_exception_and_respects_distinct_max_age(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    try:
        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow_not_found(*, name: str, world: str):
            started.set()
            await release.wait()
            raise ClassicRankError.not_found(name=name, world=world)

        monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
        client = MagicMock(spec=ClassicRankClient)
        client.fetch_character = AsyncMock(side_effect=_slow_not_found)

        timed_out_caller = asyncio.create_task(
            asyncio.wait_for(
                lookup_classicrank_character(name="SlowMissing", curr_time=t0, client=client),
                timeout=0.01,
            )
        )
        await started.wait()
        with pytest.raises(TimeoutError):
            await timed_out_caller

        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert loop_errors == []
    finally:
        loop.set_exception_handler(previous_handler)

    # Distinct max_age values do not block a lenient caller with an in-flight strict refresh
    clear_classicrank_caches()
    snapshot_10m_old = _make_record(name="Aged", level=50, fetched_at=t0 - timedelta(minutes=10))
    monkeypatch.setattr(
        "services.classicrank.actions.get_classicrank_character",
        AsyncMock(return_value=snapshot_10m_old),
    )
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(return_value=_make_record(name="Aged", level=55, fetched_at=t0)),
    )

    api_started = asyncio.Event()
    api_release = asyncio.Event()

    async def _slow_refresh(*, name: str, world: str):
        api_started.set()
        await api_release.wait()
        return _make_dto(name="Aged", level=55)

    refresh_client = MagicMock(spec=ClassicRankClient)
    refresh_client.fetch_character = AsyncMock(side_effect=_slow_refresh)

    strict_task = asyncio.create_task(
        lookup_classicrank_character(name="Aged", max_age=timedelta(minutes=5), curr_time=t0, client=refresh_client)
    )
    await api_started.wait()
    lenient_res = await lookup_classicrank_character(
        name="Aged",
        max_age=timedelta(minutes=15),
        curr_time=t0,
        client=refresh_client,
    )
    assert lenient_res.source is ClassicRankLookupSource.CACHE
    assert lenient_res.is_stale is False
    assert lenient_res.character.level == 50

    api_release.set()
    strict_res = await strict_task
    assert strict_res.source is ClassicRankLookupSource.API
    assert strict_res.is_stale is False
    assert strict_res.character.level == 55


async def test_force_refresh_skips_pre_api_db_lookup_and_lazily_loads_on_outage(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stored: dict[tuple[str, str], ClassicRankCharacterRecord] = {}

    async def fake_get(*, name: str, world: str = "windia", use_cache: bool = True):
        return stored.get((world, name.casefold()))

    async def fake_upsert(*, character, curr_time: datetime, source_as_of: datetime | None = None):
        row = _make_record(
            name=character.name,
            normalized_name=character.normalized_name,
            world=character.world,
            level=character.level,
            fame=character.fame,
            fetched_at=curr_time,
        )
        stored[(character.world, character.normalized_name)] = row
        return row

    get_spy = AsyncMock(side_effect=fake_get)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", get_spy)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", fake_upsert)

    # force_refresh succeeds -> skips pre-API DB lookup completely
    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(return_value=_make_dto(name="Asianeu", level=12))
    res = await lookup_classicrank_character(name="Asianeu", force_refresh=True, curr_time=t0, client=client)
    assert res.source is ClassicRankLookupSource.API
    assert res.character.name == "Asianeu"
    assert get_spy.await_count == 0

    # Normal lookup resolves fresh DB row without API call
    cached_res = await lookup_classicrank_character(name="Asianeu", curr_time=t0 + timedelta(minutes=1), client=client)
    assert cached_res.source is ClassicRankLookupSource.CACHE
    assert cached_res.character.level == 12
    assert get_spy.await_count == 1

    # force_refresh outage lazily loads DB row for STALE_FALLBACK
    outage_client = MagicMock(spec=ClassicRankClient)
    outage_client.fetch_character = AsyncMock(
        side_effect=ClassicRankError.upstream_unavailable(status_code=503, reason="down")
    )
    fallback_res = await lookup_classicrank_character(
        name="Asianeu",
        force_refresh=True,
        curr_time=t0 + timedelta(minutes=2),
        client=outage_client,
    )
    assert fallback_res.source is ClassicRankLookupSource.STALE_FALLBACK
    assert fallback_res.is_stale is True
    assert get_spy.await_count == 2

    # Batch force_refresh skips pre-API DB lookup on success and lazily loads DB on outage
    get_batch_spy = AsyncMock(return_value=[_make_record(name="Alpha", level=40, fetched_at=t0)])
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", get_batch_spy)
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_characters",
        AsyncMock(
            side_effect=lambda *, characters, curr_time, source_as_of=None: [
                _make_record(name=char.name, level=char.level, fetched_at=curr_time) for char in characters
            ]
        ),
    )
    force_client = MagicMock(spec=ClassicRankClient)
    force_client.batch_limit = 20
    force_client.fetch_characters = AsyncMock(
        side_effect=[
            ClassicRankApiBatch(characters=(_make_dto(name="Alpha", level=43),)),
            ClassicRankError.upstream_unavailable(status_code=503, reason="down"),
        ]
    )
    force_ok = await lookup_classicrank_characters(
        names=["Alpha"],
        force_refresh=True,
        curr_time=t0,
        client=force_client,
    )
    force_ok_alpha = force_ok.get(name="Alpha")
    assert force_ok_alpha is not None
    assert force_ok_alpha.character.level == 43
    assert get_batch_spy.await_count == 0

    force_fallback = await lookup_classicrank_characters(
        names=["Alpha"],
        force_refresh=True,
        curr_time=t0 + timedelta(minutes=1),
        client=force_client,
    )
    force_fallback_alpha = force_fallback.get(name="Alpha")
    assert force_fallback_alpha is not None
    assert force_fallback_alpha.source is ClassicRankLookupSource.STALE_FALLBACK
    assert force_fallback_alpha.is_stale is True
    assert get_batch_spy.await_count == 1


async def test_lookup_classicrank_characters_invalid_names_and_multi_chunk_partial_failures(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    get_batch_spy = AsyncMock(return_value=[])
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", get_batch_spy)
    upsert_batch_spy = AsyncMock(
        side_effect=lambda *, characters, curr_time, source_as_of=None: [
            _make_record(name=char.name, level=char.level, fetched_at=curr_time) for char in characters
        ]
    )
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_characters", upsert_batch_spy)
    delete_batch_spy = AsyncMock(return_value=0)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_characters", delete_batch_spy)

    # 1. Invalid names only -> zero DB/API calls, deduplicated invalid_names
    idle_client = MagicMock(spec=ClassicRankClient)
    idle_client.batch_limit = 2
    idle_client.fetch_characters = AsyncMock()
    only_invalid = await lookup_classicrank_characters(
        names=["two words", "TWO WORDS", "bad/slash", "", "   "],
        curr_time=t0,
        client=idle_client,
    )
    assert only_invalid.results == ()
    assert only_invalid.missing_names == ()
    assert only_invalid.invalid_names == ("two words", "bad/slash", "")
    get_batch_spy.assert_not_awaited()
    idle_client.fetch_characters.assert_not_awaited()

    # Non-string element still raises INVALID_NAME
    with pytest.raises(ClassicRankError) as non_str_exc:
        await lookup_classicrank_characters(names=["Valid", 123], curr_time=t0, client=idle_client)  # type: ignore[list-item]
    assert non_str_exc.value.code is ClassicRankErrorCode.INVALID_NAME

    # 2. Mixed valid + invalid names across chunks: chunk 1 succeeds, chunk 2 hits 503 -> chunk 1 preserved & persisted
    stale_gamma = _make_record(name="Gamma", level=33, fetched_at=t0 - timedelta(minutes=30))
    monkeypatch.setattr(
        "services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[stale_gamma])
    )

    partial_client = MagicMock(spec=ClassicRankClient)
    partial_client.batch_limit = 2
    partial_client.fetch_characters = AsyncMock(
        side_effect=[
            ClassicRankApiBatch(
                characters=(
                    _make_dto(name="Alpha", level=50),
                    _make_dto(name="Beta", level=60),
                ),
                source_as_of=t0,
            ),
            ClassicRankError.upstream_unavailable(status_code=503, reason="chunk2_down"),
        ]
    )
    partial_res = await lookup_classicrank_characters(
        names=["Alpha", "bad name", "Beta", "Gamma", "Delta", "Epsilon"],
        curr_time=t0,
        client=partial_client,
    )
    # Chunk 3 (Epsilon) was not attempted after chunk 2 failed
    assert partial_client.fetch_characters.await_count == 2
    assert partial_client.fetch_characters.await_args_list[0].kwargs["names"] == ["Alpha", "Beta"]
    assert partial_client.fetch_characters.await_args_list[1].kwargs["names"] == ["Gamma", "Delta"]
    partial_alpha = partial_res.get(name="Alpha")
    partial_beta = partial_res.get(name="Beta")
    partial_gamma = partial_res.get(name="Gamma")
    assert partial_alpha is not None and partial_alpha.source is ClassicRankLookupSource.API
    assert partial_beta is not None and partial_beta.source is ClassicRankLookupSource.API
    assert partial_gamma is not None
    assert partial_gamma.source is ClassicRankLookupSource.STALE_FALLBACK
    assert partial_gamma.character.level == 33
    assert partial_res.invalid_names == ("bad name",)
    assert partial_res.failed_names == ("Delta", "Epsilon")
    assert partial_res.error is not None and partial_res.error.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE
    assert not get_lookup_cache_state().is_negative_cached(world="windia", lookup_key="bad name")
    assert upsert_batch_spy.await_count == 1
    assert upsert_batch_spy.await_args is not None
    assert [c.name for c in upsert_batch_spy.await_args.kwargs["characters"]] == ["Alpha", "Beta"]

    # 3. Multi-chunk where chunk 1 succeeds and chunk 2 returns 404 -> chunk 1 preserved, chunk 2 marked missing
    clear_classicrank_caches()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[]))
    chunk_404_client = MagicMock(spec=ClassicRankClient)
    chunk_404_client.batch_limit = 1
    chunk_404_client.fetch_characters = AsyncMock(
        side_effect=[
            ClassicRankApiBatch(characters=(_make_dto(name="Alpha", level=52),), source_as_of=t0),
            ClassicRankError.not_found(name="", world="windia"),
        ]
    )
    res_404 = await lookup_classicrank_characters(names=["Alpha", "Ghost"], curr_time=t0, client=chunk_404_client)
    res_404_alpha = res_404.get(name="Alpha")
    assert res_404_alpha is not None and res_404_alpha.source is ClassicRankLookupSource.API
    assert res_404.missing_names == ("Ghost",)
    assert res_404.failed_names == ()
    assert res_404.error is None
    assert get_lookup_cache_state().is_negative_cached(world="windia", lookup_key="ghost")
    delete_batch_spy.assert_not_awaited()


async def test_confirmed_404_and_batch_missing_delete_stale_rows_safely(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    delete_spy = AsyncMock(return_value=None)
    delete_batch_spy = AsyncMock(return_value=0)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", delete_spy)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_characters", delete_batch_spy)

    # 1. Cold 404 (no existing DB row) does NOT trigger a delete
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    client_404 = MagicMock(spec=ClassicRankClient)
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="ColdMiss", world="windia"))
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="ColdMiss", curr_time=t0, client=client_404)
    delete_spy.assert_not_awaited()

    # 2. Stale DB row triggers delete on 404
    stale_row = _make_record(name="DeletedChar", fetched_at=t0 - timedelta(minutes=30))
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=stale_row))
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="DeletedChar", world="windia"))
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="DeletedChar", curr_time=t0, client=client_404)
    delete_spy.assert_awaited_once_with(name="DeletedChar", world="windia")

    # 3. DB error during delete degrades gracefully and still raises NOT_FOUND
    monkeypatch.setattr(
        "services.classicrank.actions.delete_classicrank_character",
        AsyncMock(side_effect=OperationalError("DELETE", {}, Exception("pg down"))),
    )
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="DeletedChar2", world="windia"))
    with pytest.raises(ClassicRankError) as exc_info:
        await lookup_classicrank_character(name="DeletedChar2", force_refresh=True, curr_time=t0, client=client_404)
    assert exc_info.value.code is ClassicRankErrorCode.NOT_FOUND

    # 4. force_refresh=True skips DB delete when L1 cache already records (True, None)
    clear_classicrank_caches()
    delete_spy.reset_mock()
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", delete_spy)
    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx():
        yield fake_session

    monkeypatch.setattr(db_client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(cr_executors, "select_classicrank_character", AsyncMock(return_value=None))
    assert await get_cached_classicrank_character(world="windia", normalized_name="knownnone") is None
    assert peek_cached_classicrank_character(world="windia", normalized_name="knownnone") == (True, None)

    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="KnownNone", world="windia"))
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="KnownNone", force_refresh=True, curr_time=t0, client=client_404)
    delete_spy.assert_not_awaited()

    # 5. Batch lookup deletes multiple confirmed stale rows in a single bulk call and skips cold/L1-None rows
    clear_classicrank_caches()
    delete_batch_spy.reset_mock()
    monkeypatch.setattr(cr_executors, "select_classicrank_character", AsyncMock(return_value=None))
    await get_cached_classicrank_character(world="windia", normalized_name="l1none")

    stale_gone_1 = _make_record(name="GoneOne", fetched_at=t0 - timedelta(minutes=30))
    stale_gone_2 = _make_record(name="GoneTwo", fetched_at=t0 - timedelta(minutes=30))
    monkeypatch.setattr(
        "services.classicrank.actions.get_classicrank_characters",
        AsyncMock(return_value=[stale_gone_1, stale_gone_2]),
    )
    batch_client = MagicMock(spec=ClassicRankClient)
    batch_client.batch_limit = 20
    batch_client.fetch_characters = AsyncMock(return_value=ClassicRankApiBatch(characters=()))
    batch_res = await lookup_classicrank_characters(
        names=["GoneOne", "GoneTwo", "NeverExisted"],
        curr_time=t0,
        client=batch_client,
    )
    assert batch_res.missing_names == ("GoneOne", "GoneTwo", "NeverExisted")
    delete_batch_spy.assert_awaited_once_with(names=["GoneOne", "GoneTwo"], world="windia")

    # force_refresh=True batch skips L1-known-None and deletes unknown ForceGone
    delete_batch_spy.reset_mock()
    force_res = await lookup_classicrank_characters(
        names=["L1None", "ForceGone"],
        force_refresh=True,
        curr_time=t0,
        client=batch_client,
    )
    assert force_res.missing_names == ("L1None", "ForceGone")
    delete_batch_spy.assert_awaited_once_with(names=["ForceGone"], world="windia")


async def test_auth_failed_logs_error_and_serves_stale_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stale_row = _make_record(name="Asianeu", fetched_at=t0 - timedelta(minutes=30))
    auth_err = ClassicRankError.auth_failed(status_code=401, reason="invalid_api_key")

    client = MagicMock(spec=ClassicRankClient)
    client.batch_limit = 20
    client.fetch_character = AsyncMock(side_effect=auth_err)
    client.fetch_characters = AsyncMock(side_effect=auth_err)

    # 1. Single lookup with stale fallback logs ERROR and returns STALE_FALLBACK
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=stale_row))
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="services.classicrank.actions"):
        fallback = await lookup_classicrank_character(name="Asianeu", curr_time=t0, client=client)
    assert fallback.source is ClassicRankLookupSource.STALE_FALLBACK
    assert fallback.is_stale is True
    assert any(rec.levelno == logging.ERROR and "authentication failed" in rec.message for rec in caplog.records)

    # 2. Single lookup without stale snapshot logs ERROR and raises AUTH_FAILED
    clear_classicrank_caches()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    caplog.clear()
    with (
        caplog.at_level(logging.ERROR, logger="services.classicrank.actions"),
        pytest.raises(ClassicRankError) as exc_info,
    ):
        await lookup_classicrank_character(name="Asianeu", curr_time=t0, client=client)
    assert exc_info.value.code is ClassicRankErrorCode.AUTH_FAILED
    assert any(rec.levelno == logging.ERROR and "authentication failed" in rec.message for rec in caplog.records)

    # 3. Batch lookup logs ERROR and serves stale fallback where available
    clear_classicrank_caches()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[stale_row]))
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="services.classicrank.actions"):
        batch_res = await lookup_classicrank_characters(names=["Asianeu", "NoCache"], curr_time=t0, client=client)
    batch_asianeu = batch_res.get(name="Asianeu")
    assert batch_asianeu is not None and batch_asianeu.source is ClassicRankLookupSource.STALE_FALLBACK
    assert batch_res.failed_names == ("NoCache",)
    assert batch_res.error is not None and batch_res.error.code is ClassicRankErrorCode.AUTH_FAILED
    assert any(rec.levelno == logging.ERROR and "authentication failed" in rec.message for rec in caplog.records)


async def test_clear_caches_prevents_inflight_tasks_from_mutating_negative_persisting_or_repopulating_l1(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))

    # 1. In-flight 404 cleared before completion must not populate negative_cache or delete
    not_found_started = asyncio.Event()
    not_found_release = asyncio.Event()
    calls_404 = 0

    async def slow_404(*, name: str, world: str):
        nonlocal calls_404
        calls_404 += 1
        if calls_404 == 1:
            not_found_started.set()
            await not_found_release.wait()
        raise ClassicRankError.not_found(name=name, world=world)

    delete_spy = AsyncMock()
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", delete_spy)
    client_404 = MagicMock(spec=ClassicRankClient)
    client_404.fetch_character = AsyncMock(side_effect=slow_404)

    t_404 = asyncio.create_task(
        lookup_classicrank_character(name="Vanish", force_refresh=True, curr_time=t0, client=client_404)
    )
    await not_found_started.wait()
    clear_classicrank_caches()
    not_found_release.set()

    with pytest.raises(ClassicRankError) as exc_404:
        await t_404
    assert exc_404.value.code is ClassicRankErrorCode.NOT_FOUND
    assert not get_lookup_cache_state().is_negative_cached(world="windia", lookup_key="vanish")
    delete_spy.assert_not_awaited()

    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="Vanish", curr_time=t0, client=client_404)
    assert client_404.fetch_character.await_count == 2

    # 2. Single lookup cleared during fetch skips upsert_classicrank_character
    clear_classicrank_caches()
    upsert_spy = AsyncMock()
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", upsert_spy)
    api_started = asyncio.Event()
    api_release = asyncio.Event()

    async def slow_fetch(*, name: str, world: str):
        api_started.set()
        await api_release.wait()
        return _make_dto(name=name, level=88)

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(side_effect=slow_fetch)

    t_lookup = asyncio.create_task(lookup_classicrank_character(name="StalePersist", curr_time=t0, client=client))
    await api_started.wait()
    clear_classicrank_caches()
    api_release.set()
    res = await t_lookup
    assert res.character.name == "StalePersist"
    assert res.character.level == 88
    upsert_spy.assert_not_awaited()

    # 3. Batch lookup cleared during fetch skips upsert_classicrank_characters and delete_classicrank_characters
    clear_classicrank_caches()
    batch_upsert_spy = AsyncMock()
    batch_delete_spy = AsyncMock()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_characters", batch_upsert_spy)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_characters", batch_delete_spy)

    batch_started = asyncio.Event()
    batch_release = asyncio.Event()

    async def slow_batch(*, names, world: str):
        batch_started.set()
        await batch_release.wait()
        return ClassicRankApiBatch(characters=(_make_dto(name="BatchKeep", level=75),))

    client.batch_limit = 20
    client.fetch_characters = AsyncMock(side_effect=slow_batch)
    t_batch = asyncio.create_task(
        lookup_classicrank_characters(
            names=["BatchKeep", "BatchMissing"],
            force_refresh=True,
            curr_time=t0,
            client=client,
        )
    )
    await batch_started.wait()
    clear_classicrank_caches()
    batch_release.set()
    batch_res = await t_batch
    batch_keep = batch_res.get(name="BatchKeep")
    assert batch_keep is not None and batch_keep.character.level == 75
    assert batch_res.missing_names == ("BatchMissing",)
    assert not get_lookup_cache_state().is_negative_cached(world="windia", lookup_key="batchmissing")
    batch_upsert_spy.assert_not_awaited()
    batch_delete_spy.assert_not_awaited()

    # 4. End-to-end with real upsert_classicrank_character: clearing during DB write leaves L1 empty
    clear_classicrank_caches()
    monkeypatch.undo()

    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_tx():
        yield fake_session

    monkeypatch.setattr(db_client, "get_session", _fake_tx)
    monkeypatch.setattr(db_client, "get_transaction", _fake_tx)
    monkeypatch.setattr(cr_executors, "select_classicrank_character", AsyncMock(return_value=None))

    tx_started = asyncio.Event()
    tx_release = asyncio.Event()

    async def _slow_tx_upsert(*, session, character, curr_time: datetime, source_as_of: datetime | None = None):
        tx_started.set()
        await tx_release.wait()
        return _make_record(name=character.name, level=character.level, fetched_at=curr_time)

    tx_upsert_spy = AsyncMock(side_effect=_slow_tx_upsert)
    monkeypatch.setattr(cr_executors, "upsert_classicrank_character_row", tx_upsert_spy)

    e2e_client = MagicMock(spec=ClassicRankClient)
    e2e_client.fetch_character = AsyncMock(return_value=_make_dto(name="L1Safe", level=91))

    t_e2e = asyncio.create_task(lookup_classicrank_character(name="L1Safe", curr_time=t0, client=e2e_client))
    await tx_started.wait()
    clear_classicrank_caches()
    tx_release.set()
    e2e_res = await t_e2e
    assert e2e_res.character.level == 91
    assert tx_upsert_spy.await_count == 1
    assert peek_cached_classicrank_character(world="windia", normalized_name="l1safe") == (False, None)


async def test_lookup_classicrank_characters_paces_multi_chunk_and_handles_ignored_key_auth_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    import logging

    clear_classicrank_caches()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    sleep_calls: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(cr_actions.asyncio, "sleep", _fake_sleep)
    stale_row = _make_record(name="Alpha", level=50, fetched_at=t0 - timedelta(hours=2))
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[stale_row]))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_characters",
        AsyncMock(
            side_effect=lambda *, characters, curr_time, source_as_of=None: [
                _make_record(name=c.name, level=c.level, fetched_at=curr_time) for c in characters
            ]
        ),
    )

    pacing_client = MagicMock(spec=ClassicRankClient)
    pacing_client.batch_limit = 1
    pacing_client.batch_chunk_delay_seconds = 1.0
    pacing_client.fetch_characters = AsyncMock(
        side_effect=[
            ClassicRankApiBatch(characters=(_make_dto(name="Alpha", level=51),)),
            ClassicRankError.auth_failed(status_code=400, reason="read_key_ignored:ignored (revoked):bad_request"),
        ]
    )

    with caplog.at_level(logging.ERROR, logger="services.classicrank.actions"):
        res = await lookup_classicrank_characters(
            names=["Alpha", "Beta"],
            force_refresh=True,
            curr_time=t0,
            client=pacing_client,
        )
    assert sleep_calls == [1.0]
    assert res.error is not None
    assert res.error.code is ClassicRankErrorCode.AUTH_FAILED
    assert [name for name, _ in res.results] == ["Alpha"]
    alpha_result = res.get(name="Alpha")
    assert alpha_result is not None and alpha_result.character.level == 51
    assert res.missing_names == ()
    assert res.failed_names == ("Beta",)
    assert len(caplog.records) == 1
    assert "read_key_ignored" in caplog.records[0].getMessage()


async def test_lookup_classicrank_characters_splits_by_max_query_bytes_and_preserves_partial_results(
    monkeypatch: pytest.MonkeyPatch,
):
    clear_classicrank_caches()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_characters",
        AsyncMock(
            side_effect=lambda *, characters, curr_time, source_as_of=None: [
                _make_record(name=c.name, level=c.level, fetched_at=curr_time) for c in characters
            ]
        ),
    )

    # "Alice,Bob" percent-encoded is 11 bytes (5 + 3 + 3); max_query_bytes=12 splits before "Cara".
    byte_capped_client = MagicMock(spec=ClassicRankClient)
    byte_capped_client.batch_limit = 300
    byte_capped_client.max_query_bytes = 12
    byte_capped_client.batch_chunk_delay_seconds = 0.0
    byte_capped_client.fetch_characters = AsyncMock(
        side_effect=[
            ClassicRankApiBatch(
                characters=(
                    _make_dto(name="Alice", level=80),
                    _make_dto(name="Bob", level=81),
                )
            ),
            ClassicRankError.upstream_unavailable(status_code=503, reason="busy"),
        ]
    )

    res = await lookup_classicrank_characters(
        names=["Alice", "Bob", "Cara"],
        force_refresh=True,
        curr_time=t0,
        client=byte_capped_client,
    )
    assert byte_capped_client.fetch_characters.await_count == 2
    assert byte_capped_client.fetch_characters.await_args_list[0].kwargs["names"] == ["Alice", "Bob"]
    assert byte_capped_client.fetch_characters.await_args_list[1].kwargs["names"] == ["Cara"]
    assert [name for name, _ in res.results] == ["Alice", "Bob"]
    assert res.failed_names == ("Cara",)
    assert res.error is not None and res.error.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE


async def test_lookup_classicrank_character_respect_negative_cache_decoupling(
    monkeypatch: pytest.MonkeyPatch,
):
    clear_classicrank_caches()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    get_spy = AsyncMock(return_value=None)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", get_spy)
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(
            side_effect=lambda *, character, curr_time, source_as_of=None: _make_record(
                name=character.name,
                level=character.level,
                fetched_at=curr_time,
            )
        ),
    )

    # Seed the negative cache via a 404 response.
    client_404 = MagicMock(spec=ClassicRankClient)
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="Missing", world="windia"))
    with pytest.raises(ClassicRankError) as exc_seed:
        await lookup_classicrank_character(name="Missing", curr_time=t0, client=client_404)
    assert exc_seed.value.code is ClassicRankErrorCode.NOT_FOUND
    assert client_404.fetch_character.await_count == 1
    get_spy.reset_mock()

    # force_refresh=True with respect_negative_cache=True honors negative cache with zero API/DB calls.
    with pytest.raises(ClassicRankError) as exc_neg:
        await lookup_classicrank_character(
            name="missing",
            force_refresh=True,
            respect_negative_cache=True,
            curr_time=t0 + timedelta(seconds=5),
            client=client_404,
        )
    assert exc_neg.value.code is ClassicRankErrorCode.NOT_FOUND
    assert client_404.fetch_character.await_count == 1
    get_spy.assert_not_awaited()

    # force_refresh=True with respect_negative_cache=True still bypasses fresh positive rows.
    fresh_row = _make_record(name="LiveChar", level=50, fetched_at=t0)
    positive_get_spy = AsyncMock(return_value=fresh_row)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", positive_get_spy)
    client_live = MagicMock(spec=ClassicRankClient)
    client_live.fetch_character = AsyncMock(return_value=_make_dto(name="LiveChar", level=55))
    live_res = await lookup_classicrank_character(
        name="LiveChar",
        force_refresh=True,
        respect_negative_cache=True,
        curr_time=t0 + timedelta(seconds=5),
        client=client_live,
    )
    assert live_res.source is ClassicRankLookupSource.API
    assert live_res.character.level == 55
    positive_get_spy.assert_not_awaited()

    # force_refresh=False with respect_negative_cache=False bypasses negative cache and fetches fresh data.
    client_recovered = MagicMock(spec=ClassicRankClient)
    client_recovered.fetch_character = AsyncMock(return_value=_make_dto(name="Missing", level=25))
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    recovered = await lookup_classicrank_character(
        name="Missing",
        force_refresh=False,
        respect_negative_cache=False,
        curr_time=t0 + timedelta(seconds=10),
        client=client_recovered,
    )
    assert recovered.source is ClassicRankLookupSource.API
    assert recovered.character.level == 25
    assert not get_lookup_cache_state().is_negative_cached(world="windia", lookup_key="missing")

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): c.delta for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_NEGATIVE_HIT)] == 1


async def test_lookup_classicrank_character_allow_stale_fallback_false_and_inflight_isolation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    clear_classicrank_caches()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    stale_row = _make_record(name="Asianeu", level=94, fetched_at=t0 - timedelta(hours=1))
    get_spy = AsyncMock(return_value=stale_row)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", get_spy)

    errors = (
        ClassicRankError.rate_limited(retry_after_seconds=30.0, name="Asianeu", world="windia"),
        ClassicRankError.upstream_unavailable(status_code=503, reason="down"),
        ClassicRankError.invalid_response(reason="bad_json"),
        ClassicRankError.auth_failed(status_code=401, reason="bad_key"),
    )

    # force_refresh=False with existing stale row still raises when allow_stale_fallback=False.
    for err in errors:
        client = MagicMock(spec=ClassicRankClient)
        client.fetch_character = AsyncMock(side_effect=err)
        caplog.clear()
        with (
            caplog.at_level(logging.ERROR, logger="services.classicrank.actions"),
            pytest.raises(ClassicRankError) as exc_info,
        ):
            await lookup_classicrank_character(
                name="Asianeu",
                force_refresh=False,
                allow_stale_fallback=False,
                curr_time=t0,
                client=client,
            )
        assert exc_info.value.code is err.code
        if err.code is ClassicRankErrorCode.AUTH_FAILED:
            assert any(
                rec.levelno == logging.ERROR and "stale fallback disabled" in rec.message for rec in caplog.records
            )

    # force_refresh=True with allow_stale_fallback=False skips lazy DB fallback read entirely.
    get_spy.reset_mock()
    outage_client = MagicMock(spec=ClassicRankClient)
    outage_client.fetch_character = AsyncMock(
        side_effect=ClassicRankError.upstream_unavailable(status_code=503, reason="down")
    )
    with pytest.raises(ClassicRankError) as force_exc:
        await lookup_classicrank_character(
            name="Asianeu",
            force_refresh=True,
            allow_stale_fallback=False,
            curr_time=t0,
            client=outage_client,
        )
    assert force_exc.value.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE
    get_spy.assert_not_awaited()

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): c.delta for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_ERROR)] == 5
    assert (GLOBAL_METRIC_SERVER_ID, MetricName.CLASSICRANK_LOOKUP_STALE_FALLBACK) not in counter_map

    # Concurrent allow_stale_fallback=True and False calls do NOT coalesce.
    clear_classicrank_caches()
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_outage(*, name: str, world: str):
        started.set()
        await release.wait()
        raise ClassicRankError.upstream_unavailable(status_code=503, reason="outage")

    shared_client = MagicMock(spec=ClassicRankClient)
    shared_client.fetch_character = AsyncMock(side_effect=slow_outage)

    fallback_task = asyncio.create_task(
        lookup_classicrank_character(
            name="Asianeu",
            force_refresh=True,
            allow_stale_fallback=True,
            curr_time=t0,
            client=shared_client,
        )
    )
    await started.wait()
    strict_task = asyncio.create_task(
        lookup_classicrank_character(
            name="Asianeu",
            force_refresh=True,
            allow_stale_fallback=False,
            curr_time=t0,
            client=shared_client,
        )
    )
    await asyncio.sleep(0)
    release.set()

    fallback_res = await fallback_task
    assert fallback_res.source is ClassicRankLookupSource.STALE_FALLBACK
    with pytest.raises(ClassicRankError) as strict_exc:
        await strict_task
    assert strict_exc.value.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE
    assert shared_client.fetch_character.await_count == 2

    # Two concurrent allow_stale_fallback=False calls DO coalesce into a single API request.
    clear_classicrank_caches()
    strict_started = asyncio.Event()
    strict_release = asyncio.Event()

    async def slow_success(*, name: str, world: str):
        strict_started.set()
        await strict_release.wait()
        return _make_dto(name="Asianeu", level=99)

    coalesce_client = MagicMock(spec=ClassicRankClient)
    coalesce_client.fetch_character = AsyncMock(side_effect=slow_success)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", AsyncMock(return_value=stale_row))

    s1 = asyncio.create_task(
        lookup_classicrank_character(
            name="Asianeu",
            force_refresh=True,
            allow_stale_fallback=False,
            curr_time=t0,
            client=coalesce_client,
        )
    )
    await strict_started.wait()
    s2 = asyncio.create_task(
        lookup_classicrank_character(
            name="asianeu",
            force_refresh=True,
            allow_stale_fallback=False,
            curr_time=t0,
            client=coalesce_client,
        )
    )
    await asyncio.sleep(0)
    strict_release.set()
    r1, r2 = await asyncio.gather(s1, s2)
    assert r1.source is ClassicRankLookupSource.API
    assert r2.source is ClassicRankLookupSource.API
    assert coalesce_client.fetch_character.await_count == 1
