import logging
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from data.classicrank.models import ClassicRankCharacterRecord, ClassicRankDailyHistoryRecord
from data.user_characters.models import UserCharacter
from services.classicrank import daily_levelups
from services.classicrank.client import ClassicRankClient
from services.classicrank.daily_levelups import DailyHistoryCaptureResult, capture_daily_character_history
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import (
    ClassicRankApiBatch,
    ClassicRankBatchLookupResult,
    ClassicRankCharacter,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)


def _make_character(
    *,
    name: str,
    level: int = 50,
    fame: int = 10,
    overall_rank: int | None = 100,
    world: str = "windia",
) -> ClassicRankCharacter:
    return ClassicRankCharacter(
        world=world,
        name=name,
        display_name=name,
        level=level,
        fame=fame,
        overall_rank=overall_rank,
    )


def _make_user_character(
    *,
    char_id: int,
    user_id: int,
    name: str,
    created_at: datetime,
) -> UserCharacter:
    return UserCharacter(
        id=char_id,
        user_id=user_id,
        name=name,
        normalized_name=name.strip().casefold(),
        created_at=created_at,
    )


async def test_capture_daily_character_history_empty_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)

    with pytest.raises(ValueError, match="utc_day must be a date"):
        await capture_daily_character_history(curr_time=t0, utc_day=t0)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="world"):
        await capture_daily_character_history(curr_time=t0, world="bad world!")

    get_all_mock = AsyncMock(return_value=[])
    lookup_mock = AsyncMock()
    create_histories_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", get_all_mock)
    monkeypatch.setattr(daily_levelups, "lookup_classicrank_characters", lookup_mock)
    monkeypatch.setattr(daily_levelups, "create_classicrank_daily_histories", create_histories_mock)

    result = await capture_daily_character_history(curr_time=t0)
    assert result == DailyHistoryCaptureResult(
        utc_day=date(2026, 12, 15),
        recorded_at=t0,
        total_characters=0,
        persisted_count=0,
    )
    assert result.is_complete is True
    lookup_mock.assert_not_awaited()
    create_histories_mock.assert_not_awaited()


async def test_capture_daily_character_history_dedupes_normalizes_utc_and_inserts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2026-12-14 16:00:05 PST == 2026-12-15 00:00:05 UTC.
    pst = timezone(timedelta(hours=-8))
    local_now = datetime(2026, 12, 14, 16, 0, 5, tzinfo=pst)
    expected_utc_now = local_now.astimezone(UTC)

    rows = [
        _make_user_character(char_id=1, user_id=10, name="Asianeu", created_at=expected_utc_now),
        _make_user_character(char_id=2, user_id=11, name="  ASIANEU ", created_at=expected_utc_now),
        _make_user_character(char_id=3, user_id=12, name="Dark Knight", created_at=expected_utc_now),
        _make_user_character(char_id=4, user_id=13, name="MissingHero", created_at=expected_utc_now),
        _make_user_character(char_id=5, user_id=14, name="   ", created_at=expected_utc_now),
    ]
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", AsyncMock(return_value=rows))

    asianeu_dto = _make_character(name="Asianeu", level=95, fame=221, overall_rank=1)
    lookup_mock = AsyncMock(
        return_value=ClassicRankBatchLookupResult(
            results=(
                (
                    "Asianeu",
                    ClassicRankLookupResult(
                        character=asianeu_dto,
                        fetched_at=expected_utc_now,
                        source=ClassicRankLookupSource.API,
                    ),
                ),
            ),
            missing_names=("MissingHero",),
            invalid_names=("Dark Knight",),
        )
    )
    monkeypatch.setattr(daily_levelups, "lookup_classicrank_characters", lookup_mock)

    saved_row = ClassicRankDailyHistoryRecord(
        world="windia",
        normalized_name="asianeu",
        utc_day=date(2026, 12, 15),
        level=95,
        fame=221,
        overall_rank=1,
        recorded_at=expected_utc_now,
    )
    create_histories_mock = AsyncMock(return_value=[saved_row])
    monkeypatch.setattr(daily_levelups, "create_classicrank_daily_histories", create_histories_mock)

    result = await capture_daily_character_history(curr_time=local_now, world="  WINDIA ")

    lookup_mock.assert_awaited_once_with(
        names=["Asianeu", "Dark Knight", "MissingHero"],
        world="windia",
        force_refresh=True,
        curr_time=expected_utc_now,
        client=None,
    )
    create_histories_mock.assert_awaited_once_with(
        snapshots=[asianeu_dto],
        utc_day=date(2026, 12, 15),
        recorded_at=expected_utc_now,
    )
    assert result.utc_day == date(2026, 12, 15)
    assert result.recorded_at == expected_utc_now
    assert result.total_characters == 3
    assert result.persisted_count == 1
    assert result.missing_names == ("MissingHero",)
    assert result.invalid_names == ("Dark Knight",)
    assert result.failed_names == ()
    assert result.error is None
    assert result.is_complete is True


async def test_capture_daily_character_history_chunks_by_batch_limit_and_handles_partial_outage(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    t0 = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    rows = [
        _make_user_character(char_id=idx, user_id=100 + idx, name=f"Char{idx:02d}", created_at=t0)
        for idx in range(1, 26)
    ]
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", AsyncMock(return_value=rows))

    # Exercise real lookup_classicrank_characters chunking (batch_limit=20 -> chunks of 20 and 5).
    async def fake_upsert_classicrank_characters(*, characters, curr_time: datetime, source_as_of=None):
        return [
            ClassicRankCharacterRecord(
                world=char.world,
                normalized_name=char.normalized_name,
                name=char.name,
                display_name=char.display_name,
                level=char.level,
                fame=char.fame,
                overall_rank=char.overall_rank,
                source_as_of=source_as_of,
                fetched_at=curr_time,
                created_at=curr_time,
                updated_at=curr_time,
            )
            for char in characters
        ]

    monkeypatch.setattr(
        "services.classicrank.actions.upsert_classicrank_characters",
        fake_upsert_classicrank_characters,
    )
    monkeypatch.setattr("services.classicrank.actions.get_classicrank_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr("services.classicrank.actions.delete_classicrank_characters", AsyncMock(return_value=0))

    api_client = MagicMock(spec=ClassicRankClient)
    api_client.batch_limit = 20
    first_chunk = [_make_character(name=f"Char{idx:02d}", level=50 + idx) for idx in range(1, 21)]
    second_chunk = [_make_character(name=f"Char{idx:02d}", level=50 + idx) for idx in range(21, 26)]
    api_client.fetch_characters = AsyncMock(
        side_effect=[
            ClassicRankApiBatch(characters=tuple(first_chunk), source_as_of=t0),
            ClassicRankApiBatch(characters=tuple(second_chunk), source_as_of=t0),
        ]
    )

    captured_batches: list[list[ClassicRankCharacter]] = []

    async def fake_insert_histories(*, snapshots, utc_day: date, recorded_at: datetime):
        captured_batches.append(list(snapshots))
        return [
            ClassicRankDailyHistoryRecord(
                world=snap.world,
                normalized_name=snap.normalized_name,
                utc_day=utc_day,
                level=snap.level,
                fame=snap.fame,
                overall_rank=snap.overall_rank,
                recorded_at=recorded_at,
            )
            for snap in snapshots
        ]

    monkeypatch.setattr(daily_levelups, "create_classicrank_daily_histories", fake_insert_histories)

    full_result = await capture_daily_character_history(curr_time=t0, utc_day=date(2026, 12, 16), client=api_client)
    assert api_client.fetch_characters.await_count == 2
    assert len(api_client.fetch_characters.await_args_list[0].kwargs["names"]) == 20
    assert len(api_client.fetch_characters.await_args_list[1].kwargs["names"]) == 5
    assert full_result.utc_day == date(2026, 12, 16)
    assert full_result.total_characters == 25
    assert full_result.persisted_count == 25
    assert full_result.is_complete is True
    assert len(captured_batches[0]) == 25

    # Partial outage: chunk 1 succeeds freshly, chunk 2 hits 429 rate limit returning stale fallback + error.
    stale_err = ClassicRankError.rate_limited(retry_after_seconds=30.0)
    stale_char = _make_character(name="Char21", level=40)
    partial_lookup = ClassicRankBatchLookupResult(
        results=(
            (
                "Char01",
                ClassicRankLookupResult(
                    character=_make_character(name="Char01", level=51),
                    fetched_at=t0,
                    source=ClassicRankLookupSource.API,
                ),
            ),
            (
                "Char21",
                ClassicRankLookupResult(
                    character=stale_char,
                    fetched_at=t0 - timedelta(days=1),
                    source=ClassicRankLookupSource.STALE_FALLBACK,
                ),
            ),
        ),
        failed_names=("Char22",),
        error=stale_err,
    )
    monkeypatch.setattr(daily_levelups, "lookup_classicrank_characters", AsyncMock(return_value=partial_lookup))
    captured_batches.clear()

    with caplog.at_level(logging.WARNING, logger="services.classicrank.daily_levelups"):
        partial_result = await capture_daily_character_history(curr_time=t0)

    assert len(captured_batches) == 1
    assert [snap.name for snap in captured_batches[0]] == ["Char01"]
    assert partial_result.persisted_count == 1
    assert partial_result.failed_names == ("Char22",)
    assert partial_result.error is stale_err
    assert partial_result.is_complete is False
    assert any("classicrank_rate_limited" in rec.message for rec in caplog.records)


async def test_capture_daily_character_history_handles_direct_classicrank_errors_and_empty_fresh_results(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    t0 = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    rows = [_make_user_character(char_id=1, user_id=10, name="Hero", created_at=t0)]
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", AsyncMock(return_value=rows))
    create_histories_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "create_classicrank_daily_histories", create_histories_mock)

    # All characters missing / stale only -> history write is skipped.
    monkeypatch.setattr(
        daily_levelups,
        "lookup_classicrank_characters",
        AsyncMock(
            return_value=ClassicRankBatchLookupResult(
                results=(
                    (
                        "Hero",
                        ClassicRankLookupResult(
                            character=_make_character(name="Hero"),
                            fetched_at=t0 - timedelta(days=1),
                            source=ClassicRankLookupSource.STALE_FALLBACK,
                        ),
                    ),
                ),
                error=ClassicRankError.upstream_unavailable(status_code=503),
            )
        ),
    )
    stale_only = await capture_daily_character_history(curr_time=t0)
    assert stale_only.persisted_count == 0
    assert stale_only.is_complete is False
    create_histories_mock.assert_not_awaited()

    # Direct ClassicRankError raised by lookup_classicrank_characters is captured cleanly.
    caplog.clear()
    auth_err = ClassicRankError.auth_failed(status_code=401, reason="bad_key")
    monkeypatch.setattr(daily_levelups, "lookup_classicrank_characters", AsyncMock(side_effect=auth_err))
    with caplog.at_level(logging.ERROR, logger="services.classicrank.daily_levelups"):
        auth_result = await capture_daily_character_history(curr_time=t0)
    assert auth_result.persisted_count == 0
    assert auth_result.failed_names == ("Hero",)
    assert auth_result.error is auth_err
    assert auth_result.is_complete is False
    assert any(rec.levelno == logging.ERROR and "classicrank_auth_failed" in rec.message for rec in caplog.records)
