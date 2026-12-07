import asyncio
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import data.common.clock as clock_mod
import data.common.models as models_mod
from data.common.clock import ensure_utc_datetime, freeze_time, override_clock, pin_clock, utc_now
from data.timeout.models import UserTimeout


def test_utc_now_defaults_to_current_utc_time():
    before = datetime.now(UTC)
    current = utc_now()
    after = datetime.now(UTC)

    assert current.tzinfo == UTC
    assert before <= current <= after


def test_ensure_utc_datetime_normalizes_and_validates():
    naive = datetime(2026, 12, 7, 12, 0, 0)
    pst = datetime(2026, 12, 7, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    assert ensure_utc_datetime(naive) == expected
    assert ensure_utc_datetime(naive).tzinfo == UTC
    assert ensure_utc_datetime(pst) == expected
    assert ensure_utc_datetime(pst).tzinfo == UTC
    assert ensure_utc_datetime(expected) == expected

    with pytest.raises(TypeError, match="Expected datetime"):
        ensure_utc_datetime(date(2026, 12, 7))  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Expected datetime"):
        ensure_utc_datetime("2026-12-07T12:00:00Z")  # type: ignore[arg-type]


def test_freeze_time_normalizes_supports_nesting_and_restores_on_error():
    pst = datetime(2020, 12, 7, 4, 30, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected_outer = datetime(2020, 12, 7, 12, 30, 0, tzinfo=UTC)
    inner_naive = datetime(2020, 12, 8, 0, 0, 0)
    expected_inner = datetime(2020, 12, 8, 0, 0, 0, tzinfo=UTC)

    with freeze_time(pst) as yielded_outer:
        assert yielded_outer == expected_outer
        assert utc_now() == expected_outer

        with pytest.raises(RuntimeError, match="boom"), freeze_time(inner_naive) as yielded_inner:
            assert yielded_inner == expected_inner
            assert utc_now() == expected_inner
            raise RuntimeError("boom")

        assert utc_now() == expected_outer

    restored = utc_now()
    assert restored not in {expected_outer, expected_inner}
    assert abs((restored - datetime.now(UTC)).total_seconds()) < 5


def test_override_clock_supports_dynamic_callable_and_validates_type():
    ticks = iter(
        [
            datetime(2026, 12, 7, 10, 0, 0),
            datetime(2026, 12, 7, 2, 0, 5, tzinfo=timezone(timedelta(hours=-8))),
        ]
    )

    with override_clock(lambda: next(ticks)):
        assert utc_now() == datetime(2026, 12, 7, 10, 0, 0, tzinfo=UTC)
        assert utc_now() == datetime(2026, 12, 7, 10, 0, 5, tzinfo=UTC)

    with pytest.raises(TypeError, match="clock must be callable"), override_clock("not_callable"):  # type: ignore[arg-type]
        pass


def test_pin_clock_pins_dynamic_clock_preserves_outer_freeze_and_restores():
    t1 = datetime(2026, 12, 7, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 7, 10, 0, 5, tzinfo=UTC)
    t3 = datetime(2026, 12, 7, 10, 0, 10, tzinfo=UTC)
    ticks = iter([t1, t2, t3])

    with override_clock(lambda: next(ticks)):
        with pin_clock() as pinned:
            assert pinned == t1
            assert utc_now() == t1
            assert utc_now() == t1
        assert utc_now() == t2

        with pytest.raises(RuntimeError, match="boom"), pin_clock() as errored_pin:
            assert errored_pin == t3
            assert utc_now() == t3
            raise RuntimeError("boom")

    frozen = datetime(2026, 12, 7, 15, 0, 0, tzinfo=UTC)
    with freeze_time(frozen), pin_clock() as pinned_in_freeze:
        assert pinned_in_freeze == frozen
        assert utc_now() == frozen


async def test_freeze_time_is_isolated_across_concurrent_asyncio_tasks():
    ts_a = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    ts_b = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)

    async def _task(target: datetime) -> list[datetime]:
        with freeze_time(target):
            first = utc_now()
            await asyncio.sleep(0)
            second = utc_now()
            return [first, second]

    results_a, results_b = await asyncio.gather(
        asyncio.create_task(_task(ts_a)),
        asyncio.create_task(_task(ts_b)),
    )

    assert results_a == [ts_a, ts_a]
    assert results_b == [ts_b, ts_b]
    assert utc_now().year >= 2026
    assert utc_now() not in {ts_a, ts_b}


def test_models_share_clock_and_sqlalchemy_defaults_honor_freeze_time():
    assert models_mod.utc_now is clock_mod.utc_now
    assert models_mod.ensure_utc_datetime is clock_mod.ensure_utc_datetime

    frozen = datetime(2026, 12, 7, 15, 45, 0, tzinfo=UTC)
    engine = create_engine("sqlite:///:memory:")
    try:
        UserTimeout.__table__.create(engine)
        with freeze_time(frozen), Session(engine) as session:
            timeout = UserTimeout(
                server_id=1,
                user_id=2,
                moderator_id=3,
                expires_at=frozen + timedelta(minutes=5),
            )
            session.add(timeout)
            session.commit()
            loaded = session.scalar(select(UserTimeout))
            assert loaded is not None
            assert loaded.created_at == frozen
    finally:
        engine.dispose()
