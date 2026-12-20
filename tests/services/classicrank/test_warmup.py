import asyncio
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from services.classicrank import warmup as classicrank_warmup
from services.classicrank.errors import ClassicRankError
from services.classicrank.warmup import (
    aclose_classicrank_warmups,
    cancel_classicrank_warmups,
    schedule_classicrank_warmup,
    wait_for_classicrank_warmups,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _cleanup_warmups() -> Iterator[None]:
    cancel_classicrank_warmups()
    yield
    cancel_classicrank_warmups()


async def test_schedule_classicrank_warmup_dedupes_and_forwards_world(monkeypatch: pytest.MonkeyPatch) -> None:
    warmup_mock = AsyncMock()
    monkeypatch.setattr(classicrank_warmup, "lookup_classicrank_characters", warmup_mock)

    assert schedule_classicrank_warmup(character_names=["", "   "], curr_time=NOW) is None

    task = schedule_classicrank_warmup(
        character_names=[" NightLord ", "nightlord", "Bishop", "  "],
        world="khaini",
        curr_time=NOW,
        log_context="server 123",
    )
    assert task is not None
    await wait_for_classicrank_warmups()

    warmup_mock.assert_awaited_once_with(
        names=("NightLord", "Bishop"),
        world="khaini",
        curr_time=NOW,
    )


async def test_schedule_classicrank_warmup_suppresses_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)

    # AUTH_FAILED is suppressed silently (already logged by actions.py).
    monkeypatch.setattr(
        classicrank_warmup,
        "lookup_classicrank_characters",
        AsyncMock(side_effect=ClassicRankError.auth_failed(status_code=401, reason="invalid_key")),
    )
    schedule_classicrank_warmup(character_names=["NightLord"], log_context="server 1")
    await wait_for_classicrank_warmups()
    assert caplog.records == []

    # Other ClassicRankError codes log a warning with context.
    monkeypatch.setattr(
        classicrank_warmup,
        "lookup_classicrank_characters",
        AsyncMock(side_effect=ClassicRankError.upstream_unavailable(status_code=503)),
    )
    schedule_classicrank_warmup(character_names=["NightLord"], log_context="server 2")
    await wait_for_classicrank_warmups()
    assert any("upstream_unavailable" in r.message and "server 2" in r.message for r in caplog.records)

    caplog.clear()
    # Unexpected exceptions also log a warning without propagating.
    monkeypatch.setattr(
        classicrank_warmup,
        "lookup_classicrank_characters",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    schedule_classicrank_warmup(character_names=["NightLord"], log_context="server 3")
    await wait_for_classicrank_warmups()
    assert any("Unexpected error during ClassicRank warmup (server 3)" in r.message for r in caplog.records)


async def test_cancel_and_aclose_classicrank_warmups(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = AsyncMock()
    monkeypatch.setattr(classicrank_warmup, "lookup_classicrank_characters", gate)

    task1 = schedule_classicrank_warmup(character_names=["NightLord"], curr_time=NOW)
    assert task1 is not None
    cancel_classicrank_warmups()
    await asyncio.gather(task1, return_exceptions=True)
    assert task1.cancelled()
    gate.assert_not_awaited()

    task2 = schedule_classicrank_warmup(character_names=["Bishop"], curr_time=NOW)
    assert task2 is not None
    await aclose_classicrank_warmups()
    assert task2.cancelled()
    gate.assert_not_awaited()
