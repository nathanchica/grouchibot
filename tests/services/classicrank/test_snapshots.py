import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from data.classicrank.models import ClassicRankCharacterRecord
from services.classicrank import snapshots as classicrank_snapshots
from services.classicrank.snapshots import load_cached_classicrank_characters

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


async def test_load_cached_classicrank_characters_filters_dedupes_and_uses_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = ClassicRankCharacterRecord(
        world="khaini",
        name="NightLord",
        normalized_name="nightlord",
        display_name="NightLord",
        level=165,
        fame=100,
        fetched_at=NOW,
    )
    query_mock = AsyncMock(return_value=[record])
    monkeypatch.setattr(classicrank_snapshots, "get_classicrank_characters", query_mock)

    # Empty / oversized names short-circuit without calling the query layer.
    assert await load_cached_classicrank_characters(character_names=["", "x" * 64]) == {}
    query_mock.assert_not_awaited()

    loaded = await load_cached_classicrank_characters(
        character_names=[" NightLord ", "nightlord", "x" * 64],
        world="khaini",
        log_context="rotation abc",
    )
    assert list(loaded.keys()) == ["nightlord"]
    assert loaded["nightlord"].level == 165
    query_mock.assert_awaited_once_with(
        names=["NightLord"],
        world="khaini",
        use_cache=True,
    )


async def test_load_cached_classicrank_characters_returns_empty_on_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(
        classicrank_snapshots,
        "get_classicrank_characters",
        AsyncMock(side_effect=RuntimeError("db down")),
    )

    result = await load_cached_classicrank_characters(
        character_names=["NightLord"],
        log_context="rotation xyz in server 42",
    )
    assert result == {}
    assert any("rotation xyz in server 42" in r.message for r in caplog.records)
