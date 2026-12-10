import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import OperationalError

from data.classicrank.models import ClassicRankCharacterRecord
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName
from data.metrics.types import FlushUsageMetricsResult
from services.classicrank.actions import (
    clear_classicrank_service_caches,
    is_snapshot_fresh,
    lookup_classicrank_character,
    lookup_classicrank_characters_batch,
)
from services.classicrank.client import ClassicRankClient
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.types import (
    ClassicRankBatchResult,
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

    async def fake_upsert(*, record, curr_time: datetime):
        row = _make_record(
            name=record.name,
            normalized_name=record.name.casefold(),
            world=record.world,
            level=record.level,
            fame=record.fame,
            fetched_at=curr_time,
        )
        stored[(record.world, record.name.casefold())] = row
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
    res1 = await lookup_classicrank_character(name="asianeu", now=t0, client=api_client)
    assert res1.source is ClassicRankLookupSource.API
    assert res1.is_stale is False
    assert res1.character.level == 94
    assert res1.fetched_at == t0
    assert api_client.fetch_character.await_count == 1

    # 2. Within 15 min -> served from cache without API call
    res2 = await lookup_classicrank_character(name="ASIANEU", now=t0 + timedelta(minutes=10), client=api_client)
    assert res2.source is ClassicRankLookupSource.CACHE
    assert res2.is_stale is False
    assert res2.character.level == 94
    assert api_client.fetch_character.await_count == 1

    # 3. Past 15 min -> refreshed from API
    t_stale = t0 + timedelta(minutes=15)
    res3 = await lookup_classicrank_character(name="asianeu", now=t_stale, client=api_client)
    assert res3.source is ClassicRankLookupSource.API
    assert res3.character.level == 95
    assert res3.fetched_at == t_stale
    assert api_client.fetch_character.await_count == 2

    # 4. force_refresh bypasses fresh snapshot
    res4 = await lookup_classicrank_character(
        name="asianeu",
        force_refresh=True,
        now=t_stale + timedelta(seconds=10),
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
            now=t0 + timedelta(minutes=20),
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

    with pytest.raises(ClassicRankError) as exc_info:
        await lookup_classicrank_character(
            name="MissingChar",
            now=t0 + timedelta(minutes=20),
            client=client_404,
        )
    assert exc_info.value.code is ClassicRankErrorCode.NOT_FOUND
    assert client_404.fetch_character.await_count == 1

    # Second lookup hits negative cache without calling API or DB
    with pytest.raises(ClassicRankError) as neg_exc:
        await lookup_classicrank_character(
            name="missingchar",
            now=t0 + timedelta(minutes=20, seconds=5),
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
        now=t0 + timedelta(minutes=20, seconds=10),
        client=client_found,
    )
    assert recovered.source is ClassicRankLookupSource.API
    assert recovered.character.level == 12


async def test_lookup_classicrank_character_coalesces_concurrent_requests_and_caches_aliases(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    started = asyncio.Event()
    release = asyncio.Event()
    stored: dict[tuple[str, str], ClassicRankCharacterRecord] = {}

    async def fake_get(*, name: str, world: str = "windia", use_cache: bool = True):
        return stored.get((world, name.casefold()))

    async def fake_upsert(*, record, curr_time: datetime):
        row = _make_record(
            name=record.name,
            normalized_name=record.name.casefold(),
            world=record.world,
            level=record.level,
            fame=record.fame,
            fetched_at=curr_time,
        )
        stored[(record.world, record.name.casefold())] = row
        return row

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", fake_get)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", fake_upsert)

    async def slow_fetch(*, name: str, world: str):
        started.set()
        await release.wait()
        return _make_dto(name="NewName", level=100, fame=50)

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(side_effect=slow_fetch)

    t1 = asyncio.create_task(lookup_classicrank_character(name="OldName", now=t0, client=client))
    await started.wait()
    t2 = asyncio.create_task(lookup_classicrank_character(name="oldname", now=t0, client=client))
    await asyncio.sleep(0)
    release.set()

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.character.name == "NewName"
    assert r2.character.name == "NewName"
    assert client.fetch_character.await_count == 1

    # Subsequent lookup under OldName uses alias cache to find NewName cleanly in DB
    r3 = await lookup_classicrank_character(name="OldName", now=t0 + timedelta(minutes=5), client=client)
    assert r3.source is ClassicRankLookupSource.CACHE
    assert r3.character.name == "NewName"
    assert client.fetch_character.await_count == 1


async def test_lookup_classicrank_character_degrades_gracefully_on_db_errors(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    db_err = OperationalError("SELECT 1", {}, Exception("pg down"))
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(side_effect=db_err))
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", AsyncMock(side_effect=db_err))

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(return_value=_make_dto(name="Asianeu", level=94, fame=220))

    res = await lookup_classicrank_character(name="Asianeu", now=t0, client=client)
    assert res.source is ClassicRankLookupSource.API
    assert res.character.name == "Asianeu"
    assert res.fetched_at == t0


async def test_lookup_classicrank_characters_batch_mixed_and_fallback(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    fresh_alpha = _make_record(name="Alpha", fetched_at=t0 - timedelta(minutes=5))
    stale_beta = _make_record(name="Beta", level=70, fetched_at=t0 - timedelta(minutes=30))

    stored = {"alpha": fresh_alpha, "beta": stale_beta}

    async def fake_get_batch(*, names, world: str = "windia", use_cache: bool = True):
        return [stored[n.casefold()] for n in names if n.casefold() in stored]

    async def fake_upsert_batch(*, records, curr_time: datetime):
        rows = []
        for rec in records:
            row = _make_record(
                name=rec.name,
                normalized_name=rec.name.casefold(),
                world=rec.world,
                level=rec.level,
                fame=rec.fame,
                fetched_at=curr_time,
            )
            stored[row.normalized_name] = row
            rows.append(row)
        return rows

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", fake_get_batch)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_characters", fake_upsert_batch)

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_characters_batch = AsyncMock(
        return_value=ClassicRankBatchResult(
            characters=(
                _make_dto(name="Beta", level=72, fame=15),
                _make_dto(name="Gamma", level=88, fame=-2),
            ),
            source_as_of=t0,
        )
    )

    res = await lookup_classicrank_characters_batch(
        names=["Alpha", "beta", "Gamma", "Ghost", "alpha"],
        now=t0,
        client=client,
    )
    assert client.fetch_characters_batch.await_args.kwargs["names"] == ["beta", "Gamma", "Ghost"]
    assert res.get(name="alpha") is not None and res.get(name="alpha").source is ClassicRankLookupSource.CACHE
    assert res.get(name="BETA") is not None and res.get(name="BETA").character.level == 72
    assert res.get(name="gamma") is not None and res.get(name="gamma").character.fame == -2
    assert res.missing_names == ("Ghost",)
    assert res.failed_names == ()
    assert res.error is None

    # Test outage fallback: Alpha is still fresh, Beta is now stale, Delta has no row
    clear_classicrank_service_caches()
    stored["alpha"] = _make_record(name="Alpha", fetched_at=t0 + timedelta(minutes=10))
    stored.pop("gamma", None)
    outage_client = MagicMock(spec=ClassicRankClient)
    outage_client.fetch_characters_batch = AsyncMock(
        side_effect=ClassicRankError.upstream_unavailable(status_code=503, reason="outage")
    )
    outage_res = await lookup_classicrank_characters_batch(
        names=["Alpha", "Beta", "Delta"],
        now=t0 + timedelta(minutes=20),
        client=outage_client,
    )
    assert outage_res.get(name="Alpha").source is ClassicRankLookupSource.CACHE
    assert outage_res.get(name="Beta").source is ClassicRankLookupSource.STALE_FALLBACK
    assert outage_res.get(name="Beta").is_stale is True
    assert outage_res.failed_names == ("Delta",)
    assert outage_res.error is not None and outage_res.error.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE

    empty_res = await lookup_classicrank_characters_batch(names=[], now=t0, client=outage_client)
    assert empty_res.results == ()


async def test_lookup_classicrank_character_records_service_metrics(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    fresh = _make_record(name="Fresh", fetched_at=t0)
    stale = _make_record(name="Stale", fetched_at=t0 - timedelta(minutes=30))

    async def fake_get(*, name: str, world: str = "windia", use_cache: bool = True):
        if name == "fresh":
            return fresh
        if name == "stale":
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

    await lookup_classicrank_character(name="Fresh", now=t0, client=api_client)
    await lookup_classicrank_character(name="ApiChar", now=t0, client=api_client)
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="Missing", now=t0, client=api_client)
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="Missing", now=t0, client=api_client)
    await lookup_classicrank_character(name="Stale", now=t0, client=api_client)
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="ErrNoCache", now=t0, client=api_client)

    await collector.flush_once()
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
                lookup_classicrank_character(name="SlowMissing", now=t0, client=client),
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

    # Distinct max_age values do not coalesce a stale snapshot into a stricter caller
    clear_classicrank_service_caches()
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
        lookup_classicrank_character(name="Aged", max_age=timedelta(minutes=5), now=t0, client=refresh_client)
    )
    await api_started.wait()
    lenient_res = await lookup_classicrank_character(
        name="Aged",
        max_age=timedelta(minutes=15),
        now=t0,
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


async def test_force_refresh_skips_pre_api_db_lookup_and_clears_stale_aliases(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stored: dict[tuple[str, str], ClassicRankCharacterRecord] = {}

    async def fake_get(*, name: str, world: str = "windia", use_cache: bool = True):
        return stored.get((world, name.casefold()))

    async def fake_upsert(*, record, curr_time: datetime):
        row = _make_record(
            name=record.name,
            normalized_name=record.name.casefold(),
            world=record.world,
            level=record.level,
            fame=record.fame,
            fetched_at=curr_time,
        )
        stored[(record.world, record.name.casefold())] = row
        return row

    get_spy = AsyncMock(side_effect=fake_get)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", get_spy)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", fake_upsert)

    # Seed alias OldName -> NewName
    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(return_value=_make_dto(name="NewName", level=100))
    await lookup_classicrank_character(name="OldName", now=t0, client=client)
    assert get_spy.await_count == 1

    # force_refresh succeeds -> skips pre-API DB lookup completely
    client.fetch_character = AsyncMock(return_value=_make_dto(name="OldName", level=12))
    res = await lookup_classicrank_character(name="OldName", force_refresh=True, now=t0, client=client)
    assert res.source is ClassicRankLookupSource.API
    assert res.character.name == "OldName"
    assert get_spy.await_count == 1

    # Direct match cleared the old alias, so normal lookup resolves OldName directly
    cached_res = await lookup_classicrank_character(name="OldName", now=t0 + timedelta(minutes=1), client=client)
    assert cached_res.source is ClassicRankLookupSource.CACHE
    assert cached_res.character.name == "OldName"
    assert get_spy.await_count == 2

    # force_refresh outage lazily loads DB row for STALE_FALLBACK
    outage_client = MagicMock(spec=ClassicRankClient)
    outage_client.fetch_character = AsyncMock(
        side_effect=ClassicRankError.upstream_unavailable(status_code=503, reason="down")
    )
    fallback_res = await lookup_classicrank_character(
        name="OldName",
        force_refresh=True,
        now=t0 + timedelta(minutes=2),
        client=outage_client,
    )
    assert fallback_res.source is ClassicRankLookupSource.STALE_FALLBACK
    assert fallback_res.is_stale is True
    assert get_spy.await_count == 3

    # 404 clears stale alias entry
    delete_spy = AsyncMock(return_value=None)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", delete_spy)
    client_alias = MagicMock(spec=ClassicRankClient)
    client_alias.fetch_character = AsyncMock(
        side_effect=[
            _make_dto(name="RenamedTarget", level=80),
            ClassicRankError.not_found(name="AliasQuery", world="windia"),
        ]
    )
    await lookup_classicrank_character(name="AliasQuery", now=t0, client=client_alias)
    with pytest.raises(ClassicRankError) as exc_info:
        await lookup_classicrank_character(name="AliasQuery", force_refresh=True, now=t0, client=client_alias)
    assert exc_info.value.code is ClassicRankErrorCode.NOT_FOUND
    delete_spy.assert_awaited_once_with(name="AliasQuery", world="windia")
    from services.classicrank import actions as cr_actions

    assert ("windia", "aliasquery") not in cr_actions._alias_cache


async def test_batch_lookup_alias_rename_ordering_validation_fallback_and_force_refresh(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stored: dict[tuple[str, str], ClassicRankCharacterRecord] = {
        ("windia", "alpha"): _make_record(name="Alpha", level=40, fetched_at=t0 - timedelta(minutes=30)),
    }

    async def fake_get_batch(*, names, world: str = "windia", use_cache: bool = True):
        return [stored[(world, n.casefold())] for n in names if (world, n.casefold()) in stored]

    async def fake_upsert_batch(*, records, curr_time: datetime):
        rows = []
        for rec in records:
            row = _make_record(
                name=rec.name,
                normalized_name=rec.name.casefold(),
                world=rec.world,
                level=rec.level,
                fame=rec.fame,
                fetched_at=curr_time,
            )
            stored[(row.world, row.normalized_name)] = row
            rows.append(row)
        return rows

    get_batch_spy = AsyncMock(side_effect=fake_get_batch)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", get_batch_spy)
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_characters", fake_upsert_batch)

    with pytest.raises(ValueError):
        await lookup_classicrank_characters_batch(names="Asianeu")  # type: ignore[arg-type]

    # 1. Multi-item batch with a 1-to-1 rename (OldName -> NewName) + normal name (Alpha)
    client = MagicMock(spec=ClassicRankClient)
    client.fetch_characters_batch = AsyncMock(
        return_value=ClassicRankBatchResult(
            characters=(
                _make_dto(name="NewName", level=99, fame=10),
                _make_dto(name="Alpha", level=42, fame=5),
            ),
            source_as_of=t0,
        )
    )
    res1 = await lookup_classicrank_characters_batch(names=["OldName", "Alpha"], now=t0, client=client)
    assert res1.get(name="OldName") is not None and res1.get(name="OldName").character.name == "NewName"
    assert res1.get(name="Alpha") is not None and res1.get(name="Alpha").character.level == 42
    assert res1.missing_names == ()

    # Subsequent batch lookup uses cached alias for OldName -> NewName
    res2 = await lookup_classicrank_characters_batch(
        names=["OldName", "Alpha"],
        now=t0 + timedelta(minutes=2),
        client=client,
    )
    assert res2.get(name="OldName").source is ClassicRankLookupSource.CACHE
    assert res2.get(name="OldName").character.name == "NewName"
    assert client.fetch_characters_batch.await_count == 1

    # 2. Ambiguous multi-item batch with unmatched returned record does not negative-cache
    clear_classicrank_service_caches()
    ambig_client = MagicMock(spec=ClassicRankClient)
    ambig_client.fetch_characters_batch = AsyncMock(
        return_value=ClassicRankBatchResult(
            characters=(
                _make_dto(name="NewName", level=99),
                _make_dto(name="Alpha", level=42),
            ),
        )
    )
    res_ambig = await lookup_classicrank_characters_batch(
        names=["OldName", "Ghost", "Alpha"],
        now=t0,
        client=ambig_client,
    )
    assert res_ambig.missing_names == ("OldName", "Ghost")
    from services.classicrank import actions as cr_actions

    assert ("windia", "ghost") not in cr_actions._negative_cache

    # 3. missing_names preserves query order across negative cache + API misses
    clear_classicrank_service_caches()
    stored.clear()
    neg_client = MagicMock(spec=ClassicRankClient)
    neg_client.fetch_characters_batch = AsyncMock(
        side_effect=[
            ClassicRankBatchResult(characters=()),
            ClassicRankBatchResult(characters=(_make_dto(name="Found", level=10),)),
        ]
    )
    await lookup_classicrank_characters_batch(names=["NegFirst"], now=t0, client=neg_client)
    ordered_missing_res = await lookup_classicrank_characters_batch(
        names=["ApiMissing1", "NegFirst", "Found", "ApiMissing2"],
        now=t0,
        client=neg_client,
    )
    assert ordered_missing_res.missing_names == ("ApiMissing1", "NegFirst", "ApiMissing2")

    # 4. force_refresh=True skips pre-API DB lookup on success, and lazily loads DB on outage
    before_calls = get_batch_spy.await_count
    stored[("windia", "alpha")] = _make_record(name="Alpha", level=40, fetched_at=t0)
    force_client = MagicMock(spec=ClassicRankClient)
    force_client.fetch_characters_batch = AsyncMock(
        side_effect=[
            ClassicRankBatchResult(characters=(_make_dto(name="Alpha", level=43),)),
            ClassicRankError.upstream_unavailable(status_code=503, reason="down"),
        ]
    )
    force_ok = await lookup_classicrank_characters_batch(
        names=["Alpha"],
        force_refresh=True,
        now=t0,
        client=force_client,
    )
    assert force_ok.get(name="Alpha").character.level == 43
    assert get_batch_spy.await_count == before_calls

    force_fallback = await lookup_classicrank_characters_batch(
        names=["Alpha"],
        force_refresh=True,
        now=t0 + timedelta(minutes=1),
        client=force_client,
    )
    assert force_fallback.get(name="Alpha").source is ClassicRankLookupSource.STALE_FALLBACK
    assert force_fallback.get(name="Alpha").is_stale is True
    assert get_batch_spy.await_count == before_calls + 1

    # 5. ValidationError during persistence degrades gracefully and returns fresh API DTO
    from pydantic import ValidationError

    from data.classicrank.validators import ValidatedClassicRankCharacterUpsert

    try:
        ValidatedClassicRankCharacterUpsert(
            world="windia",
            name="Bad",
            display_name="Bad",
            level=-1,
            fame=0,
        )
    except ValidationError as validation_err:
        captured_validation_err = validation_err

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(side_effect=captured_validation_err),
    )
    single_api = MagicMock(spec=ClassicRankClient)
    single_api.fetch_character = AsyncMock(return_value=_make_dto(name="Resilient", level=77))
    resilient = await lookup_classicrank_character(name="Resilient", now=t0, client=single_api)
    assert resilient.source is ClassicRankLookupSource.API
    assert resilient.is_stale is False
    assert resilient.character.level == 77
    assert resilient.fetched_at == t0


async def test_confirmed_404_and_batch_missing_delete_stale_rows_safely(monkeypatch: pytest.MonkeyPatch):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    delete_spy = AsyncMock(return_value=None)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", delete_spy)

    # 1. Cold 404 (no existing DB row) does NOT trigger a delete
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    client_404 = MagicMock(spec=ClassicRankClient)
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="ColdMiss", world="windia"))
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="ColdMiss", now=t0, client=client_404)
    delete_spy.assert_not_awaited()

    # 2. Stale DB row with matching normalized_name triggers delete on 404
    stale_row = _make_record(name="DeletedChar", fetched_at=t0 - timedelta(minutes=30))
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=stale_row))
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="DeletedChar", world="windia"))
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="DeletedChar", now=t0, client=client_404)
    delete_spy.assert_awaited_once_with(name="DeletedChar", world="windia")

    # 3. Alias lookup 404 does NOT delete the alias target's DB row
    delete_spy.reset_mock()
    from services.classicrank import actions as cr_actions

    cr_actions._alias_cache[("windia", "oldalias")] = "validtarget"
    alias_target_row = _make_record(name="ValidTarget", fetched_at=t0 - timedelta(minutes=30))
    monkeypatch.setattr(
        "services.classicrank.actions.get_classicrank_character",
        AsyncMock(return_value=alias_target_row),
    )
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="OldAlias", world="windia"))
    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="OldAlias", now=t0, client=client_404)
    delete_spy.assert_not_awaited()

    # 4. DB error during delete degrades gracefully and still raises NOT_FOUND
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=stale_row))
    monkeypatch.setattr(
        "services.classicrank.actions.delete_classicrank_character",
        AsyncMock(side_effect=OperationalError("DELETE", {}, Exception("pg down"))),
    )
    client_404.fetch_character = AsyncMock(side_effect=ClassicRankError.not_found(name="DeletedChar2", world="windia"))
    with pytest.raises(ClassicRankError) as exc_info:
        await lookup_classicrank_character(name="DeletedChar2", force_refresh=True, now=t0, client=client_404)
    assert exc_info.value.code is ClassicRankErrorCode.NOT_FOUND

    # 5. Batch lookup deletes only confirmed missing stale rows (and skips cold missing / ambiguous unmatched)
    clear_classicrank_service_caches()
    batch_delete_spy = AsyncMock(return_value=None)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", batch_delete_spy)
    stale_gone = _make_record(name="GoneChar", fetched_at=t0 - timedelta(minutes=30))
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[stale_gone]))
    batch_client = MagicMock(spec=ClassicRankClient)
    batch_client.fetch_characters_batch = AsyncMock(return_value=ClassicRankBatchResult(characters=()))
    batch_res = await lookup_classicrank_characters_batch(
        names=["GoneChar", "NeverExisted"],
        now=t0,
        client=batch_client,
    )
    assert batch_res.missing_names == ("GoneChar", "NeverExisted")
    batch_delete_spy.assert_awaited_once_with(name="GoneChar", world="windia")

    # force_refresh batch deletes confirmed missing
    batch_delete_spy.reset_mock()
    force_res = await lookup_classicrank_characters_batch(
        names=["ForceGone"],
        force_refresh=True,
        now=t0,
        client=batch_client,
    )
    assert force_res.missing_names == ("ForceGone",)
    batch_delete_spy.assert_awaited_once_with(name="ForceGone", world="windia")

    # Ambiguous batch (unmatched returned record) skips delete
    clear_classicrank_service_caches()
    batch_delete_spy.reset_mock()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[stale_gone]))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_characters",
        AsyncMock(return_value=[_make_record(name="OtherChar", fetched_at=t0)]),
    )
    batch_client.fetch_characters_batch = AsyncMock(
        return_value=ClassicRankBatchResult(characters=(_make_dto(name="OtherChar"),))
    )
    ambig_res = await lookup_classicrank_characters_batch(
        names=["GoneChar", "Ghost"],
        now=t0,
        client=batch_client,
    )
    assert ambig_res.missing_names == ("GoneChar", "Ghost")
    batch_delete_spy.assert_not_awaited()


async def test_auth_failed_logs_error_and_serves_stale_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    stale_row = _make_record(name="Asianeu", fetched_at=t0 - timedelta(minutes=30))
    auth_err = ClassicRankError.auth_failed(status_code=401, reason="invalid_api_key")

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(side_effect=auth_err)
    client.fetch_characters_batch = AsyncMock(side_effect=auth_err)

    # 1. Single lookup with stale fallback logs ERROR and returns STALE_FALLBACK
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=stale_row))
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="services.classicrank.actions"):
        fallback = await lookup_classicrank_character(name="Asianeu", now=t0, client=client)
    assert fallback.source is ClassicRankLookupSource.STALE_FALLBACK
    assert fallback.is_stale is True
    assert any(rec.levelno == logging.ERROR and "authentication failed" in rec.message for rec in caplog.records)

    # 2. Single lookup without stale snapshot logs ERROR and raises AUTH_FAILED
    clear_classicrank_service_caches()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    caplog.clear()
    with (
        caplog.at_level(logging.ERROR, logger="services.classicrank.actions"),
        pytest.raises(ClassicRankError) as exc_info,
    ):
        await lookup_classicrank_character(name="Asianeu", now=t0, client=client)
    assert exc_info.value.code is ClassicRankErrorCode.AUTH_FAILED
    assert any(rec.levelno == logging.ERROR and "authentication failed" in rec.message for rec in caplog.records)

    # 3. Batch lookup logs ERROR and serves stale fallback where available
    clear_classicrank_service_caches()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[stale_row]))
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="services.classicrank.actions"):
        batch_res = await lookup_classicrank_characters_batch(names=["Asianeu", "NoCache"], now=t0, client=client)
    assert batch_res.get(name="Asianeu").source is ClassicRankLookupSource.STALE_FALLBACK
    assert batch_res.failed_names == ("NoCache",)
    assert batch_res.error is not None and batch_res.error.code is ClassicRankErrorCode.AUTH_FAILED
    assert any(rec.levelno == logging.ERROR and "authentication failed" in rec.message for rec in caplog.records)


async def test_clear_caches_prevents_inflight_tasks_from_mutating_negative_or_alias_caches(
    monkeypatch: pytest.MonkeyPatch,
):
    from services.classicrank import actions as cr_actions

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(side_effect=lambda *, record, curr_time: _make_record(name=record.name, fetched_at=curr_time)),
    )

    # 1. In-flight 404 cleared before completion must not populate _negative_cache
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

    client_404 = MagicMock(spec=ClassicRankClient)
    client_404.fetch_character = AsyncMock(side_effect=slow_404)

    t_404 = asyncio.create_task(lookup_classicrank_character(name="Vanish", now=t0, client=client_404))
    await not_found_started.wait()
    clear_classicrank_service_caches()
    not_found_release.set()

    with pytest.raises(ClassicRankError) as exc_404:
        await t_404
    assert exc_404.value.code is ClassicRankErrorCode.NOT_FOUND
    assert ("windia", "vanish") not in cr_actions._negative_cache

    with pytest.raises(ClassicRankError):
        await lookup_classicrank_character(name="Vanish", now=t0, client=client_404)
    assert client_404.fetch_character.await_count == 2

    # 2. In-flight rename cleared before completion must not populate _alias_cache
    clear_classicrank_service_caches()
    rename_started = asyncio.Event()
    rename_release = asyncio.Event()
    rename_calls = 0

    async def slow_rename(*, name: str, world: str):
        nonlocal rename_calls
        rename_calls += 1
        rename_started.set()
        await rename_release.wait()
        return _make_dto(name="NewAlias" if rename_calls == 1 else "OldAlias", level=99)

    client_alias = MagicMock(spec=ClassicRankClient)
    client_alias.fetch_character = AsyncMock(side_effect=slow_rename)

    t_alias = asyncio.create_task(lookup_classicrank_character(name="OldAlias", now=t0, client=client_alias))
    await rename_started.wait()
    clear_classicrank_service_caches()
    rename_release.set()

    alias_res = await t_alias
    assert alias_res.character.name == "NewAlias"
    assert ("windia", "oldalias") not in cr_actions._alias_cache

    # 3. In-flight batch rename & miss cleared before completion must not populate _alias_cache or _negative_cache
    clear_classicrank_service_caches()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_characters",
        AsyncMock(
            side_effect=lambda *, records, curr_time: [
                _make_record(name=rec.name, fetched_at=curr_time) for rec in records
            ]
        ),
    )
    batch_started = asyncio.Event()
    batch_release = asyncio.Event()

    async def slow_batch_rename(*, names, world: str):
        batch_started.set()
        await batch_release.wait()
        return ClassicRankBatchResult(characters=(_make_dto(name="BatchNew"),))

    batch_client = MagicMock(spec=ClassicRankClient)
    batch_client.fetch_characters_batch = AsyncMock(side_effect=slow_batch_rename)

    t_batch_rename = asyncio.create_task(
        lookup_classicrank_characters_batch(names=["BatchOld"], now=t0, client=batch_client)
    )
    await batch_started.wait()
    clear_classicrank_service_caches()
    batch_release.set()
    batch_rename_res = await t_batch_rename
    assert batch_rename_res.get(name="BatchOld").character.name == "BatchNew"
    assert ("windia", "batchold") not in cr_actions._alias_cache

    batch_miss_started = asyncio.Event()
    batch_miss_release = asyncio.Event()

    async def slow_batch_miss(*, names, world: str):
        batch_miss_started.set()
        await batch_miss_release.wait()
        return ClassicRankBatchResult(characters=())

    batch_client.fetch_characters_batch = AsyncMock(side_effect=slow_batch_miss)
    t_batch_miss = asyncio.create_task(
        lookup_classicrank_characters_batch(names=["BatchGhost"], now=t0, client=batch_client)
    )
    await batch_miss_started.wait()
    clear_classicrank_service_caches()
    batch_miss_release.set()
    batch_miss_res = await t_batch_miss
    assert batch_miss_res.missing_names == ("BatchGhost",)
    assert ("windia", "batchghost") not in cr_actions._negative_cache


async def test_single_flight_respects_explicit_now_and_client_and_coalesces_default_now(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    boundary_row = _make_record(
        name="Boundary",
        level=50,
        fetched_at=t0 - timedelta(minutes=15) + timedelta(seconds=1),
    )

    db_started = asyncio.Event()
    db_release = asyncio.Event()
    db_calls = 0

    async def slow_get(*, name: str, world: str = "windia", use_cache: bool = True):
        nonlocal db_calls
        db_calls += 1
        if db_calls == 1:
            db_started.set()
            await db_release.wait()
        return boundary_row

    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", slow_get)
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(
            side_effect=lambda *, record, curr_time: _make_record(
                name=record.name, level=record.level, fetched_at=curr_time
            )
        ),
    )

    api_client = MagicMock(spec=ClassicRankClient)
    api_client.fetch_character = AsyncMock(return_value=_make_dto(name="Boundary", level=51))

    # Caller 1 is just within TTL at t0; caller 2 is just past TTL at t0 + 2s
    fresh_task = asyncio.create_task(lookup_classicrank_character(name="Boundary", now=t0, client=api_client))
    await db_started.wait()
    stale_task = asyncio.create_task(
        lookup_classicrank_character(name="Boundary", now=t0 + timedelta(seconds=2), client=api_client)
    )
    await asyncio.sleep(0)
    db_release.set()

    fresh_res, stale_res = await asyncio.gather(fresh_task, stale_task)
    assert fresh_res.source is ClassicRankLookupSource.CACHE
    assert fresh_res.character.level == 50
    assert stale_res.source is ClassicRankLookupSource.API
    assert stale_res.character.level == 51
    assert api_client.fetch_character.await_count == 1

    # Distinct clients do not coalesce
    clear_classicrank_service_caches()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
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

    t_c1 = asyncio.create_task(lookup_classicrank_character(name="ClientSplit", now=t0, client=client1))
    await c1_started.wait()
    res_c2 = await lookup_classicrank_character(name="ClientSplit", now=t0, client=client2)
    c1_release.set()
    res_c1 = await t_c1
    assert res_c1.character.level == 10
    assert res_c2.character.level == 20
    assert client1.fetch_character.await_count == 1
    assert client2.fetch_character.await_count == 1

    # Concurrent callers omitting `now` (now=None) with the same client still coalesce
    clear_classicrank_service_caches()
    default_started = asyncio.Event()
    default_release = asyncio.Event()

    async def slow_default_now(*, name: str, world: str):
        default_started.set()
        await default_release.wait()
        return _make_dto(name="Coalesced", level=77)

    shared_client = MagicMock(spec=ClassicRankClient)
    shared_client.fetch_character = AsyncMock(side_effect=slow_default_now)

    t_def1 = asyncio.create_task(lookup_classicrank_character(name="Coalesced", client=shared_client))
    await default_started.wait()
    t_def2 = asyncio.create_task(lookup_classicrank_character(name="coalesced", client=shared_client))
    await asyncio.sleep(0)
    default_release.set()

    def_r1, def_r2 = await asyncio.gather(t_def1, t_def2)
    assert def_r1.character.level == 77
    assert def_r2.character.level == 77
    assert shared_client.fetch_character.await_count == 1


async def test_batch_lookup_coalesces_concurrent_requests_and_respects_context_and_timeouts(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_characters",
        AsyncMock(
            side_effect=lambda *, records, curr_time: [
                _make_record(name=rec.name, level=rec.level, fetched_at=curr_time) for rec in records
            ]
        ),
    )

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_batch(*, names, world: str):
        started.set()
        await release.wait()
        return ClassicRankBatchResult(
            characters=(
                _make_dto(name="Alpha", level=50),
                _make_dto(name="Beta", level=60),
            ),
            source_as_of=t0,
        )

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_characters_batch = AsyncMock(side_effect=slow_batch)

    t1 = asyncio.create_task(
        lookup_classicrank_characters_batch(names=["Alpha", "Ghost", "Beta"], now=t0, client=client)
    )
    await started.wait()
    t2 = asyncio.create_task(
        lookup_classicrank_characters_batch(names=["beta", "ALPHA", "ghost"], now=t0, client=client)
    )
    await asyncio.sleep(0)
    release.set()

    res1, res2 = await asyncio.gather(t1, t2)
    assert client.fetch_characters_batch.await_count == 1
    assert [name for name, _ in res1.results] == ["Alpha", "Beta"]
    assert res1.missing_names == ("Ghost",)
    assert [name for name, _ in res2.results] == ["beta", "ALPHA"]
    assert res2.missing_names == ("ghost",)

    # One waiter timing out does not cancel another waiter, and late unexpected error does not leak
    clear_classicrank_service_caches()
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    try:
        err_started = asyncio.Event()
        err_release = asyncio.Event()

        async def slow_boom(*, names, world: str):
            err_started.set()
            await err_release.wait()
            raise RuntimeError("boom")

        boom_client = MagicMock(spec=ClassicRankClient)
        boom_client.fetch_characters_batch = AsyncMock(side_effect=slow_boom)

        waiter1 = asyncio.create_task(
            asyncio.wait_for(
                lookup_classicrank_characters_batch(names=["One", "Two"], now=t0, client=boom_client),
                timeout=0.01,
            )
        )
        await err_started.wait()
        waiter2 = asyncio.create_task(
            lookup_classicrank_characters_batch(names=["two", "one"], now=t0, client=boom_client)
        )
        with pytest.raises(TimeoutError):
            await waiter1

        err_release.set()
        with pytest.raises(RuntimeError, match="boom"):
            await waiter2
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert loop_errors == []
        assert boom_client.fetch_characters_batch.await_count == 1
    finally:
        loop.set_exception_handler(previous_handler)

    # Distinct max_age, distinct explicit now, or distinct client do not coalesce
    clear_classicrank_service_caches()
    ctx_started = asyncio.Event()
    ctx_release = asyncio.Event()

    primary_calls = 0

    async def slow_primary(*, names, world: str):
        nonlocal primary_calls
        primary_calls += 1
        if primary_calls == 1:
            ctx_started.set()
            await ctx_release.wait()
        return ClassicRankBatchResult(characters=(_make_dto(name="Alpha", level=10),))

    primary_client = MagicMock(spec=ClassicRankClient)
    primary_client.fetch_characters_batch = AsyncMock(side_effect=slow_primary)
    secondary_client = MagicMock(spec=ClassicRankClient)
    secondary_client.fetch_characters_batch = AsyncMock(
        return_value=ClassicRankBatchResult(characters=(_make_dto(name="Alpha", level=99),))
    )

    t_base = asyncio.create_task(
        lookup_classicrank_characters_batch(
            names=["Alpha"],
            max_age=timedelta(minutes=15),
            now=t0,
            client=primary_client,
        )
    )
    await ctx_started.wait()

    res_diff_ttl = await lookup_classicrank_characters_batch(
        names=["Alpha"],
        max_age=timedelta(minutes=5),
        now=t0,
        client=primary_client,
    )
    res_diff_now = await lookup_classicrank_characters_batch(
        names=["Alpha"],
        max_age=timedelta(minutes=15),
        now=t0 + timedelta(seconds=1),
        client=primary_client,
    )
    res_diff_client = await lookup_classicrank_characters_batch(
        names=["Alpha"],
        max_age=timedelta(minutes=15),
        now=t0,
        client=secondary_client,
    )
    ctx_release.set()
    res_base = await t_base

    assert res_base.get(name="Alpha").character.level == 10
    assert res_diff_ttl.get(name="Alpha").character.level == 10
    assert res_diff_now.get(name="Alpha").character.level == 10
    assert res_diff_client.get(name="Alpha").character.level == 99
    assert primary_client.fetch_characters_batch.await_count == 3
    assert secondary_client.fetch_characters_batch.await_count == 1


async def test_batch_lookup_handles_api_not_found_as_missing_with_cleanup(monkeypatch: pytest.MonkeyPatch):
    from services.classicrank import actions as cr_actions

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    fresh_row = _make_record(name="Fresh", level=30, fetched_at=t0 - timedelta(minutes=2))
    gone_row = _make_record(name="GoneChar", level=40, fetched_at=t0 - timedelta(minutes=30))
    alias_target_row = _make_record(name="ValidTarget", level=50, fetched_at=t0 - timedelta(minutes=30))
    stored = {
        "fresh": fresh_row,
        "gonechar": gone_row,
        "validtarget": alias_target_row,
    }
    cr_actions._alias_cache[("windia", "oldalias")] = "validtarget"

    async def fake_get_batch(*, names, world: str = "windia", use_cache: bool = True):
        return [stored[n.casefold()] for n in names if n.casefold() in stored]

    delete_spy = AsyncMock(return_value=None)
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", fake_get_batch)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", delete_spy)

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_characters_batch = AsyncMock(
        side_effect=ClassicRankError.not_found(name="", world="windia"),
    )

    res = await lookup_classicrank_characters_batch(
        names=["Fresh", "GoneChar", "ColdGhost", "OldAlias"],
        now=t0,
        client=client,
    )
    assert res.get(name="Fresh") is not None
    assert res.get(name="Fresh").source is ClassicRankLookupSource.CACHE
    assert res.missing_names == ("GoneChar", "ColdGhost", "OldAlias")
    assert res.failed_names == ()
    assert res.error is None
    assert ("windia", "gonechar") in cr_actions._negative_cache
    assert ("windia", "coldghost") in cr_actions._negative_cache
    assert ("windia", "oldalias") in cr_actions._negative_cache
    assert ("windia", "oldalias") not in cr_actions._alias_cache
    delete_spy.assert_awaited_once_with(name="GoneChar", world="windia")

    # force_refresh=True also treats batch NOT_FOUND as missing with negative-cache & stale cleanup
    clear_classicrank_service_caches()
    delete_spy.reset_mock()
    force_res = await lookup_classicrank_characters_batch(
        names=["ForceGone"],
        force_refresh=True,
        now=t0,
        client=client,
    )
    assert force_res.missing_names == ("ForceGone",)
    assert force_res.failed_names == ()
    assert force_res.error is None
    assert ("windia", "forcegone") in cr_actions._negative_cache
    delete_spy.assert_awaited_once_with(name="ForceGone", world="windia")


async def test_force_refresh_coalesces_concurrent_single_and_batch_lookups_without_mixing_normal(
    monkeypatch: pytest.MonkeyPatch,
):
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    fresh_single = _make_record(name="Asianeu", level=50, fetched_at=t0)
    monkeypatch.setattr(
        "services.classicrank.actions.get_classicrank_character",
        AsyncMock(return_value=fresh_single),
    )
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_character",
        AsyncMock(
            side_effect=lambda *, record, curr_time: _make_record(
                name=record.name, level=record.level, fetched_at=curr_time
            )
        ),
    )

    force_started = asyncio.Event()
    force_release = asyncio.Event()
    force_calls = 0

    async def slow_force_single(*, name: str, world: str):
        nonlocal force_calls
        force_calls += 1
        if force_calls == 1:
            force_started.set()
            await force_release.wait()
        return _make_dto(name="Asianeu", level=59 + force_calls)

    single_client = MagicMock(spec=ClassicRankClient)
    single_client.fetch_character = AsyncMock(side_effect=slow_force_single)

    t_force1 = asyncio.create_task(
        lookup_classicrank_character(
            name="Asianeu",
            force_refresh=True,
            max_age=timedelta(minutes=5),
            now=t0,
            client=single_client,
        )
    )
    await force_started.wait()
    t_force2 = asyncio.create_task(
        lookup_classicrank_character(
            name="asianeu",
            force_refresh=True,
            max_age=timedelta(minutes=15),
            now=t0,
            client=single_client,
        )
    )

    # Normal lookup does not coalesce onto an in-flight force_refresh lookup
    normal_res = await lookup_classicrank_character(
        name="Asianeu",
        force_refresh=False,
        now=t0,
        client=single_client,
    )
    assert normal_res.source is ClassicRankLookupSource.CACHE
    assert normal_res.character.level == 50

    force_release.set()
    f1, f2 = await asyncio.gather(t_force1, t_force2)
    assert f1.source is ClassicRankLookupSource.API
    assert f1.character.level == 60
    assert f2.source is ClassicRankLookupSource.API
    assert f2.character.level == 60
    assert single_client.fetch_character.await_count == 1

    # Reverse direction: force_refresh=True does not coalesce onto an in-flight normal lookup
    clear_classicrank_service_caches()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    norm_started = asyncio.Event()
    norm_release = asyncio.Event()
    norm_calls = 0

    async def slow_norm_first(*, name: str, world: str):
        nonlocal norm_calls
        norm_calls += 1
        if norm_calls == 1:
            norm_started.set()
            await norm_release.wait()
            return _make_dto(name="Split", level=10)
        return _make_dto(name="Split", level=20)

    rev_client = MagicMock(spec=ClassicRankClient)
    rev_client.fetch_character = AsyncMock(side_effect=slow_norm_first)

    t_norm = asyncio.create_task(
        lookup_classicrank_character(name="Split", force_refresh=False, now=t0, client=rev_client)
    )
    await norm_started.wait()
    res_forced = await lookup_classicrank_character(
        name="Split",
        force_refresh=True,
        now=t0,
        client=rev_client,
    )
    norm_release.set()
    res_norm = await t_norm
    assert res_norm.character.level == 10
    assert res_forced.character.level == 20
    assert rev_client.fetch_character.await_count == 2

    # Batch force_refresh coalesces concurrent forced batches without mixing with normal batches
    clear_classicrank_service_caches()
    fresh_alpha = _make_record(name="Alpha", level=40, fetched_at=t0)
    fresh_beta = _make_record(name="Beta", level=41, fetched_at=t0)
    monkeypatch.setattr(
        "services.classicrank.actions.get_classicrank_characters",
        AsyncMock(return_value=[fresh_alpha, fresh_beta]),
    )
    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_characters",
        AsyncMock(
            side_effect=lambda *, records, curr_time: [
                _make_record(name=rec.name, level=rec.level, fetched_at=curr_time) for rec in records
            ]
        ),
    )

    batch_started = asyncio.Event()
    batch_release = asyncio.Event()
    batch_calls = 0

    async def slow_force_batch(*, names, world: str):
        nonlocal batch_calls
        batch_calls += 1
        if batch_calls == 1:
            batch_started.set()
            await batch_release.wait()
        return ClassicRankBatchResult(
            characters=(
                _make_dto(name="Alpha", level=50),
                _make_dto(name="Beta", level=51),
            ),
            source_as_of=t0,
        )

    batch_client = MagicMock(spec=ClassicRankClient)
    batch_client.fetch_characters_batch = AsyncMock(side_effect=slow_force_batch)

    tb1 = asyncio.create_task(
        lookup_classicrank_characters_batch(
            names=["Alpha", "Beta"],
            force_refresh=True,
            max_age=timedelta(minutes=5),
            now=t0,
            client=batch_client,
        )
    )
    await batch_started.wait()
    tb2 = asyncio.create_task(
        lookup_classicrank_characters_batch(
            names=["beta", "ALPHA"],
            force_refresh=True,
            max_age=timedelta(minutes=15),
            now=t0,
            client=batch_client,
        )
    )

    tb_normal = await lookup_classicrank_characters_batch(
        names=["Alpha", "Beta"],
        force_refresh=False,
        now=t0,
        client=batch_client,
    )
    assert tb_normal.get(name="Alpha").source is ClassicRankLookupSource.CACHE
    assert tb_normal.get(name="Alpha").character.level == 40

    batch_release.set()
    rb1, rb2 = await asyncio.gather(tb1, tb2)
    assert batch_client.fetch_characters_batch.await_count == 1
    assert [name for name, _ in rb1.results] == ["Alpha", "Beta"]
    assert rb1.get(name="Alpha").character.level == 50
    assert [name for name, _ in rb2.results] == ["beta", "ALPHA"]
    assert rb2.get(name="beta").character.level == 51


async def test_clear_caches_prevents_inflight_tasks_from_persisting_or_repopulating_l1(
    monkeypatch: pytest.MonkeyPatch,
):
    from contextlib import asynccontextmanager

    from data import client as db_client
    from data.classicrank import executors as cr_executors
    from data.classicrank.cache import peek_cached_classicrank_character

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    # 1. Single lookup cleared during fetch skips upsert_classicrank_character and delete_classicrank_character
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_character", AsyncMock(return_value=None))
    upsert_spy = AsyncMock()
    delete_spy = AsyncMock()
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_character", upsert_spy)
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_character", delete_spy)

    api_started = asyncio.Event()
    api_release = asyncio.Event()

    async def slow_fetch(*, name: str, world: str):
        api_started.set()
        await api_release.wait()
        return _make_dto(name=name, level=88)

    client = MagicMock(spec=ClassicRankClient)
    client.fetch_character = AsyncMock(side_effect=slow_fetch)

    t_lookup = asyncio.create_task(lookup_classicrank_character(name="StalePersist", now=t0, client=client))
    await api_started.wait()
    clear_classicrank_service_caches()
    api_release.set()
    res = await t_lookup
    assert res.character.name == "StalePersist"
    assert res.character.level == 88
    upsert_spy.assert_not_awaited()

    # 2. Single 404 (force_refresh=True) cleared during fetch skips delete_classicrank_character
    clear_classicrank_service_caches()
    err_started = asyncio.Event()
    err_release = asyncio.Event()

    async def slow_404(*, name: str, world: str):
        err_started.set()
        await err_release.wait()
        raise ClassicRankError.not_found(name=name, world=world)

    client.fetch_character = AsyncMock(side_effect=slow_404)
    t_404 = asyncio.create_task(
        lookup_classicrank_character(name="NoDelete", force_refresh=True, now=t0, client=client)
    )
    await err_started.wait()
    clear_classicrank_service_caches()
    err_release.set()
    with pytest.raises(ClassicRankError) as exc_404:
        await t_404
    assert exc_404.value.code is ClassicRankErrorCode.NOT_FOUND
    delete_spy.assert_not_awaited()

    # 3. Batch lookup cleared during fetch skips upsert_classicrank_characters and delete_classicrank_character
    clear_classicrank_service_caches()
    batch_upsert_spy = AsyncMock()
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr("services.classicrank.actions.upsert_classicrank_characters", batch_upsert_spy)

    batch_started = asyncio.Event()
    batch_release = asyncio.Event()

    async def slow_batch(*, names, world: str):
        batch_started.set()
        await batch_release.wait()
        return ClassicRankBatchResult(characters=(_make_dto(name="BatchKeep", level=75),))

    client.fetch_characters_batch = AsyncMock(side_effect=slow_batch)
    t_batch = asyncio.create_task(
        lookup_classicrank_characters_batch(
            names=["BatchKeep", "BatchMissing"],
            force_refresh=True,
            now=t0,
            client=client,
        )
    )
    await batch_started.wait()
    clear_classicrank_service_caches()
    batch_release.set()
    batch_res = await t_batch
    assert batch_res.get(name="BatchKeep").character.level == 75
    assert batch_res.missing_names == ("BatchMissing",)
    batch_upsert_spy.assert_not_awaited()
    delete_spy.assert_not_awaited()

    # 4. End-to-end with real upsert_classicrank_character: clearing during API or DB write leaves L1 empty
    clear_classicrank_service_caches()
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

    async def _slow_tx_upsert(*, session, record, curr_time: datetime):
        tx_started.set()
        await tx_release.wait()
        return _make_record(name=record.name, level=record.level, fetched_at=curr_time)

    tx_upsert_spy = AsyncMock(side_effect=_slow_tx_upsert)
    monkeypatch.setattr(cr_executors, "upsert_classicrank_character_row", tx_upsert_spy)

    e2e_client = MagicMock(spec=ClassicRankClient)
    e2e_client.fetch_character = AsyncMock(return_value=_make_dto(name="L1Safe", level=91))

    t_e2e = asyncio.create_task(lookup_classicrank_character(name="L1Safe", now=t0, client=e2e_client))
    await tx_started.wait()
    clear_classicrank_service_caches()
    tx_release.set()
    e2e_res = await t_e2e
    assert e2e_res.character.level == 91
    assert tx_upsert_spy.await_count == 1
    assert peek_cached_classicrank_character(world="windia", normalized_name="l1safe") == (False, None)
