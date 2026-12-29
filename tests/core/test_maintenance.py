import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.maintenance import (
    DAILY_MAINTENANCE_RETRY_SECONDS,
    get_next_utc_day_delay_seconds,
    run_availability_expiration_sweep,
    run_daily_maintenance,
    run_daily_maintenance_loop,
    run_rotation_history_prune,
)

CURR_TIME = datetime(2026, 12, 11, 0, 5, 0, tzinfo=UTC)


def _never_closed() -> bool:
    return False


def test_next_utc_day_delay_seconds_targets_one_second_past_next_utc_midnight():
    started_at = datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC)

    assert get_next_utc_day_delay_seconds(started_at=started_at, finished_at=started_at) == 50401.0
    assert (
        get_next_utc_day_delay_seconds(
            started_at=started_at,
            finished_at=datetime(2026, 12, 11, 23, 45, 0, tzinfo=UTC),
        )
        == 901.0
    )

    # Never returns less than one second, even when the sweep finished after the next UTC day began.
    assert (
        get_next_utc_day_delay_seconds(
            started_at=started_at,
            finished_at=datetime(2026, 12, 12, 0, 5, 0, tzinfo=UTC),
        )
        == 1.0
    )


async def test_run_availability_expiration_sweep_skips_without_db_or_initialized_client():
    with (
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
    ):
        assert await run_availability_expiration_sweep(curr_time=CURR_TIME, connect_db=False) is False
    mock_sweep.assert_not_awaited()

    with (
        patch("core.maintenance.is_client_initialized", return_value=False),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
    ):
        assert await run_availability_expiration_sweep(curr_time=CURR_TIME, connect_db=True) is False
    mock_sweep.assert_not_awaited()


async def test_run_availability_expiration_sweep_runs_and_suppresses_failures(caplog: pytest.LogCaptureFixture):
    with (
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
    ):
        assert await run_availability_expiration_sweep(curr_time=CURR_TIME, connect_db=True) is True
    mock_sweep.assert_awaited_once_with(curr_time=CURR_TIME)

    with (
        caplog.at_level(logging.ERROR, logger="core.maintenance"),
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock(side_effect=RuntimeError("x"))),
    ):
        assert await run_availability_expiration_sweep(curr_time=CURR_TIME, connect_db=True) is False
    assert any("Background availability override expiration sweep failed" in rec.message for rec in caplog.records)


async def test_run_rotation_history_prune_skips_runs_and_suppresses_failures(caplog: pytest.LogCaptureFixture):
    with (
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()) as mock_prune,
    ):
        assert await run_rotation_history_prune(curr_time=CURR_TIME, connect_db=False) is False
    mock_prune.assert_not_awaited()

    with (
        patch("core.maintenance.is_client_initialized", return_value=False),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()) as mock_prune,
    ):
        assert await run_rotation_history_prune(curr_time=CURR_TIME, connect_db=True) is False
    mock_prune.assert_not_awaited()

    with (
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()) as mock_prune,
    ):
        assert await run_rotation_history_prune(curr_time=CURR_TIME, connect_db=True) is True
    mock_prune.assert_awaited_once_with(now_utc=CURR_TIME)

    with (
        caplog.at_level(logging.ERROR, logger="core.maintenance"),
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        assert await run_rotation_history_prune(curr_time=CURR_TIME, connect_db=True) is False
    assert any("Background rotation v2 history pruning failed" in rec.message for rec in caplog.records)


async def test_run_daily_maintenance_sweeps_then_prunes_and_still_prunes_when_sweep_fails():
    call_order: list[str] = []

    async def _sweep(**_kwargs) -> MagicMock:
        call_order.append("sweep")
        return MagicMock()

    async def _prune_rotations(**_kwargs) -> MagicMock:
        call_order.append("prune_rotations")
        return MagicMock()

    def _prune(**_kwargs) -> int:
        call_order.append("prune")
        return 1

    with (
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock(side_effect=_sweep)) as mock_sweep,
        patch(
            "core.maintenance.prune_rotation_history",
            new=AsyncMock(side_effect=_prune_rotations),
        ) as mock_prune_rotations,
        patch("core.maintenance.prune_cached_expired_user_timeouts", side_effect=_prune) as mock_prune,
    ):
        assert await run_daily_maintenance(curr_time=CURR_TIME, connect_db=True) is True
    assert call_order == ["sweep", "prune_rotations", "prune"]
    mock_sweep.assert_awaited_once_with(curr_time=CURR_TIME)
    mock_prune_rotations.assert_awaited_once_with(now_utc=CURR_TIME)
    mock_prune.assert_called_once_with(curr_time=CURR_TIME)

    # Sweep failure is suppressed and both rotation history pruning and timeout pruning still run.
    with (
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock(side_effect=RuntimeError("x"))),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()) as mock_prune_rotations,
        patch("core.maintenance.prune_cached_expired_user_timeouts") as mock_prune,
    ):
        assert await run_daily_maintenance(curr_time=CURR_TIME, connect_db=True) is False
    mock_prune_rotations.assert_awaited_once_with(now_utc=CURR_TIME)
    mock_prune.assert_called_once_with(curr_time=CURR_TIME)

    # Rotation prune failure returns False while still pruning timeouts.
    with (
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock(side_effect=RuntimeError("x"))),
        patch("core.maintenance.prune_cached_expired_user_timeouts") as mock_prune,
    ):
        assert await run_daily_maintenance(curr_time=CURR_TIME, connect_db=True) is False
    mock_prune.assert_called_once_with(curr_time=CURR_TIME)

    # No DB: DB tasks are skipped, but the in-memory prune still runs.
    with (
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()) as mock_prune_rotations,
        patch("core.maintenance.prune_cached_expired_user_timeouts") as mock_prune,
    ):
        assert await run_daily_maintenance(curr_time=CURR_TIME, connect_db=False) is False
    mock_sweep.assert_not_awaited()
    mock_prune_rotations.assert_not_awaited()
    mock_prune.assert_called_once_with(curr_time=CURR_TIME)


async def test_run_daily_maintenance_loop_schedule_and_retry(caplog: pytest.LogCaptureFixture):
    timestamps = iter(
        [
            datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 11, 10, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 12, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 12, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 12, 1, 0, 1, tzinfo=UTC),
            datetime(2026, 12, 12, 1, 0, 1, tzinfo=UTC),
        ]
    )
    sleep_delays: list[float] = []

    async def _sleep_side_effect(delay: float) -> None:
        sleep_delays.append(delay)
        if len(sleep_delays) == 3:
            raise asyncio.CancelledError

    sweep_outcomes = iter([MagicMock(), RuntimeError("db down"), MagicMock()])

    async def _sweep_side_effect(*, curr_time: datetime) -> MagicMock:
        assert curr_time.tzinfo is UTC
        outcome = next(sweep_outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with (
        caplog.at_level(logging.ERROR, logger="core.maintenance"),
        patch("core.maintenance._utc_now", side_effect=lambda: next(timestamps)),
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock(side_effect=_sweep_side_effect)),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()),
        patch("core.maintenance.prune_cached_expired_user_timeouts"),
        patch("core.maintenance._sleep", new=AsyncMock(side_effect=_sleep_side_effect)),
        pytest.raises(asyncio.CancelledError),
    ):
        await run_daily_maintenance_loop(is_closed=_never_closed, connect_db=True)

    assert sleep_delays == [50401.0, DAILY_MAINTENANCE_RETRY_SECONDS, 82800.0]
    assert any("Background availability override expiration sweep failed" in rec.message for rec in caplog.records)

    # Failure near midnight caps retry delay at time until 00:00:01 UTC rather than sleeping full retry interval.
    near_midnight_timestamps = iter(
        [
            datetime(2026, 12, 12, 23, 45, 0, tzinfo=UTC),
            datetime(2026, 12, 12, 23, 45, 0, tzinfo=UTC),
        ]
    )
    near_midnight_delays: list[float] = []

    async def _stop_after_sleep(delay: float) -> None:
        near_midnight_delays.append(delay)
        raise asyncio.CancelledError

    with (
        patch("core.maintenance._utc_now", side_effect=lambda: next(near_midnight_timestamps)),
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch(
            "core.maintenance.sweep_expired_special_availability",
            new=AsyncMock(side_effect=RuntimeError("db still down")),
        ),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()),
        patch("core.maintenance.prune_cached_expired_user_timeouts"),
        patch("core.maintenance._sleep", new=AsyncMock(side_effect=_stop_after_sleep)),
        pytest.raises(asyncio.CancelledError),
    ):
        await run_daily_maintenance_loop(is_closed=_never_closed, connect_db=True)

    assert near_midnight_delays == [901.0]


async def test_run_daily_maintenance_loop_prunes_timeouts_even_when_sweep_fails():
    for sweep in (AsyncMock(), AsyncMock(side_effect=RuntimeError("db down"))):
        timestamps = iter([CURR_TIME, CURR_TIME])
        with (
            patch("core.maintenance._utc_now", side_effect=lambda ts=timestamps: next(ts)),
            patch("core.maintenance.is_client_initialized", return_value=True),
            patch("core.maintenance.sweep_expired_special_availability", new=sweep),
            patch("core.maintenance.prune_rotation_history", new=AsyncMock()),
            patch("core.maintenance.prune_cached_expired_user_timeouts", return_value=1) as mock_prune,
            patch("core.maintenance._sleep", new=AsyncMock(side_effect=asyncio.CancelledError)),
            pytest.raises(asyncio.CancelledError),
        ):
            await run_daily_maintenance_loop(is_closed=_never_closed, connect_db=True)
        mock_prune.assert_called_once_with(curr_time=CURR_TIME)


async def test_run_daily_maintenance_loop_stops_when_closed_before_start_or_after_a_pass():
    # Already closed -> loop body never runs.
    with (
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()) as mock_rotation_prune,
        patch("core.maintenance.prune_cached_expired_user_timeouts") as mock_prune,
        patch("core.maintenance._sleep", new=AsyncMock()) as mock_sleep,
    ):
        await run_daily_maintenance_loop(is_closed=lambda: True, connect_db=True)
    mock_sweep.assert_not_awaited()
    mock_rotation_prune.assert_not_awaited()
    mock_prune.assert_not_called()
    mock_sleep.assert_not_awaited()

    # Closed during a pass -> that pass completes (sweep + prune), then the loop exits on its next check.
    closed_states = iter([False, True])
    with (
        patch("core.maintenance.is_client_initialized", return_value=True),
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()) as mock_sweep,
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()) as mock_rotation_prune,
        patch("core.maintenance.prune_cached_expired_user_timeouts") as mock_prune,
        patch("core.maintenance._sleep", new=AsyncMock()) as mock_sleep,
    ):
        await run_daily_maintenance_loop(is_closed=lambda: next(closed_states), connect_db=True)
    mock_sweep.assert_awaited_once()
    mock_rotation_prune.assert_awaited_once()
    mock_prune.assert_called_once()
    mock_sleep.assert_awaited_once()


async def test_run_daily_maintenance_peeks_before_pruning_and_notifies_expired_timeouts():
    from services.rotation_hooks import register_rotation_hook_listeners

    call_order: list[str] = []
    notified: list[tuple[int, int | None]] = []

    def _on_user_updated(user_id: int, server_id: int | None) -> None:
        call_order.append(f"notify:{server_id}:{user_id}")
        notified.append((user_id, server_id))

    def _peek(*, curr_time: datetime) -> list[tuple[int, int]]:
        assert curr_time == CURR_TIME
        call_order.append("peek")
        return [(111, 222), (333, 444)]

    def _prune(*, curr_time: datetime) -> int:
        assert curr_time == CURR_TIME
        call_order.append("prune")
        return 2

    register_rotation_hook_listeners(on_user_updated=_on_user_updated)

    with (
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()),
        patch("core.maintenance.peek_cached_expired_user_timeouts", side_effect=_peek),
        patch("core.maintenance.prune_cached_expired_user_timeouts", side_effect=_prune),
    ):
        await run_daily_maintenance(curr_time=CURR_TIME, connect_db=False)

    assert call_order == ["peek", "prune", "notify:111:222", "notify:333:444"]
    assert notified == [(222, 111), (444, 333)]

    # No expired timeouts -> no notifications.
    notified.clear()
    with (
        patch("core.maintenance.sweep_expired_special_availability", new=AsyncMock()),
        patch("core.maintenance.prune_rotation_history", new=AsyncMock()),
        patch("core.maintenance.peek_cached_expired_user_timeouts", return_value=[]),
        patch("core.maintenance.prune_cached_expired_user_timeouts", return_value=0),
    ):
        await run_daily_maintenance(curr_time=CURR_TIME, connect_db=False)
    assert notified == []
