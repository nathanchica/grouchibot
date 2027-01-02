import asyncio
import logging
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from PIL import Image

from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankDailyHistoryRecord,
    DailyLevelupPostRecord,
)
from data.daily_levelup.models import ServerDailyLevelupConfig, ServerDailyLevelupRole
from data.user_characters.models import UserCharacter
from domain.classicrank.constants import CLASSICRANK_SITE_URL
from domain.classicrank.errors import ClassicRankError
from domain.classicrank.models import (
    ClassicRankApiBatch,
    ClassicRankBatchLookupResult,
    ClassicRankCharacter,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from domain.daily_levelup.constants import DEFAULT_DAILY_LEVELUP_MESSAGE
from domain.daily_levelup.models import DailyHistoryCaptureResult, DailyLevelupPostStatus, RegisteredCharacterEntry
from services.classicrank import daily_levelups
from services.classicrank.client import ClassicRankClient
from services.classicrank.daily_levelup_types import DailyLevelupPostResult, DailyLevelupPreview
from services.classicrank.daily_levelups import (
    DAILY_LEVELUP_STREAK_CAP,
    build_daily_levelup_preview,
    capture_daily_character_history,
    collect_registered_character_entries,
    collect_registered_character_keys,
    collect_streak_candidate_keys,
    compute_character_levelup_streak,
    compute_guild_daily_levelups,
    post_guild_daily_levelups,
)
from tests.views.helpers import rgba_pixel
from utils.lock import KeyedAsyncLock
from views.card_image import COLOR_CARD_HEADER_BG
from views.classicrank.levelup_image import (
    DAILY_LEVELUP_EMBED_TITLE,
    DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH,
    DailyLevelUpAccentEdge,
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
        await capture_daily_character_history(curr_time=t0, utc_day=t0)
    with pytest.raises(ValueError, match="utc_day must be a date"):
        await capture_daily_character_history(
            curr_time=t0,
            utc_day="2026-12-15",  # type: ignore[arg-type]
        )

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
    assert partial_result.failed_names == ("Char21", "Char22")
    assert partial_result.error is stale_err
    assert partial_result.is_complete is False
    assert any("classicrank_rate_limited" in rec.message and "failed=2" in rec.message for rec in caplog.records)


async def test_capture_daily_character_history_targets_character_names_and_marks_all_stale_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC)
    get_all_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", get_all_mock)

    with pytest.raises(ValueError, match="character_names"):
        await capture_daily_character_history(curr_time=t0, character_names="Hero")

    empty_res = await capture_daily_character_history(curr_time=t0, character_names=["   ", "x" * 80])
    assert empty_res.total_characters == 0
    assert empty_res.persisted_count == 0
    assert empty_res.is_complete is True
    get_all_mock.assert_not_awaited()

    # Full stale-fallback outage (where batch_result.failed_names is empty) still marks stale names as failed.
    stale_err = ClassicRankError.upstream_unavailable(status_code=503)
    stale_lookup = ClassicRankBatchLookupResult(
        results=(
            (
                "Hero",
                ClassicRankLookupResult(
                    character=_make_character(name="Hero", level=50),
                    fetched_at=t0 - timedelta(days=1),
                    source=ClassicRankLookupSource.STALE_FALLBACK,
                ),
            ),
        ),
        failed_names=(),
        error=stale_err,
    )
    lookup_mock = AsyncMock(return_value=stale_lookup)
    create_histories_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "lookup_classicrank_characters", lookup_mock)
    monkeypatch.setattr(daily_levelups, "create_classicrank_daily_histories", create_histories_mock)

    targeted_res = await capture_daily_character_history(
        curr_time=t0,
        character_names=["  Hero ", "hero"],
    )
    get_all_mock.assert_not_awaited()
    lookup_mock.assert_awaited_once_with(
        names=["Hero"],
        world="windia",
        force_refresh=True,
        curr_time=t0,
        client=None,
    )
    create_histories_mock.assert_not_awaited()
    assert targeted_res.total_characters == 1
    assert targeted_res.persisted_count == 0
    assert targeted_res.failed_names == ("Hero",)
    assert targeted_res.error is stale_err
    assert targeted_res.is_complete is False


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


def _make_daily_levelup_config(
    *,
    server_id: int = 111,
    channel_id: int | None = 222,
    message: str | None = None,
    allowed_role_ids: tuple[int, ...] = (333,),
    show_streaks: bool = True,
    now: datetime = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC),
) -> ServerDailyLevelupConfig:
    roles = [
        ServerDailyLevelupRole(
            server_id=server_id,
            role_id=role_id,
            sort_order=idx,
            created_at=now,
        )
        for idx, role_id in enumerate(allowed_role_ids)
    ]
    return ServerDailyLevelupConfig(
        server_id=server_id,
        channel_id=channel_id,
        message=message,
        show_streaks=show_streaks,
        roles=roles,
        created_at=now,
        updated_at=now,
    )


def _make_history_record(
    *,
    name: str,
    utc_day: date,
    level: int,
    world: str = "windia",
    fame: int = 10,
    overall_rank: int | None = 100,
    recorded_at: datetime | None = None,
) -> ClassicRankDailyHistoryRecord:
    resolved_recorded_at = recorded_at or datetime(utc_day.year, utc_day.month, utc_day.day, 0, 0, 5, tzinfo=UTC)
    return ClassicRankDailyHistoryRecord(
        world=world,
        normalized_name=name.strip().casefold(),
        utc_day=utc_day,
        level=level,
        fame=fame,
        overall_rank=overall_rank,
        recorded_at=resolved_recorded_at,
    )


def _make_member(
    *,
    user_id: int,
    display_name: str,
    role_ids: tuple[int, ...] = (333,),
    avatar_url: str | None = None,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.display_name = display_name
    member.name = f"user_{user_id}"
    roles = []
    for role_id in role_ids:
        role = MagicMock(spec=discord.Role)
        role.id = role_id
        roles.append(role)
    member.roles = roles
    if avatar_url is not None:
        asset = MagicMock(spec=discord.Asset)
        asset.url = avatar_url
        asset.with_size.return_value = asset
        asset.with_format.return_value = asset
        member.display_avatar = asset
        member.default_avatar = None
    else:
        member.display_avatar = None
        member.default_avatar = None
    return member


def _make_guild(
    *,
    server_id: int = 111,
    members: dict[int, MagicMock] | None = None,
    channel: object | None = None,
) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = server_id
    guild.me = MagicMock(spec=discord.Member)
    member_map = members or {}
    guild.get_member.side_effect = member_map.get
    guild.get_channel.return_value = channel
    guild.get_channel_or_thread.return_value = channel
    guild.fetch_channel = AsyncMock(return_value=channel)
    return guild


def _make_channel(
    *,
    channel_id: int = 222,
    permissions: discord.Permissions | None = None,
    send_side_effect: object | None = None,
) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.permissions_for.return_value = permissions or discord.Permissions(
        send_messages=True,
        embed_links=True,
        attach_files=True,
    )
    channel.send = AsyncMock(side_effect=send_side_effect)
    return channel


async def test_compute_guild_daily_levelups_validation_and_empty_allowed_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    guild = _make_guild(server_id=111)
    config = _make_daily_levelup_config(server_id=111, allowed_role_ids=())

    with pytest.raises(ValueError, match="utc_day must be a date"):
        await compute_guild_daily_levelups(guild=guild, config=config, curr_time=t0, utc_day=t0)
    with pytest.raises(ValueError, match="utc_day must be a date"):
        await compute_guild_daily_levelups(
            guild=guild,
            config=config,
            curr_time=t0,
            utc_day="2026-12-15",  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="world"):
        await compute_guild_daily_levelups(guild=guild, config=config, curr_time=t0, world="bad world!")

    other_config = _make_daily_levelup_config(server_id=999, allowed_role_ids=(333,))
    with pytest.raises(ValueError, match="server_id"):
        await compute_guild_daily_levelups(guild=guild, config=other_config, curr_time=t0)

    get_all_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", get_all_mock)

    diff = await compute_guild_daily_levelups(guild=guild, config=config, curr_time=t0)
    assert diff.server_id == 111
    assert diff.utc_day == date(2026, 12, 15)
    assert diff.rows == ()
    assert diff.pages == ()
    assert diff.total_count == 0
    assert diff.page_count == 0
    get_all_mock.assert_not_awaited()


async def test_compute_guild_daily_levelups_filters_diffs_sorts_and_handles_missed_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)
    three_days_ago = date(2026, 12, 12)
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)

    allowed_role = 333
    blocked_role = 999  # Explicitly verify blocked roles are NOT excluded from announcements.
    members = {
        1: _make_member(
            user_id=1,
            display_name="Bob",
            role_ids=(allowed_role, blocked_role),
            avatar_url="https://cdn.example.com/bob.png",
        ),
        2: _make_member(
            user_id=2,
            display_name="alice",
            role_ids=(allowed_role,),
            avatar_url="https://cdn.example.com/alice.png",
        ),
        3: _make_member(user_id=3, display_name="NoAllowedRole", role_ids=(444,)),
        4: _make_member(user_id=4, display_name="Zed", role_ids=(allowed_role,)),
    }
    guild = _make_guild(server_id=111, members=members)
    config = _make_daily_levelup_config(server_id=111, channel_id=None, allowed_role_ids=(allowed_role,))

    registered = [
        _make_user_character(char_id=1, user_id=1, name="BravoChar", created_at=curr_time),
        _make_user_character(char_id=2, user_id=1, name="AlphaChar", created_at=curr_time),
        _make_user_character(char_id=3, user_id=2, name="JumpChar", created_at=curr_time),
        _make_user_character(char_id=4, user_id=2, name="UnchangedChar", created_at=curr_time),
        _make_user_character(char_id=5, user_id=2, name="FirstSeedChar", created_at=curr_time),
        _make_user_character(char_id=6, user_id=2, name="MissedTodayChar", created_at=curr_time),
        _make_user_character(char_id=7, user_id=3, name="DisallowedRoleChar", created_at=curr_time),
        _make_user_character(char_id=8, user_id=99, name="NonMemberChar", created_at=curr_time),
        _make_user_character(char_id=9, user_id=4, name="TopLevelChar", created_at=curr_time),
    ]
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", AsyncMock(return_value=registered))

    today_records = {
        "bravochar": _make_history_record(name="BravoChar", utc_day=today, level=60),
        "alphachar": _make_history_record(name="AlphaChar", utc_day=today, level=60),
        "jumpchar": _make_history_record(name="JumpChar", utc_day=today, level=53),
        "unchangedchar": _make_history_record(name="UnchangedChar", utc_day=today, level=40),
        "firstseedchar": _make_history_record(name="FirstSeedChar", utc_day=today, level=70),
        "toplevelchar": _make_history_record(name="TopLevelChar", utc_day=today, level=60),
    }
    prior_records = {
        "bravochar": _make_history_record(name="BravoChar", utc_day=yesterday, level=59),
        "alphachar": _make_history_record(name="AlphaChar", utc_day=yesterday, level=58),
        # Missed 2026-12-13 and 2026-12-14 -> latest prior snapshot is 2026-12-12.
        "jumpchar": _make_history_record(name="JumpChar", utc_day=three_days_ago, level=50),
        "unchangedchar": _make_history_record(name="UnchangedChar", utc_day=yesterday, level=40),
        "toplevelchar": _make_history_record(name="TopLevelChar", utc_day=yesterday, level=59),
    }
    today_mock = AsyncMock(return_value=today_records)
    prior_mock = AsyncMock(return_value=prior_records)
    streak_range_mock = AsyncMock(
        return_value={
            "alphachar": [
                _make_history_record(name="AlphaChar", utc_day=date(2026, 12, 13), level=57),
                _make_history_record(name="AlphaChar", utc_day=date(2026, 12, 12), level=56),
            ],
            "bravochar": [
                _make_history_record(name="BravoChar", utc_day=date(2026, 12, 13), level=59),
            ],
        }
    )
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_for_day", today_mock)
    monkeypatch.setattr(daily_levelups, "get_latest_prior_classicrank_history", prior_mock)
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_in_range", streak_range_mock)

    diff = await compute_guild_daily_levelups(guild=guild, config=config, curr_time=curr_time, world="  WINDIA ")

    today_mock.assert_awaited_once_with(
        normalized_names=[
            "bravochar",
            "alphachar",
            "jumpchar",
            "unchangedchar",
            "firstseedchar",
            "missedtodaychar",
            "toplevelchar",
        ],
        utc_day=today,
        world="windia",
    )
    prior_mock.assert_awaited_once_with(
        normalized_names=[
            "bravochar",
            "alphachar",
            "jumpchar",
            "unchangedchar",
            "firstseedchar",
            "toplevelchar",
        ],
        before_day=today,
        world="windia",
    )
    # Streak range lookup only queries characters that leveled up AND have a consecutive yesterday snapshot
    # (so JumpChar, whose prior snapshot was 3 days ago, is excluded).
    streak_range_mock.assert_awaited_once_with(
        normalized_names=["bravochar", "alphachar", "toplevelchar"],
        start_day=today - timedelta(days=DAILY_LEVELUP_STREAK_CAP),
        end_day=date(2026, 12, 13),
        world="windia",
    )

    # Expected order: new_level DESC (60 before 53), then display_name casefolded (Bob before Zed),
    # then char_name casefolded (AlphaChar before BravoChar), regardless of streak length.
    assert [(row.display_name, row.char_name, row.old_level, row.new_level, row.streak_days) for row in diff.rows] == [
        ("Bob", "AlphaChar", 58, 60, 3),
        ("Bob", "BravoChar", 59, 60, 1),
        ("Zed", "TopLevelChar", 59, 60, 1),
        ("alice", "JumpChar", 50, 53, 1),
    ]
    assert diff.rows[0].avatar_urls == ("https://cdn.example.com/bob.png",)
    assert diff.rows[3].avatar_urls == ("https://cdn.example.com/alice.png",)
    assert diff.page_count == 1
    assert len(diff.pages[0]) == 4


async def test_compute_guild_daily_levelups_skips_prior_query_when_no_today_rows_and_paginates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    member = _make_member(user_id=1, display_name="Hero")
    guild = _make_guild(server_id=111, members={1: member})
    config = _make_daily_levelup_config(server_id=111, allowed_role_ids=(333,))

    # 1. Empty today snapshot map avoids querying get_latest_prior_classicrank_history.
    single_reg = [_make_user_character(char_id=1, user_id=1, name="SoloChar", created_at=curr_time)]
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", AsyncMock(return_value=single_reg))
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_for_day", AsyncMock(return_value={}))
    prior_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "get_latest_prior_classicrank_history", prior_mock)

    empty_diff = await compute_guild_daily_levelups(guild=guild, config=config, curr_time=curr_time)
    assert empty_diff.rows == ()
    assert empty_diff.pages == ()
    prior_mock.assert_not_awaited()

    # 2. Fill-first sequential pagination boundary checks with 30-row 2-column card capacity.
    for count, expected_page_sizes in (
        (15, [15]),
        (16, [16]),
        (30, [30]),
        (31, [30, 1]),
        (48, [30, 18]),
        (57, [30, 27]),
        (60, [30, 30]),
        (61, [30, 30, 1]),
    ):
        rows = [
            _make_user_character(char_id=idx, user_id=1, name=f"Char{idx:02d}", created_at=curr_time)
            for idx in range(1, count + 1)
        ]
        today_map = {
            f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=today, level=50 + idx)
            for idx in range(1, count + 1)
        }
        prior_map = {
            f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=yesterday, level=49 + idx)
            for idx in range(1, count + 1)
        }
        diff = await compute_guild_daily_levelups(
            guild=guild,
            config=config,
            curr_time=curr_time,
            registered_rows=rows,
            today_history=today_map,
            prior_history=prior_map,
            streak_history={},
        )
        assert diff.total_count == count
        assert [len(page) for page in diff.pages] == expected_page_sizes
        assert tuple(row for page in diff.pages for row in page) == diff.rows


async def test_post_guild_daily_levelups_incomplete_config_and_zero_levelups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    today = date(2026, 12, 15)
    channel = _make_channel(channel_id=222)
    guild = _make_guild(server_id=111, channel=channel)

    posted_ids_mock = AsyncMock(return_value=set())
    monkeypatch.setattr(daily_levelups, "get_daily_levelup_post_server_ids", posted_ids_mock)
    create_post_mock = AsyncMock(
        return_value=DailyLevelupPostRecord(server_id=111, utc_day=today, levelup_count=0, posted_at=curr_time)
    )
    monkeypatch.setattr(daily_levelups, "create_daily_levelup_post", create_post_mock)

    # 1. Channel missing -> incomplete config (no DB queries, no send, no post recorded).
    no_channel_cfg = _make_daily_levelup_config(server_id=111, channel_id=None, allowed_role_ids=(333,))
    res_no_chan = await post_guild_daily_levelups(guild=guild, config=no_channel_cfg, curr_time=curr_time)
    assert res_no_chan.status is DailyLevelupPostStatus.SKIPPED_INCOMPLETE_CONFIG
    assert res_no_chan.is_completed is False
    channel.send.assert_not_awaited()
    posted_ids_mock.assert_not_awaited()
    create_post_mock.assert_not_awaited()

    # 2. Roles missing -> incomplete config (no DB queries, no send, no post recorded).
    no_roles_cfg = _make_daily_levelup_config(server_id=111, channel_id=222, allowed_role_ids=())
    res_no_roles = await post_guild_daily_levelups(guild=guild, config=no_roles_cfg, curr_time=curr_time)
    assert res_no_roles.status is DailyLevelupPostStatus.SKIPPED_INCOMPLETE_CONFIG
    channel.send.assert_not_awaited()
    posted_ids_mock.assert_not_awaited()
    create_post_mock.assert_not_awaited()

    # 3. Complete config with 0 level-ups -> no Discord send, records levelup_count=0.
    active_cfg = _make_daily_levelup_config(server_id=111, channel_id=222, allowed_role_ids=(333,))
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", AsyncMock(return_value=[]))
    res_empty = await post_guild_daily_levelups(guild=guild, config=active_cfg, curr_time=curr_time)
    assert res_empty.status is DailyLevelupPostStatus.NO_LEVELUPS
    assert res_empty.is_completed is True
    assert res_empty.levelup_count == 0
    assert res_empty.messages_sent == 0
    assert res_empty.recorded is True
    channel.send.assert_not_awaited()
    create_post_mock.assert_awaited_once_with(
        server_id=111,
        utc_day=today,
        levelup_count=0,
        posted_at=curr_time,
    )


async def test_post_guild_daily_levelups_single_and_multipage_embeds_and_attachments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    member = _make_member(user_id=1, display_name="Hero")
    channel = _make_channel(channel_id=222)
    guild = _make_guild(server_id=111, members={1: member}, channel=channel)

    monkeypatch.setattr(daily_levelups, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(daily_levelups, "get_embed_color", AsyncMock(return_value=0x33AAFF))
    create_post_mock = AsyncMock(
        return_value=DailyLevelupPostRecord(server_id=111, utc_day=today, levelup_count=15, posted_at=curr_time)
    )
    monkeypatch.setattr(daily_levelups, "create_daily_levelup_post", create_post_mock)

    # 1. Single-page boundary (15 rows) with default message -> 1 send, NO page footer.
    rows_15 = [
        _make_user_character(char_id=idx, user_id=1, name=f"Char{idx:02d}", created_at=curr_time)
        for idx in range(1, 16)
    ]
    today_15 = {
        f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=today, level=50 + idx)
        for idx in range(1, 16)
    }
    prior_15 = {
        f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=yesterday, level=49 + idx)
        for idx in range(1, 16)
    }
    default_cfg = _make_daily_levelup_config(server_id=111, channel_id=222, message=None, allowed_role_ids=(333,))

    res_15 = await post_guild_daily_levelups(
        guild=guild,
        config=default_cfg,
        curr_time=curr_time,
        registered_rows=rows_15,
        today_history=today_15,
        prior_history=prior_15,
        streak_history={},
    )
    assert res_15.status is DailyLevelupPostStatus.POSTED
    assert res_15.is_completed is True
    assert res_15.levelup_count == 15
    assert res_15.page_count == 1
    assert res_15.message_count == 1
    assert res_15.messages_sent == 1
    assert res_15.recorded is True
    assert channel.send.await_count == 1

    sent_kwargs = channel.send.await_args.kwargs
    assert len(sent_kwargs["embeds"]) == 1
    assert len(sent_kwargs["files"]) == 1
    allowed_mentions = sent_kwargs["allowed_mentions"]
    assert isinstance(allowed_mentions, discord.AllowedMentions)
    assert allowed_mentions.everyone is False
    assert allowed_mentions.users is False
    assert allowed_mentions.roles is False
    sent_embed = sent_kwargs["embeds"][0]
    sent_file = sent_kwargs["files"][0]
    assert sent_embed.title == DAILY_LEVELUP_EMBED_TITLE
    expected_source_footer = f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) ({curr_time.strftime('%Y-%m-%d')})"
    assert sent_embed.description == f"{DEFAULT_DAILY_LEVELUP_MESSAGE}\n\n{expected_source_footer}"
    assert sent_embed.color.value == 0x33AAFF
    assert sent_embed.image.url == "attachment://daily_levelups_p1.png"
    assert sent_embed.footer.text is None
    assert sent_file.filename == "daily_levelups_p1.png"
    assert sent_file.fp.getvalue().startswith(b"\x89PNG\r\n\x1a\n")
    create_post_mock.assert_awaited_once_with(
        server_id=111,
        utc_day=today,
        levelup_count=15,
        posted_at=curr_time,
    )

    # 2. Multi-page sequential split (48 rows -> [30, 18]) stacks both 2-column cards in 1 message.
    channel.send.reset_mock()
    create_post_mock.reset_mock()
    rows_48 = [
        _make_user_character(char_id=idx, user_id=1, name=f"Char{idx:02d}", created_at=curr_time)
        for idx in range(1, 49)
    ]
    today_48 = {
        f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=today, level=50 + idx)
        for idx in range(1, 49)
    }
    prior_48 = {
        f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=yesterday, level=49 + idx)
        for idx in range(1, 49)
    }
    custom_cfg = _make_daily_levelup_config(
        server_id=111,
        channel_id=222,
        message="Big gains today!",
        allowed_role_ids=(333,),
    )

    res_48 = await post_guild_daily_levelups(
        guild=guild,
        config=custom_cfg,
        curr_time=curr_time,
        registered_rows=rows_48,
        today_history=today_48,
        prior_history=prior_48,
        streak_history={},
    )
    assert res_48.status is DailyLevelupPostStatus.POSTED
    assert res_48.levelup_count == 48
    assert res_48.page_count == 2
    assert res_48.message_count == 1
    assert res_48.messages_sent == 1
    assert channel.send.await_count == 1

    stacked_kwargs = channel.send.await_args.kwargs
    page1_embed, page2_embed = stacked_kwargs["embeds"]
    page1_file, page2_file = stacked_kwargs["files"]
    assert page1_embed.title == DAILY_LEVELUP_EMBED_TITLE
    assert page1_embed.description == f"Big gains today!\n\n{expected_source_footer}"
    assert page1_embed.image.url == "attachment://daily_levelups_p1.png"
    assert page1_embed.footer.text is None
    assert page1_file.filename == "daily_levelups_p1.png"
    assert page2_embed.title is None
    assert page2_embed.description is None
    assert page2_embed.image.url == "attachment://daily_levelups_p2.png"
    assert page2_embed.footer.text is None
    assert page2_file.filename == "daily_levelups_p2.png"
    with Image.open(page1_file.fp) as p1_img:
        assert rgba_pixel(p1_img, x=DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH // 2, y=2) == (0x33, 0xAA, 0xFF, 255)
        assert rgba_pixel(p1_img, x=DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH // 2, y=p1_img.height - 3) == COLOR_CARD_HEADER_BG
    with Image.open(page2_file.fp) as p2_img:
        assert rgba_pixel(p2_img, x=DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH // 2, y=2) == COLOR_CARD_HEADER_BG
        assert rgba_pixel(p2_img, x=DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH // 2, y=p2_img.height - 3) == (
            0x33,
            0xAA,
            0xFF,
            255,
        )
    create_post_mock.assert_awaited_once_with(
        server_id=111,
        utc_day=today,
        levelup_count=48,
        posted_at=curr_time,
    )


async def test_post_guild_daily_levelups_channel_fallback_permissions_and_failure_isolation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)

    member_1 = _make_member(user_id=1, display_name="HeroOne")
    member_2 = _make_member(user_id=2, display_name="HeroTwo")
    rows = [
        _make_user_character(char_id=1, user_id=1, name="OneChar", created_at=curr_time),
        _make_user_character(char_id=2, user_id=2, name="TwoChar", created_at=curr_time),
    ]
    today_map = {
        "onechar": _make_history_record(name="OneChar", utc_day=today, level=61),
        "twochar": _make_history_record(name="TwoChar", utc_day=today, level=71),
    }
    prior_map = {
        "onechar": _make_history_record(name="OneChar", utc_day=yesterday, level=60),
        "twochar": _make_history_record(name="TwoChar", utc_day=yesterday, level=70),
    }

    monkeypatch.setattr(daily_levelups, "get_daily_levelup_post_server_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(daily_levelups, "get_embed_color", AsyncMock(return_value=0xFF8800))
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_in_range", AsyncMock(return_value={}))
    create_post_mock = AsyncMock(
        return_value=DailyLevelupPostRecord(server_id=222, utc_day=today, levelup_count=1, posted_at=curr_time)
    )
    monkeypatch.setattr(daily_levelups, "create_daily_levelup_post", create_post_mock)

    # 1. Missing channel via NotFound -> warns and skips cleanly; cached-miss fetch_channel fallback -> succeeds.
    deleted_guild = _make_guild(server_id=111, members={1: member_1}, channel=None)
    deleted_guild.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel"))
    cfg_1 = _make_daily_levelup_config(server_id=111, channel_id=999, allowed_role_ids=(333,))

    with caplog.at_level(logging.WARNING, logger="services.classicrank.daily_levelups"):
        missing_res = await post_guild_daily_levelups(
            guild=deleted_guild,
            config=cfg_1,
            curr_time=curr_time,
            registered_rows=rows,
            today_history=today_map,
            prior_history=prior_map,
        )
    assert missing_res.status is DailyLevelupPostStatus.SKIPPED_MISSING_CHANNEL
    assert missing_res.is_completed is False
    assert create_post_mock.await_count == 0
    assert any("failed to resolve channel 999" in rec.message for rec in caplog.records)

    # Cross-guild channel IDs from Guild.fetch_channel (InvalidData) or channel.guild mismatch skip cleanly.
    caplog.clear()
    cross_guild_fetch = _make_guild(server_id=111, members={1: member_1}, channel=None)
    cross_guild_fetch.fetch_channel = AsyncMock(
        side_effect=discord.InvalidData("Guild ID resolved to a different guild")
    )
    with caplog.at_level(logging.WARNING, logger="services.classicrank.daily_levelups"):
        invalid_data_res = await post_guild_daily_levelups(
            guild=cross_guild_fetch,
            config=cfg_1,
            curr_time=curr_time,
            registered_rows=rows,
            today_history=today_map,
            prior_history=prior_map,
        )
    assert invalid_data_res.status is DailyLevelupPostStatus.SKIPPED_MISSING_CHANNEL
    assert create_post_mock.await_count == 0
    assert any("failed to resolve channel 999" in rec.message for rec in caplog.records)

    caplog.clear()
    foreign_channel = _make_channel(channel_id=888)
    foreign_channel.guild = MagicMock(id=999)
    foreign_channel_guild = _make_guild(server_id=111, members={1: member_1}, channel=None)
    foreign_channel_guild.fetch_channel = AsyncMock(return_value=foreign_channel)
    with caplog.at_level(logging.WARNING, logger="services.classicrank.daily_levelups"):
        foreign_res = await post_guild_daily_levelups(
            guild=foreign_channel_guild,
            config=_make_daily_levelup_config(server_id=111, channel_id=888, allowed_role_ids=(333,)),
            curr_time=curr_time,
            registered_rows=rows,
            today_history=today_map,
            prior_history=prior_map,
        )
    assert foreign_res.status is DailyLevelupPostStatus.SKIPPED_MISSING_CHANNEL
    foreign_channel.send.assert_not_awaited()
    assert create_post_mock.await_count == 0
    assert any("does not belong to this server" in rec.message for rec in caplog.records)

    dm_channel = MagicMock(spec=discord.DMChannel)
    dm_guild = _make_guild(server_id=111, members={1: member_1}, channel=None)
    dm_guild.fetch_channel = AsyncMock(return_value=dm_channel)
    dm_res = await post_guild_daily_levelups(
        guild=dm_guild,
        config=_make_daily_levelup_config(server_id=111, channel_id=889, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert dm_res.status is DailyLevelupPostStatus.SKIPPED_MISSING_CHANNEL
    dm_channel.send.assert_not_awaited()

    fetched_channel = _make_channel(channel_id=777)
    fetched_channel.guild = MagicMock(id=222)
    fetched_guild = _make_guild(server_id=222, members={2: member_2}, channel=None)
    fetched_guild.fetch_channel = AsyncMock(return_value=fetched_channel)
    cfg_2 = _make_daily_levelup_config(server_id=222, channel_id=777, allowed_role_ids=(333,))

    ok_res = await post_guild_daily_levelups(
        guild=fetched_guild,
        config=cfg_2,
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert ok_res.status is DailyLevelupPostStatus.POSTED
    fetched_guild.fetch_channel.assert_awaited_once_with(777)
    fetched_channel.send.assert_awaited_once()
    create_post_mock.assert_awaited_once_with(
        server_id=222,
        utc_day=today,
        levelup_count=1,
        posted_at=curr_time,
    )

    # Cached thread resolves via get_channel_or_thread without hitting REST fetch_channel.
    create_post_mock.reset_mock()
    thread_channel = MagicMock(spec=discord.Thread)
    thread_channel.id = 778
    thread_channel.guild = MagicMock(id=222)
    thread_channel.permissions_for.return_value = discord.Permissions(
        send_messages_in_threads=True,
        embed_links=True,
        attach_files=True,
    )
    thread_channel.send = AsyncMock()
    thread_guild = _make_guild(server_id=222, members={2: member_2}, channel=thread_channel)
    thread_guild.fetch_channel = AsyncMock()
    thread_res = await post_guild_daily_levelups(
        guild=thread_guild,
        config=_make_daily_levelup_config(server_id=222, channel_id=778, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert thread_res.status is DailyLevelupPostStatus.POSTED
    thread_guild.get_channel_or_thread.assert_called_once_with(778)
    thread_guild.fetch_channel.assert_not_awaited()
    thread_channel.send.assert_awaited_once()

    # 2. Missing bot permissions -> warns, skips cleanly, and does not send or record.
    caplog.clear()
    create_post_mock.reset_mock()
    restricted_channel = _make_channel(
        channel_id=555,
        permissions=discord.Permissions(send_messages=True, embed_links=False, attach_files=False),
    )
    restricted_guild = _make_guild(server_id=111, members={1: member_1}, channel=restricted_channel)
    cfg_perm = _make_daily_levelup_config(server_id=111, channel_id=555, allowed_role_ids=(333,))

    with caplog.at_level(logging.WARNING, logger="services.classicrank.daily_levelups"):
        perm_res = await post_guild_daily_levelups(
            guild=restricted_guild,
            config=cfg_perm,
            curr_time=curr_time,
            registered_rows=rows,
            today_history=today_map,
            prior_history=prior_map,
        )
    assert perm_res.status is DailyLevelupPostStatus.SKIPPED_MISSING_PERMISSIONS
    assert perm_res.missing_permissions == ("embed_links", "attach_files")
    assert perm_res.recorded is False
    restricted_channel.send.assert_not_awaited()
    create_post_mock.assert_not_awaited()
    assert any("missing permissions (embed_links, attach_files)" in rec.message for rec in caplog.records)

    # 3. Render failure on page 2 prevents partial sends; multi-batch (>10 cards) send failure sets messages_sent=1.
    rows_31 = [
        _make_user_character(char_id=idx, user_id=1, name=f"Multi{idx:02d}", created_at=curr_time)
        for idx in range(1, 32)
    ]
    today_31 = {
        f"multi{idx:02d}": _make_history_record(name=f"Multi{idx:02d}", utc_day=today, level=60 + idx)
        for idx in range(1, 32)
    }
    prior_31 = {
        f"multi{idx:02d}": _make_history_record(name=f"Multi{idx:02d}", utc_day=yesterday, level=59 + idx)
        for idx in range(1, 32)
    }
    monkeypatch.setattr(
        daily_levelups,
        "build_daily_levelup_image_file",
        AsyncMock(side_effect=[MagicMock(spec=discord.File), None]),
    )
    render_fail_channel = _make_channel(channel_id=556)
    render_fail_guild = _make_guild(server_id=111, members={1: member_1}, channel=render_fail_channel)
    render_fail_res = await post_guild_daily_levelups(
        guild=render_fail_guild,
        config=_make_daily_levelup_config(server_id=111, channel_id=556, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows_31,
        today_history=today_31,
        prior_history=prior_31,
    )
    assert render_fail_res.status is DailyLevelupPostStatus.FAILED_RENDER
    assert render_fail_res.page_count == 2
    assert render_fail_res.message_count == 1
    assert render_fail_res.messages_sent == 0
    render_fail_channel.send.assert_not_awaited()
    create_post_mock.assert_not_awaited()

    rows_301 = [
        _make_user_character(char_id=idx, user_id=1, name=f"Huge{idx:03d}", created_at=curr_time)
        for idx in range(1, 302)
    ]
    today_301 = {
        f"huge{idx:03d}": _make_history_record(name=f"Huge{idx:03d}", utc_day=today, level=60 + idx)
        for idx in range(1, 302)
    }
    prior_301 = {
        f"huge{idx:03d}": _make_history_record(name=f"Huge{idx:03d}", utc_day=yesterday, level=59 + idx)
        for idx in range(1, 302)
    }
    monkeypatch.setattr(
        daily_levelups,
        "build_daily_levelup_image_file",
        AsyncMock(side_effect=lambda **_kwargs: MagicMock(spec=discord.File)),
    )
    send_fail_channel = _make_channel(
        channel_id=557,
        send_side_effect=[None, discord.HTTPException(MagicMock(status=500), "Upstream error")],
    )
    send_fail_guild = _make_guild(server_id=111, members={1: member_1}, channel=send_fail_channel)
    send_fail_res = await post_guild_daily_levelups(
        guild=send_fail_guild,
        config=_make_daily_levelup_config(server_id=111, channel_id=557, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows_301,
        today_history=today_301,
        prior_history=prior_301,
    )
    assert send_fail_res.status is DailyLevelupPostStatus.FAILED_SEND
    assert send_fail_res.page_count == 11
    assert send_fail_res.message_count == 2
    assert send_fail_res.messages_sent == 1
    assert send_fail_res.needs_record_reconciliation is False
    assert send_fail_res.is_retryable is False
    assert len(send_fail_channel.send.await_args_list[0].kwargs["embeds"]) == 10
    assert len(send_fail_channel.send.await_args_list[1].kwargs["embeds"]) == 1
    assert isinstance(send_fail_res.error, discord.HTTPException)
    assert send_fail_res.recorded is False
    create_post_mock.assert_not_awaited()

    # Non-HTTPException failure (e.g., TimeoutError) on batch 2 still preserves messages_sent=1 so retries never resend.
    timeout_channel = _make_channel(
        channel_id=562,
        send_side_effect=[None, TimeoutError("discord timed out")],
    )
    timeout_guild = _make_guild(server_id=111, members={1: member_1}, channel=timeout_channel)
    timeout_res = await post_guild_daily_levelups(
        guild=timeout_guild,
        config=_make_daily_levelup_config(server_id=111, channel_id=562, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows_301,
        today_history=today_301,
        prior_history=prior_301,
    )
    assert timeout_res.status is DailyLevelupPostStatus.FAILED_ERROR
    assert timeout_res.page_count == 11
    assert timeout_res.message_count == 2
    assert timeout_res.messages_sent == 1
    assert timeout_res.is_retryable is False
    assert timeout_res.needs_record_reconciliation is False
    assert timeout_res.recorded is False
    assert isinstance(timeout_res.error, TimeoutError)
    create_post_mock.assert_not_awaited()

    # 4. Thread permission checks, non-messageable channel rejection, and administrator override.
    thread_channel = MagicMock(spec=discord.Thread)
    thread_channel.id = 559
    thread_channel.permissions_for.return_value = discord.Permissions(
        send_messages_in_threads=False,
        embed_links=True,
        attach_files=True,
    )
    thread_guild = _make_guild(server_id=111, members={1: member_1}, channel=thread_channel)
    thread_res = await post_guild_daily_levelups(
        guild=thread_guild,
        config=_make_daily_levelup_config(server_id=111, channel_id=559, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert thread_res.status is DailyLevelupPostStatus.SKIPPED_MISSING_PERMISSIONS
    assert thread_res.missing_permissions == ("send_messages_in_threads",)

    category_channel = MagicMock(spec=discord.CategoryChannel)
    category_guild = _make_guild(server_id=111, members={1: member_1}, channel=category_channel)
    category_res = await post_guild_daily_levelups(
        guild=category_guild,
        config=_make_daily_levelup_config(server_id=111, channel_id=560, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert category_res.status is DailyLevelupPostStatus.SKIPPED_MISSING_CHANNEL

    # 5. Unexpected DB error during one server's pass returns FAILED_ERROR without raising to caller.
    monkeypatch.setattr(daily_levelups, "create_daily_levelup_post", AsyncMock(side_effect=RuntimeError("db blip")))
    admin_channel = _make_channel(channel_id=558, permissions=discord.Permissions(administrator=True))
    admin_guild = _make_guild(server_id=111, members={1: member_1}, channel=admin_channel)
    err_res = await post_guild_daily_levelups(
        guild=admin_guild,
        config=_make_daily_levelup_config(server_id=111, channel_id=558, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert err_res.status is DailyLevelupPostStatus.FAILED_ERROR
    assert isinstance(err_res.error, RuntimeError)
    assert err_res.recorded is False
    admin_channel.send.assert_awaited_once()

    # 6. Transient fetch_channel 429/5xx returns FAILED_ERROR (retryable), while 400 returns SKIPPED_MISSING_CHANNEL.
    for status_code, expected_status in (
        (503, DailyLevelupPostStatus.FAILED_ERROR),
        (429, DailyLevelupPostStatus.FAILED_ERROR),
        (400, DailyLevelupPostStatus.SKIPPED_MISSING_CHANNEL),
    ):
        http_err = discord.HTTPException(MagicMock(status=status_code), f"HTTP {status_code}")
        err_guild = _make_guild(server_id=111, members={1: member_1}, channel=None)
        err_guild.fetch_channel = AsyncMock(side_effect=http_err)
        channel_res = await post_guild_daily_levelups(
            guild=err_guild,
            config=_make_daily_levelup_config(server_id=111, channel_id=999, allowed_role_ids=(333,)),
            curr_time=curr_time,
            registered_rows=rows,
            today_history=today_map,
            prior_history=prior_map,
        )
        assert channel_res.status is expected_status
        assert channel_res.messages_sent == 0
        assert channel_res.error is http_err

    # 7. Transient create_daily_levelup_post failure after send recovers via brief inline retry without re-sending.
    monkeypatch.setattr(daily_levelups, "_POST_RECORD_RETRY_DELAY_SECONDS", 0.0)
    flaky_post_mock = AsyncMock(
        side_effect=[
            RuntimeError("db blip"),
            DailyLevelupPostRecord(server_id=111, utc_day=today, levelup_count=1, posted_at=curr_time),
        ]
    )
    monkeypatch.setattr(daily_levelups, "create_daily_levelup_post", flaky_post_mock)
    retry_record_channel = _make_channel(channel_id=561, permissions=discord.Permissions(administrator=True))
    retry_record_guild = _make_guild(server_id=111, members={1: member_1}, channel=retry_record_channel)
    recovered_post_res = await post_guild_daily_levelups(
        guild=retry_record_guild,
        config=_make_daily_levelup_config(server_id=111, channel_id=561, allowed_role_ids=(333,)),
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert recovered_post_res.status is DailyLevelupPostStatus.POSTED
    assert recovered_post_res.recorded is True
    assert recovered_post_res.messages_sent == 1
    assert flaky_post_mock.await_count == 2
    retry_record_channel.send.assert_awaited_once()


async def test_post_guild_daily_levelups_skips_already_posted_and_serializes_concurrent_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)

    member = _make_member(user_id=1, display_name="Hero")
    channel = _make_channel(channel_id=222)
    channel.guild = MagicMock(id=111)
    guild = _make_guild(server_id=111, members={1: member}, channel=channel)
    config = _make_daily_levelup_config(server_id=111, channel_id=222, allowed_role_ids=(333,))

    rows = [_make_user_character(char_id=1, user_id=1, name="HeroChar", created_at=curr_time)]
    today_map = {"herochar": _make_history_record(name="HeroChar", utc_day=today, level=51)}
    prior_map = {"herochar": _make_history_record(name="HeroChar", utc_day=yesterday, level=50)}

    # 1. Server already recorded for utc_day -> skips before diffing, resolving channel, or sending.
    get_all_mock = AsyncMock()
    create_post_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", get_all_mock)
    monkeypatch.setattr(daily_levelups, "create_daily_levelup_post", create_post_mock)
    monkeypatch.setattr(daily_levelups, "get_daily_levelup_post_server_ids", AsyncMock(return_value={111}))

    already_res = await post_guild_daily_levelups(guild=guild, config=config, curr_time=curr_time)
    assert already_res.status is DailyLevelupPostStatus.SKIPPED_ALREADY_POSTED
    assert already_res.is_completed is True
    assert already_res.messages_sent == 0
    assert already_res.recorded is False
    get_all_mock.assert_not_awaited()
    channel.send.assert_not_awaited()
    create_post_mock.assert_not_awaited()

    # 2. Concurrent callers for the same (guild.id, utc_day) serialize via KeyedAsyncLock; the second sees the DB row.
    posted_ids: set[int] = set()
    monkeypatch.setattr(
        daily_levelups,
        "get_daily_levelup_post_server_ids",
        AsyncMock(side_effect=lambda **_kwargs: set(posted_ids)),
    )

    async def fake_create_post(*, server_id: int, utc_day: date, levelup_count: int, posted_at: datetime):
        posted_ids.add(server_id)
        return DailyLevelupPostRecord(
            server_id=server_id,
            utc_day=utc_day,
            levelup_count=levelup_count,
            posted_at=posted_at,
        )

    monkeypatch.setattr(daily_levelups, "create_daily_levelup_post", AsyncMock(side_effect=fake_create_post))
    monkeypatch.setattr(daily_levelups, "get_embed_color", AsyncMock(return_value=0x33AAFF))
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_in_range", AsyncMock(return_value={}))
    monkeypatch.setattr(
        daily_levelups,
        "build_daily_levelup_image_file",
        AsyncMock(return_value=MagicMock(spec=discord.File)),
    )

    send_entered = asyncio.Event()
    release_send = asyncio.Event()

    async def blocked_send(**_kwargs) -> None:
        send_entered.set()
        await release_send.wait()

    channel.send = AsyncMock(side_effect=blocked_send)
    shared_locks: KeyedAsyncLock[tuple[int, date]] = KeyedAsyncLock()

    first_task = asyncio.create_task(
        post_guild_daily_levelups(
            guild=guild,
            config=config,
            curr_time=curr_time,
            registered_rows=rows,
            today_history=today_map,
            prior_history=prior_map,
            locks=shared_locks,
        )
    )
    await asyncio.wait_for(send_entered.wait(), timeout=2.0)

    second_task = asyncio.create_task(
        post_guild_daily_levelups(
            guild=guild,
            config=config,
            curr_time=curr_time,
            registered_rows=rows,
            today_history=today_map,
            prior_history=prior_map,
            locks=shared_locks,
        )
    )
    await asyncio.sleep(0)
    assert shared_locks.is_locked((111, today)) is True
    assert not second_task.done()

    release_send.set()
    first_res, second_res = await asyncio.gather(first_task, second_task)

    assert first_res.status is DailyLevelupPostStatus.POSTED
    assert first_res.recorded is True
    assert second_res.status is DailyLevelupPostStatus.SKIPPED_ALREADY_POSTED
    assert second_res.is_completed is True
    assert second_res.recorded is False
    assert channel.send.await_count == 1
    assert len(shared_locks) == 0

    # 3. Failed delivery leaves posted_ids empty so a subsequent retry still succeeds.
    posted_ids.clear()
    retry_channel = _make_channel(
        channel_id=222,
        send_side_effect=[discord.HTTPException(MagicMock(status=500), "Temporary error"), None],
    )
    retry_channel.guild = MagicMock(id=111)
    retry_guild = _make_guild(server_id=111, members={1: member}, channel=retry_channel)

    failed_res = await post_guild_daily_levelups(
        guild=retry_guild,
        config=config,
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
        locks=shared_locks,
    )
    assert failed_res.status is DailyLevelupPostStatus.FAILED_SEND
    assert 111 not in posted_ids

    recovered_res = await post_guild_daily_levelups(
        guild=retry_guild,
        config=config,
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
        locks=shared_locks,
    )
    assert recovered_res.status is DailyLevelupPostStatus.POSTED
    assert 111 in posted_ids


def test_collect_registered_character_keys_normalizes_deduplicates_and_filters() -> None:
    now = datetime(2026, 12, 15, 0, 0, 0, tzinfo=UTC)
    rows = [
        _make_user_character(char_id=1, user_id=1, name="  Hero ", created_at=now),
        _make_user_character(char_id=2, user_id=2, name="hero", created_at=now),
        _make_user_character(char_id=3, user_id=3, name="   ", created_at=now),
        _make_user_character(char_id=4, user_id=4, name="x" * 80, created_at=now),
        _make_user_character(char_id=5, user_id=5, name="Bishop", created_at=now),
    ]
    assert collect_registered_character_entries(rows=rows) == [
        RegisteredCharacterEntry(name="Hero", normalized_key="hero"),
        RegisteredCharacterEntry(name="Bishop", normalized_key="bishop"),
    ]
    assert collect_registered_character_keys(rows=rows) == ["hero", "bishop"]


def test_daily_levelup_error_and_retry_properties() -> None:
    today = date(2026, 12, 15)
    t0 = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)

    assert ClassicRankError.rate_limited().is_transient is True
    assert ClassicRankError.upstream_unavailable().is_transient is True
    assert ClassicRankError.invalid_response().is_transient is True
    assert ClassicRankError.auth_failed(status_code=401).is_transient is False

    complete_cap = DailyHistoryCaptureResult(utc_day=today, recorded_at=t0, total_characters=1, persisted_count=1)
    assert complete_cap.is_transient_failure is False

    transient_cap = DailyHistoryCaptureResult(
        utc_day=today,
        recorded_at=t0,
        total_characters=1,
        persisted_count=0,
        failed_names=("Hero",),
        error=ClassicRankError.rate_limited(),
    )
    assert transient_cap.is_transient_failure is True

    auth_cap = DailyHistoryCaptureResult(
        utc_day=today,
        recorded_at=t0,
        total_characters=1,
        persisted_count=0,
        failed_names=("Hero",),
        error=ClassicRankError.auth_failed(status_code=401),
    )
    assert auth_cap.is_transient_failure is False

    unrecorded_full_post = DailyLevelupPostResult(
        server_id=111,
        utc_day=today,
        status=DailyLevelupPostStatus.FAILED_ERROR,
        levelup_count=2,
        page_count=1,
        messages_sent=1,
        recorded=False,
    )
    assert unrecorded_full_post.needs_record_reconciliation is True
    assert unrecorded_full_post.is_retryable is False

    unrecorded_stacked_post = DailyLevelupPostResult(
        server_id=111,
        utc_day=today,
        status=DailyLevelupPostStatus.FAILED_ERROR,
        levelup_count=48,
        page_count=2,
        message_count=1,
        messages_sent=1,
        recorded=False,
    )
    assert unrecorded_stacked_post.expected_messages == 1
    assert unrecorded_stacked_post.needs_record_reconciliation is True
    assert unrecorded_stacked_post.is_retryable is False

    unrecorded_legacy_stacked_post = DailyLevelupPostResult(
        server_id=111,
        utc_day=today,
        status=DailyLevelupPostStatus.FAILED_ERROR,
        levelup_count=48,
        page_count=2,
        messages_sent=1,
        recorded=False,
    )
    assert unrecorded_legacy_stacked_post.expected_messages == 1
    assert unrecorded_legacy_stacked_post.needs_record_reconciliation is True

    transient_send_fail = DailyLevelupPostResult(
        server_id=111,
        utc_day=today,
        status=DailyLevelupPostStatus.FAILED_SEND,
        levelup_count=2,
        page_count=1,
        messages_sent=0,
        error=discord.HTTPException(MagicMock(status=503), "503"),
    )
    assert transient_send_fail.is_retryable is True

    perm_send_fail = DailyLevelupPostResult(
        server_id=111,
        utc_day=today,
        status=DailyLevelupPostStatus.FAILED_SEND,
        levelup_count=2,
        page_count=1,
        messages_sent=0,
        error=discord.Forbidden(MagicMock(status=403), "403"),
    )
    assert perm_send_fail.is_retryable is False


async def test_build_daily_levelup_preview_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    curr_time = datetime(2026, 12, 15, 0, 10, 0, tzinfo=UTC)
    admin = _make_member(user_id=42, display_name="AdminUser")
    guild = _make_guild(server_id=111, members={42: admin})
    monkeypatch.setattr(daily_levelups, "get_embed_color", AsyncMock(return_value=0xFF8800))

    with pytest.raises(ValueError, match="utc_day must be a date"):
        await build_daily_levelup_preview(
            guild=guild,
            member=admin,
            utc_day=curr_time,
            curr_time=curr_time,
        )

    with pytest.raises(ValueError, match="world"):
        await build_daily_levelup_preview(guild=guild, member=admin, curr_time=curr_time, world="bad world!")

    wrong_config = _make_daily_levelup_config(server_id=999, channel_id=222, allowed_role_ids=(333,))
    with pytest.raises(ValueError, match="server_id"):
        await build_daily_levelup_preview(guild=guild, member=admin, config=wrong_config, curr_time=curr_time)

    invalid_member = MagicMock(spec=discord.Member)
    invalid_member.id = 0
    with pytest.raises(ValueError, match=r"member\.id"):
        await build_daily_levelup_preview(guild=guild, member=invalid_member, curr_time=curr_time)


async def test_build_daily_levelup_preview_sample_and_live_diff_without_db_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    curr_time = datetime(2026, 12, 15, 14, 0, 0, tzinfo=UTC)
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)

    admin = _make_member(
        user_id=77,
        display_name="GuildMaster",
        role_ids=(),
        avatar_url="https://cdn.example.com/admin.png",
    )
    guild = _make_guild(server_id=111, members={77: admin})

    create_post_mock = AsyncMock()
    post_server_ids_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "create_daily_levelup_post", create_post_mock)
    monkeypatch.setattr(daily_levelups, "get_daily_levelup_post_server_ids", post_server_ids_mock)
    monkeypatch.setattr(daily_levelups, "get_embed_color", AsyncMock(return_value=0x336699))
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_in_range", AsyncMock(return_value={}))

    render_calls: list[tuple[tuple[object, ...], int | None, DailyLevelUpAccentEdge]] = []

    async def _fake_render_image(
        *,
        rows: tuple[object, ...],
        embed_color: int,
        page: int,
        filename: str,
        columns: int | None = None,
        accent_edge: DailyLevelUpAccentEdge = DailyLevelUpAccentEdge.TOP,
    ) -> MagicMock:
        render_calls.append((rows, columns, accent_edge))
        return MagicMock(spec=discord.File, filename=filename)

    monkeypatch.setattr(daily_levelups, "build_daily_levelup_image_file", _fake_render_image)

    # 1. Unconfigured server (config=None) generates sample rows using invoking admin's profile and default copy.
    sample_none = await build_daily_levelup_preview(guild=guild, member=admin, config=None, curr_time=curr_time)
    assert isinstance(sample_none, DailyLevelupPreview)
    assert sample_none.is_sample is True
    assert sample_none.server_id == 111
    assert sample_none.utc_day == today
    assert sample_none.page_count == 1
    assert len(sample_none.rows) == 3
    assert all(row.user_id == 77 for row in sample_none.rows)
    assert all(row.display_name == "GuildMaster" for row in sample_none.rows)
    assert all("https://cdn.example.com/admin.png" in row.avatar_urls for row in sample_none.rows)
    assert [row.char_name for row in sample_none.rows] == ["SampleHero", "SampleMage", "SampleThief"]
    assert [row.streak_days for row in sample_none.rows] == [5, 2, 1]
    assert sample_none.embed.title == DAILY_LEVELUP_EMBED_TITLE
    assert sample_none.embed.description == DEFAULT_DAILY_LEVELUP_MESSAGE
    assert sample_none.embed.color is not None and sample_none.embed.color.value == 0x336699
    assert sample_none.embed.image.url == "attachment://daily_levelups_p1.png"
    assert sample_none.embed.footer.text is None
    assert sample_none.file.filename == "daily_levelups_p1.png"
    assert [edge for _, _, edge in render_calls] == [DailyLevelUpAccentEdge.TOP]

    # 2. Custom message with no history / zero real level-ups falls back to sample rows showing custom message.
    render_calls.clear()
    config = _make_daily_levelup_config(
        server_id=111,
        channel_id=222,
        message="Congrats guild <:star:1>!",
        allowed_role_ids=(333,),
    )
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", AsyncMock(return_value=[]))
    sample_custom = await build_daily_levelup_preview(guild=guild, member=admin, config=config, curr_time=curr_time)
    assert sample_custom is not None
    assert sample_custom.is_sample is True
    assert sample_custom.embed.description == "Congrats guild <:star:1>!"

    # 3. Real multi-page sequential level-ups (31 -> [30, 1]) both render as 2-column cards, with header only on page 1.
    render_calls.clear()
    members = {idx: _make_member(user_id=idx, display_name=f"Member{idx:02d}", role_ids=(333,)) for idx in range(1, 32)}
    rows = [
        _make_user_character(char_id=idx, user_id=idx, name=f"Char{idx:02d}", created_at=curr_time)
        for idx in range(1, 32)
    ]
    today_map = {
        f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=today, level=60 + idx)
        for idx in range(1, 32)
    }
    prior_map = {
        f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=yesterday, level=50)
        for idx in range(1, 32)
    }
    live_guild = _make_guild(server_id=111, members=members)

    live_preview = await build_daily_levelup_preview(
        guild=live_guild,
        member=admin,
        config=config,
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert live_preview is not None
    assert live_preview.is_sample is False
    assert len(live_preview.rows) == 31
    assert live_preview.page_count == 2
    assert [columns for _, columns, _ in render_calls] == [2, 2]
    assert [len(call_rows) for call_rows, _, _ in render_calls] == [30, 1]
    assert [edge for _, _, edge in render_calls] == [DailyLevelUpAccentEdge.TOP, DailyLevelUpAccentEdge.BOTTOM]
    expected_live_footer = f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-15)"
    assert live_preview.pages[0].embed.title == DAILY_LEVELUP_EMBED_TITLE
    assert live_preview.pages[0].embed.description == f"Congrats guild <:star:1>!\n\n{expected_live_footer}"
    assert live_preview.pages[0].embed.footer.text is None
    assert live_preview.pages[1].embed.title is None
    assert live_preview.pages[1].embed.description is None
    assert live_preview.pages[1].embed.footer.text is None
    assert live_preview.pages[1].file.filename == "daily_levelups_p2.png"

    # 3-page preview (61 -> [30, 30, 1]) applies TOP / NONE / BOTTOM accent edges with no page footers.
    render_calls.clear()
    members_61 = {
        idx: _make_member(user_id=idx, display_name=f"Member{idx:02d}", role_ids=(333,)) for idx in range(1, 62)
    }
    rows_61 = [
        _make_user_character(char_id=idx, user_id=idx, name=f"Char{idx:02d}", created_at=curr_time)
        for idx in range(1, 62)
    ]
    today_61 = {
        f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=today, level=60 + idx)
        for idx in range(1, 62)
    }
    prior_61 = {
        f"char{idx:02d}": _make_history_record(name=f"Char{idx:02d}", utc_day=yesterday, level=50)
        for idx in range(1, 62)
    }
    preview_61 = await build_daily_levelup_preview(
        guild=_make_guild(server_id=111, members=members_61),
        member=admin,
        config=config,
        curr_time=curr_time,
        registered_rows=rows_61,
        today_history=today_61,
        prior_history=prior_61,
    )
    assert preview_61 is not None
    assert preview_61.page_count == 3
    assert [columns for _, columns, _ in render_calls] == [2, 2, 2]
    assert [len(call_rows) for call_rows, _, _ in render_calls] == [30, 30, 1]
    assert [edge for _, _, edge in render_calls] == [
        DailyLevelUpAccentEdge.TOP,
        DailyLevelUpAccentEdge.NONE,
        DailyLevelUpAccentEdge.BOTTOM,
    ]
    assert all(page.embed.footer.text is None for page in preview_61.pages)

    # Oldest recorded_at among level-up rows is selected, ignoring non-level-up rows.
    t_earliest_non_levelup = datetime(2026, 12, 15, 0, 0, 1, tzinfo=UTC)
    t_oldest_levelup = datetime(2026, 12, 15, 1, 15, 0, tzinfo=UTC)
    t_newer_levelup = datetime(2026, 12, 15, 3, 45, 0, tzinfo=UTC)
    mixed_members = {idx: _make_member(user_id=idx, display_name=f"Mix{idx}", role_ids=(333,)) for idx in (1, 2, 3)}
    mixed_rows = [
        _make_user_character(char_id=1, user_id=1, name="NoGain", created_at=curr_time),
        _make_user_character(char_id=2, user_id=2, name="OldGain", created_at=curr_time),
        _make_user_character(char_id=3, user_id=3, name="NewGain", created_at=curr_time),
    ]
    mixed_today = {
        "nogain": _make_history_record(name="NoGain", utc_day=today, level=50, recorded_at=t_earliest_non_levelup),
        "oldgain": _make_history_record(name="OldGain", utc_day=today, level=51, recorded_at=t_oldest_levelup),
        "newgain": _make_history_record(name="NewGain", utc_day=today, level=52, recorded_at=t_newer_levelup),
    }
    mixed_prior = {
        "nogain": _make_history_record(name="NoGain", utc_day=yesterday, level=50),
        "oldgain": _make_history_record(name="OldGain", utc_day=yesterday, level=50),
        "newgain": _make_history_record(name="NewGain", utc_day=yesterday, level=50),
    }
    mixed_guild = _make_guild(server_id=111, members=mixed_members)
    mixed_diff = await compute_guild_daily_levelups(
        guild=mixed_guild,
        config=config,
        curr_time=curr_time,
        registered_rows=mixed_rows,
        today_history=mixed_today,
        prior_history=mixed_prior,
    )
    assert mixed_diff.source_recorded_at == t_oldest_levelup
    mixed_preview = await build_daily_levelup_preview(
        guild=mixed_guild,
        member=admin,
        config=config,
        curr_time=curr_time,
        registered_rows=mixed_rows,
        today_history=mixed_today,
        prior_history=mixed_prior,
    )
    assert mixed_preview is not None
    assert mixed_preview.is_sample is False
    expected_oldest_footer = f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-15)"
    assert mixed_preview.pages[0].embed.description == f"Congrats guild <:star:1>!\n\n{expected_oldest_footer}"

    # 4. Render failure returns None cleanly.
    monkeypatch.setattr(daily_levelups, "build_daily_levelup_image_file", AsyncMock(return_value=None))
    assert await build_daily_levelup_preview(guild=guild, member=admin, config=None, curr_time=curr_time) is None

    create_post_mock.assert_not_awaited()
    post_server_ids_mock.assert_not_awaited()


async def test_build_daily_levelup_preview_renders_valid_png_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    curr_time = datetime(2026, 12, 15, 14, 0, 0, tzinfo=UTC)
    admin = _make_member(user_id=77, display_name="GuildMaster", role_ids=())
    guild = _make_guild(server_id=111, members={77: admin})
    monkeypatch.setattr(daily_levelups, "get_embed_color", AsyncMock(return_value=0x336699))

    preview = await build_daily_levelup_preview(guild=guild, member=admin, config=None, curr_time=curr_time)
    assert preview is not None
    assert preview.is_sample is True
    assert preview.file.fp.read(8) == b"\x89PNG\r\n\x1a\n"


def test_collect_streak_candidate_keys_and_compute_character_levelup_streak() -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)

    today_map = {
        "consec": _make_history_record(name="Consec", utc_day=today, level=60),
        "flat": _make_history_record(name="Flat", utc_day=today, level=50),
        "gapped": _make_history_record(name="Gapped", utc_day=today, level=55),
        "wrongday": _make_history_record(name="WrongDay", utc_day=yesterday, level=55),
        "noprior": _make_history_record(name="NoPrior", utc_day=today, level=55),
    }
    prior_map = {
        "consec": _make_history_record(name="Consec", utc_day=yesterday, level=59),
        "flat": _make_history_record(name="Flat", utc_day=yesterday, level=50),
        "gapped": _make_history_record(name="Gapped", utc_day=date(2026, 12, 12), level=50),
        "wrongday": _make_history_record(name="WrongDay", utc_day=date(2026, 12, 13), level=54),
    }
    assert collect_streak_candidate_keys(utc_day=today, today_history=today_map, prior_history=prior_map) == ["consec"]

    # No gain or mismatched day returns 0.
    assert (
        compute_character_levelup_streak(
            utc_day=today,
            today_record=today_map["flat"],
            prior_record=prior_map["flat"],
        )
        == 0
    )
    assert (
        compute_character_levelup_streak(
            utc_day=today,
            today_record=today_map["wrongday"],
            prior_record=prior_map["wrongday"],
        )
        == 0
    )

    # Missed yesterday resets strict calendar streak to 1 even if older snapshots exist.
    assert (
        compute_character_levelup_streak(
            utc_day=today,
            today_record=today_map["gapped"],
            prior_record=prior_map["gapped"],
            older_history=[_make_history_record(name="Gapped", utc_day=date(2026, 12, 11), level=49)],
        )
        == 1
    )

    # Consecutive daily gains count days (not levels) and stop at flat days, decreases, or gaps.
    assert (
        compute_character_levelup_streak(
            utc_day=today,
            today_record=_make_history_record(name="Hero", utc_day=today, level=70),
            prior_record=_make_history_record(name="Hero", utc_day=yesterday, level=67),
            older_history=[
                _make_history_record(name="Hero", utc_day=date(2026, 12, 13), level=65),
                _make_history_record(name="Hero", utc_day=date(2026, 12, 12), level=65),
                _make_history_record(name="Hero", utc_day=date(2026, 12, 11), level=60),
            ],
        )
        == 2
    )
    assert (
        compute_character_levelup_streak(
            utc_day=today,
            today_record=_make_history_record(name="Hero", utc_day=today, level=70),
            prior_record=_make_history_record(name="Hero", utc_day=yesterday, level=69),
            older_history=[
                _make_history_record(name="Hero", utc_day=date(2026, 12, 13), level=68),
                # Missing 2026-12-12 stops the streak at 2 days.
                _make_history_record(name="Hero", utc_day=date(2026, 12, 11), level=67),
            ],
        )
        == 2
    )
    assert (
        compute_character_levelup_streak(
            utc_day=today,
            today_record=_make_history_record(name="Hero", utc_day=today, level=70),
            prior_record=_make_history_record(name="Hero", utc_day=yesterday, level=69),
            older_history=[
                _make_history_record(name="Hero", utc_day=date(2026, 12, 13), level=75),
            ],
        )
        == 1
    )

    # Boundary checks: 99 consecutive days -> 99; 100+ consecutive days -> capped at 100 (renders 99+).
    older_99 = [
        _make_history_record(name="Grinder", utc_day=today - timedelta(days=offset), level=200 - offset)
        for offset in range(2, 100)
    ]
    assert (
        compute_character_levelup_streak(
            utc_day=today,
            today_record=_make_history_record(name="Grinder", utc_day=today, level=200),
            prior_record=_make_history_record(name="Grinder", utc_day=yesterday, level=199),
            older_history=older_99,
        )
        == 99
    )
    older_120 = [
        _make_history_record(name="Grinder", utc_day=today - timedelta(days=offset), level=200 - offset)
        for offset in range(2, 121)
    ]
    assert (
        compute_character_levelup_streak(
            utc_day=today,
            today_record=_make_history_record(name="Grinder", utc_day=today, level=200),
            prior_record=_make_history_record(name="Grinder", utc_day=yesterday, level=199),
            older_history=older_120,
        )
        == DAILY_LEVELUP_STREAK_CAP
    )


async def test_compute_guild_daily_levelups_skips_streak_query_when_only_gapped_levelups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    member = _make_member(user_id=1, display_name="Hero")
    guild = _make_guild(server_id=111, members={1: member})
    config = _make_daily_levelup_config(server_id=111, allowed_role_ids=(333,))
    rows = [_make_user_character(char_id=1, user_id=1, name="GapHero", created_at=curr_time)]
    today_map = {"gaphero": _make_history_record(name="GapHero", utc_day=today, level=55)}
    prior_map = {"gaphero": _make_history_record(name="GapHero", utc_day=date(2026, 12, 12), level=50)}

    range_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_in_range", range_mock)

    diff = await compute_guild_daily_levelups(
        guild=guild,
        config=config,
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert [(row.char_name, row.streak_days) for row in diff.rows] == [("GapHero", 1)]
    range_mock.assert_not_awaited()


async def test_show_streaks_disabled_skips_range_query_and_hides_sample_streaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    member = _make_member(user_id=1, display_name="Hero")
    guild = _make_guild(server_id=111, members={1: member})
    disabled_cfg = _make_daily_levelup_config(server_id=111, allowed_role_ids=(333,), show_streaks=False)
    rows = [_make_user_character(char_id=1, user_id=1, name="ConsecHero", created_at=curr_time)]
    today_map = {"consechero": _make_history_record(name="ConsecHero", utc_day=today, level=60)}
    prior_map = {"consechero": _make_history_record(name="ConsecHero", utc_day=yesterday, level=59)}
    older_map = {"consechero": [_make_history_record(name="ConsecHero", utc_day=date(2026, 12, 13), level=58)]}

    range_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_in_range", range_mock)
    monkeypatch.setattr(daily_levelups, "get_embed_color", AsyncMock(return_value=0x336699))

    # Live diff skips range lookup and zeroes streak_days even if pre-fetched streak_history is provided.
    diff_no_query = await compute_guild_daily_levelups(
        guild=guild,
        config=disabled_cfg,
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
    )
    assert [(row.char_name, row.streak_days) for row in diff_no_query.rows] == [("ConsecHero", 0)]
    range_mock.assert_not_awaited()

    diff_prefetched = await compute_guild_daily_levelups(
        guild=guild,
        config=disabled_cfg,
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
        streak_history=older_map,
    )
    assert [(row.char_name, row.streak_days) for row in diff_prefetched.rows] == [("ConsecHero", 0)]

    # Sample preview rows also omit streaks when show_streaks is disabled.
    sample_preview = await build_daily_levelup_preview(
        guild=guild,
        member=member,
        config=disabled_cfg,
        curr_time=curr_time,
        registered_rows=[],
    )
    assert sample_preview is not None
    assert sample_preview.is_sample is True
    assert [row.streak_days for row in sample_preview.rows] == [0, 0, 0]


async def test_prefetched_streak_history_skips_range_query_when_show_streaks_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = date(2026, 12, 15)
    yesterday = date(2026, 12, 14)
    curr_time = datetime(2026, 12, 15, 0, 0, 5, tzinfo=UTC)
    member = _make_member(user_id=1, display_name="Hero")
    guild = _make_guild(server_id=111, members={1: member})
    enabled_cfg = _make_daily_levelup_config(server_id=111, allowed_role_ids=(333,), show_streaks=True)
    rows = [_make_user_character(char_id=1, user_id=1, name="ConsecHero", created_at=curr_time)]
    today_map = {"consechero": _make_history_record(name="ConsecHero", utc_day=today, level=60)}
    prior_map = {"consechero": _make_history_record(name="ConsecHero", utc_day=yesterday, level=59)}
    older_map = {"consechero": [_make_history_record(name="ConsecHero", utc_day=date(2026, 12, 13), level=58)]}

    range_mock = AsyncMock()
    monkeypatch.setattr(daily_levelups, "get_classicrank_daily_history_in_range", range_mock)

    # Pre-fetched streak_history satisfies the streak walk without hitting the DB range query.
    diff = await compute_guild_daily_levelups(
        guild=guild,
        config=enabled_cfg,
        curr_time=curr_time,
        registered_rows=rows,
        today_history=today_map,
        prior_history=prior_map,
        streak_history=older_map,
    )
    assert [(row.char_name, row.streak_days) for row in diff.rows] == [("ConsecHero", 2)]
    range_mock.assert_not_awaited()
