import asyncio
import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.classicrank.models import ClassicRankGuildRosterSnapshotRecord
from data.guild_roster_watch.models import GuildRosterWatchPostRecord
from data.user_characters.models import UserCharacter
from domain.classicrank.constants import ClassicRankGuildSnapshotKind
from domain.classicrank.normalization import normalize_classicrank_guild_name_key
from domain.guild_roster_watch.models import GuildRosterWatchPostStatus
from services.classicrank import guild_roster_watch_delivery as service
from services.classicrank.guild_roster_watch_delivery import post_guild_roster_watch_update
from services.classicrank.guild_roster_watch_types import GuildRosterWatchPostResult
from tests.factories import make_guild_roster_watch_config, make_watched_guild
from utils.discord import GuildChannelResolution, GuildChannelStatus
from utils.lock import KeyedAsyncLock
from utils.user import clear_display_name_cache
from views.classicrank.guild_roster_watch_formatting import (
    GUILD_ROSTER_WATCH_MISSING_GUILDS_HEADING,
)

_DAY_1 = date(2026, 12, 22)
_DAY_2 = date(2026, 12, 23)
_T0 = datetime(2026, 12, 23, 0, 1, 0, tzinfo=UTC)


@dataclass(slots=True)
class _DeliveryMocks:
    """Bundled AsyncMock handles patched around `post_guild_roster_watch_update` calls."""

    get_posted: AsyncMock
    resolve_channel: AsyncMock
    get_embed_color: AsyncMock
    create_post: AsyncMock
    sleep: AsyncMock | None = None


@pytest.fixture(autouse=True)
def _reset_display_name_cache() -> Iterator[None]:
    """Ensures cached Discord display names never leak across tests even when an assertion fails."""
    clear_display_name_cache()
    yield
    clear_display_name_cache()


def _make_snapshot(
    *,
    snapshot_id: int = 1,
    guild_name: str = "ChaneI",
    world: str = "windia",
    snapshot_kind: ClassicRankGuildSnapshotKind = ClassicRankGuildSnapshotKind.DAILY,
    utc_day: date = _DAY_2,
    captured_at: datetime = _T0,
    member_names: tuple[str, ...] = ("Alice", "Bob"),
) -> ClassicRankGuildRosterSnapshotRecord:
    return ClassicRankGuildRosterSnapshotRecord(
        id=snapshot_id,
        world=world,
        normalized_guild_name=normalize_classicrank_guild_name_key(name=guild_name),
        snapshot_kind=snapshot_kind,
        utc_day=utc_day,
        captured_at=captured_at,
        member_count=len(member_names),
        member_names=list(member_names),
    )


def _make_user_character(*, char_id: int, user_id: int, name: str) -> UserCharacter:
    return UserCharacter(
        id=char_id,
        user_id=user_id,
        name=name,
        normalized_name=name.strip().casefold(),
        created_at=_T0,
    )


def _make_post_record(
    *,
    server_id: int = 111,
    utc_day: date = _DAY_2,
    departed_count: int = 0,
    missing_guild_count: int = 0,
    posted_at: datetime = _T0,
) -> GuildRosterWatchPostRecord:
    return GuildRosterWatchPostRecord(
        server_id=server_id,
        utc_day=utc_day,
        departed_count=departed_count,
        missing_guild_count=missing_guild_count,
        posted_at=posted_at,
    )


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.me = MagicMock(spec=discord.Member)
    guild.get_member = MagicMock(return_value=None)
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "not found"))
    guild.get_channel_or_thread = MagicMock(return_value=None)
    guild.get_channel = MagicMock(return_value=None)
    return guild


def _make_channel(
    *,
    channel_id: int = 777,
    guild_id: int = 111,
    channel_type: discord.ChannelType = discord.ChannelType.text,
    perms: discord.Permissions | None = None,
) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.guild_id = guild_id
    channel.guild = MagicMock(id=guild_id)
    channel.type = channel_type
    channel.send = AsyncMock()
    channel.permissions_for = MagicMock(
        return_value=perms
        or discord.Permissions(
            view_channel=True,
            send_messages=True,
            embed_links=True,
        )
    )
    return channel


def _make_http_exception(*, status: int) -> discord.HTTPException:
    response = MagicMock()
    response.status = status
    response.reason = f"HTTP {status}"
    return discord.HTTPException(response, f"error {status}")


def _assert_non_pinging_mentions(allowed_mentions: object) -> None:
    """Verifies that an embed send explicitly disables all Discord mention types."""
    assert isinstance(allowed_mentions, discord.AllowedMentions)
    assert allowed_mentions.everyone is False
    assert allowed_mentions.users is False
    assert allowed_mentions.roles is False
    assert allowed_mentions.replied_user is False


@contextmanager
def _patch_delivery(
    *,
    posted_server_ids: set[int] | None = None,
    get_posted_side_effect: Any = None,
    channel: MagicMock | None = None,
    channel_id: int = 777,
    resolution_status: GuildChannelStatus = GuildChannelStatus.OK,
    embed_color: int = 0x336699,
    post_record: GuildRosterWatchPostRecord | None = None,
    create_post_side_effect: Any = None,
    patch_sleep: bool = False,
) -> Iterator[_DeliveryMocks]:
    """Patches delivery dependencies for `post_guild_roster_watch_update` and exposes the mock handles."""
    get_posted_mock = (
        AsyncMock(side_effect=get_posted_side_effect)
        if get_posted_side_effect is not None
        else AsyncMock(return_value=set() if posted_server_ids is None else set(posted_server_ids))
    )
    resolve_channel_mock = AsyncMock(
        return_value=GuildChannelResolution(
            channel_id=channel_id,
            status=resolution_status,
            channel=channel,
        )
    )
    embed_color_mock = AsyncMock(return_value=embed_color)
    create_post_mock = (
        AsyncMock(side_effect=create_post_side_effect)
        if create_post_side_effect is not None
        else AsyncMock(return_value=post_record)
    )

    with ExitStack() as stack:
        stack.enter_context(patch.object(service, "get_guild_roster_watch_post_server_ids", new=get_posted_mock))
        stack.enter_context(patch.object(service, "resolve_guild_channel", new=resolve_channel_mock))
        stack.enter_context(patch.object(service, "get_embed_color", new=embed_color_mock))
        stack.enter_context(patch.object(service, "create_guild_roster_watch_post", new=create_post_mock))
        sleep_mock = (
            stack.enter_context(patch.object(service.asyncio, "sleep", new=AsyncMock())) if patch_sleep else None
        )
        yield _DeliveryMocks(
            get_posted=get_posted_mock,
            resolve_channel=resolve_channel_mock,
            get_embed_color=embed_color_mock,
            create_post=create_post_mock,
            sleep=sleep_mock,
        )


class TestPostGuildRosterWatchUpdate:
    """Locked delivery, quiet-day completion, deferral, pagination, retries, and permissions."""

    async def test_validation_incomplete_config_and_already_posted(self) -> None:
        guild = _make_guild(guild_id=111)

        with pytest.raises(ValueError, match=r"config\.server_id"):
            await post_guild_roster_watch_update(
                guild=guild,
                config=make_guild_roster_watch_config(server_id=999, channel_id=777, guild_names=("ChaneI",)),
                curr_time=_T0,
            )

        with pytest.raises(ValueError, match="missing_guild_keys"):
            await post_guild_roster_watch_update(
                guild=guild,
                config=make_guild_roster_watch_config(server_id=111, channel_id=None, guild_names=()),
                curr_time=_T0,
                missing_guild_keys="ChaneI",
            )

        incomplete = await post_guild_roster_watch_update(
            guild=guild,
            config=make_guild_roster_watch_config(server_id=111, channel_id=None, guild_names=("ChaneI",)),
            curr_time=_T0,
        )
        assert incomplete.status is GuildRosterWatchPostStatus.SKIPPED_INCOMPLETE_CONFIG
        assert incomplete.is_completed is False
        assert incomplete.is_retryable is False

        full_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=("ChaneI",))
        with patch.object(service, "get_guild_roster_watch_post_server_ids", new=AsyncMock(return_value={111})):
            already_posted = await post_guild_roster_watch_update(guild=guild, config=full_cfg, curr_time=_T0)
        assert already_posted.status is GuildRosterWatchPostStatus.SKIPPED_ALREADY_POSTED
        assert already_posted.is_completed is True

    async def test_quiet_day_and_same_day_late_registration_record_zero_updates(self) -> None:
        guild = _make_guild(guild_id=111)
        full_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=("ChaneI",))
        quiet_record = _make_post_record(server_id=111, utc_day=_DAY_2, departed_count=0, missing_guild_count=0)
        quiet_baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=("Alice", "Bob"),
        )
        quiet_today = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("Alice", "Bob"),
        )

        # Evaluated quiet day (matching prior and today snapshots, zero departures) still records 0/0 without sending.
        with _patch_delivery(post_record=quiet_record) as mocks:
            quiet = await post_guild_roster_watch_update(
                guild=guild,
                config=full_cfg,
                curr_time=_T0,
                today_snapshots={"chanei": quiet_today},
                prior_daily_snapshots={},
                baseline_snapshots={1: quiet_baseline},
            )
        assert quiet.status is GuildRosterWatchPostStatus.NO_UPDATES
        assert quiet.recorded is True
        assert quiet.is_completed is True
        mocks.create_post.assert_awaited_once_with(
            server_id=111,
            utc_day=_DAY_2,
            departed_count=0,
            missing_guild_count=0,
            posted_at=_T0,
        )
        mocks.resolve_channel.assert_not_awaited()

        # Same-day newly registered guild (baseline newer than today's shared snapshot) still records NO_UPDATES (0/0).
        late_cfg = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=99)],
        )
        late_baseline = _make_snapshot(
            snapshot_id=99,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_2,
            captured_at=_T0 + timedelta(minutes=5),
            member_names=("Alice", "Bob"),
        )
        late_record = _make_post_record(
            server_id=111,
            utc_day=_DAY_2,
            departed_count=0,
            missing_guild_count=0,
            posted_at=_T0 + timedelta(minutes=10),
        )
        with _patch_delivery(post_record=late_record) as late_mocks:
            late_quiet = await post_guild_roster_watch_update(
                guild=guild,
                config=late_cfg,
                curr_time=_T0 + timedelta(minutes=10),
                today_snapshots={"chanei": quiet_today},
                prior_daily_snapshots={},
                baseline_snapshots={99: late_baseline},
            )
        assert late_quiet.status is GuildRosterWatchPostStatus.NO_UPDATES
        assert late_quiet.skipped_guild_count == 0
        assert late_quiet.recorded is True
        assert late_quiet.is_completed is True
        late_mocks.create_post.assert_awaited_once()
        late_mocks.resolve_channel.assert_not_awaited()

    async def test_defers_when_snapshots_skipped_and_recovers_on_retry(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        guild = _make_guild(guild_id=111)
        channel = _make_channel(channel_id=777, guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[
                make_watched_guild(server_id=111, guild_name="QuietGuild", baseline_snapshot_id=1),
                make_watched_guild(server_id=111, guild_name="FlakyGuild", baseline_snapshot_id=2),
            ],
        )
        quiet_baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="QuietGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=("Stay",),
        )
        quiet_today = _make_snapshot(
            snapshot_id=10,
            guild_name="QuietGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("Stay",),
        )
        flaky_baseline = _make_snapshot(
            snapshot_id=2,
            guild_name="FlakyGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=("Leaver", "Other"),
        )

        # One quiet guild plus one skipped guild with no updates must defer rather than recording 0/0.
        with caplog.at_level(logging.WARNING, logger=service.__name__), _patch_delivery() as defer_mocks:
            deferred = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={"quietguild": quiet_today},
                prior_daily_snapshots={},
                baseline_snapshots={1: quiet_baseline, 2: flaky_baseline},
            )
        assert deferred.status is GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS
        assert deferred.skipped_guild_count == 1
        assert deferred.recorded is False
        assert deferred.is_completed is False
        assert deferred.is_retryable is True
        assert deferred.needs_record_reconciliation is False
        assert any("FlakyGuild" in rec.message for rec in caplog.records)
        defer_mocks.create_post.assert_not_awaited()
        defer_mocks.resolve_channel.assert_not_awaited()

        # All watched guilds skipped also defers without recording completion.
        with _patch_delivery() as all_skip_mocks:
            all_deferred = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={},
                prior_daily_snapshots={},
                baseline_snapshots={1: quiet_baseline, 2: flaky_baseline},
            )
        assert all_deferred.status is GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS
        assert all_deferred.skipped_guild_count == 2
        assert all_deferred.is_retryable is True
        all_skip_mocks.create_post.assert_not_awaited()
        all_skip_mocks.resolve_channel.assert_not_awaited()

        # Missing baseline snapshot with today's snapshot present also defers instead of recording 0/0.
        flaky_today = _make_snapshot(
            snapshot_id=10,
            guild_name="FlakyGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("Other",),
        )
        with _patch_delivery() as missing_baseline_mocks:
            missing_baseline_deferred = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={"quietguild": quiet_today, "flakyguild": flaky_today},
                prior_daily_snapshots={},
                baseline_snapshots={1: quiet_baseline},
            )
        assert missing_baseline_deferred.status is GuildRosterWatchPostStatus.DEFERRED_MISSING_SNAPSHOTS
        assert missing_baseline_deferred.skipped_guild_count == 1
        assert missing_baseline_deferred.recorded is False
        assert missing_baseline_deferred.is_retryable is True
        missing_baseline_mocks.create_post.assert_not_awaited()
        missing_baseline_mocks.resolve_channel.assert_not_awaited()

        # Same-day retry after FlakyGuild's snapshot recovers posts the departure and records completion.
        flaky_recovered = _make_snapshot(
            snapshot_id=11,
            guild_name="FlakyGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0 + timedelta(minutes=10),
            member_names=("Other",),
        )
        recovered_record = _make_post_record(
            server_id=111,
            utc_day=_DAY_2,
            departed_count=1,
            missing_guild_count=0,
            posted_at=_T0 + timedelta(minutes=10),
        )
        with _patch_delivery(channel=channel, post_record=recovered_record) as recover_mocks:
            recovered = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0 + timedelta(minutes=10),
                today_snapshots={"quietguild": quiet_today, "flakyguild": flaky_recovered},
                prior_daily_snapshots={},
                baseline_snapshots={1: quiet_baseline, 2: flaky_baseline},
                registered_rows=(),
            )
        assert recovered.status is GuildRosterWatchPostStatus.POSTED
        assert recovered.departed_count == 1
        assert recovered.skipped_guild_count == 0
        assert recovered.recorded is True
        assert recovered.is_completed is True
        assert "Leaver (FlakyGuild)" in channel.send.await_args.kwargs["embed"].description
        recover_mocks.create_post.assert_awaited_once()

    async def test_partial_updates_post_and_report_skipped_guild_count(self) -> None:
        guild = _make_guild(guild_id=111)
        partial_channel = _make_channel(channel_id=777, guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[
                make_watched_guild(server_id=111, guild_name="QuietGuild", baseline_snapshot_id=1),
                make_watched_guild(server_id=111, guild_name="FlakyGuild", baseline_snapshot_id=2),
            ],
        )
        quiet_baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="QuietGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=("Stay",),
        )
        flaky_baseline = _make_snapshot(
            snapshot_id=2,
            guild_name="FlakyGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=("Leaver", "Other"),
        )
        quiet_with_departure = _make_snapshot(
            snapshot_id=12,
            guild_name="QuietGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=(),
        )
        partial_record = _make_post_record(server_id=111, utc_day=_DAY_2, departed_count=1, missing_guild_count=0)

        with _patch_delivery(channel=partial_channel, post_record=partial_record) as mocks:
            partial_update = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={"quietguild": quiet_with_departure},
                prior_daily_snapshots={},
                baseline_snapshots={1: quiet_baseline, 2: flaky_baseline},
                registered_rows=(),
            )
        assert partial_update.status is GuildRosterWatchPostStatus.POSTED
        assert partial_update.departed_count == 1
        assert partial_update.skipped_guild_count == 1
        assert partial_update.recorded is True
        assert partial_update.is_completed is True
        assert "Stay (QuietGuild)" in partial_channel.send.await_args.kwargs["embed"].description
        mocks.create_post.assert_awaited_once()

    async def test_delivers_departures_with_themed_non_pinging_embed(self) -> None:
        guild = _make_guild(guild_id=111)
        bot = MagicMock(spec=discord.Client)
        left_user = MagicMock(spec=discord.User)
        left_user.display_name = "LeftUser"
        bot.get_user.side_effect = lambda uid: left_user if uid == 55 else None

        channel = _make_channel(channel_id=777, guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=1)],
        )
        baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=("LinkedChar", "UnlinkedChar"),
        )
        today = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=(),
        )
        post_record = _make_post_record(server_id=111, utc_day=_DAY_2, departed_count=2, missing_guild_count=0)

        with _patch_delivery(channel=channel, embed_color=0xABCDEF, post_record=post_record) as mocks:
            single = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                bot=bot,
                curr_time=_T0,
                today_snapshots={"chanei": today},
                prior_daily_snapshots={},
                baseline_snapshots={1: baseline},
                registered_rows=(_make_user_character(char_id=1, user_id=55, name="LinkedChar"),),
            )

        assert single.status is GuildRosterWatchPostStatus.POSTED
        assert single.departed_count == 2
        assert single.page_count == 1
        assert single.messages_sent == 1
        assert single.recorded is True
        embed = channel.send.await_args.kwargs["embed"]
        assert embed.color.value == 0xABCDEF
        assert "LinkedChar (ChaneI) \u2022 [LeftUser](https://discord.com/users/55)" in embed.description
        assert "UnlinkedChar (ChaneI)" in embed.description
        _assert_non_pinging_mentions(channel.send.await_args.kwargs["allowed_mentions"])
        mocks.create_post.assert_awaited_once_with(
            server_id=111,
            utc_day=_DAY_2,
            departed_count=2,
            missing_guild_count=0,
            posted_at=_T0,
        )

    async def test_delivers_404_only_notice_with_themed_non_pinging_embed(self) -> None:
        guild = _make_guild(guild_id=111)
        channel = _make_channel(channel_id=777, guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="Vanished", baseline_snapshot_id=1)],
        )
        post_record = _make_post_record(server_id=111, utc_day=_DAY_2, departed_count=0, missing_guild_count=1)

        with _patch_delivery(channel=channel, embed_color=0x112233, post_record=post_record) as mocks:
            result = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                missing_guild_keys=("vanished",),
                today_snapshots={},
                prior_daily_snapshots={},
                baseline_snapshots={},
            )

        assert result.status is GuildRosterWatchPostStatus.POSTED
        assert result.departed_count == 0
        assert result.missing_guild_count == 1
        assert result.page_count == 1
        assert result.messages_sent == 1
        assert result.recorded is True
        channel.send.assert_awaited_once()
        send_kwargs = channel.send.await_args.kwargs
        sent_embed = send_kwargs["embed"]
        assert sent_embed.color.value == 0x112233
        assert GUILD_ROSTER_WATCH_MISSING_GUILDS_HEADING in sent_embed.description
        _assert_non_pinging_mentions(send_kwargs["allowed_mentions"])
        mocks.create_post.assert_awaited_once_with(
            server_id=111,
            utc_day=_DAY_2,
            departed_count=0,
            missing_guild_count=1,
            posted_at=_T0,
        )

    async def test_delivers_multipage_embeds_sequentially(self) -> None:
        guild = _make_guild(guild_id=111)
        multi_channel = _make_channel(channel_id=777, guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=1)],
        )
        big_baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=tuple(f"LongMemberName{i:03d}" for i in range(180)),
        )
        today = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=(),
        )
        multi_record = _make_post_record(server_id=111, utc_day=_DAY_2, departed_count=180, missing_guild_count=0)

        with _patch_delivery(channel=multi_channel, embed_color=0x123456, post_record=multi_record):
            multi = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={"chanei": today},
                prior_daily_snapshots={},
                baseline_snapshots={1: big_baseline},
                registered_rows=(),
            )

        assert multi.status is GuildRosterWatchPostStatus.POSTED
        assert multi.page_count >= 2
        assert multi.messages_sent == multi.page_count
        assert multi_channel.send.await_count == multi.page_count
        footers = [call.kwargs["embed"].footer.text for call in multi_channel.send.await_args_list]
        assert footers == [f"Page {i}/{multi.page_count}" for i in range(1, multi.page_count + 1)]

    async def test_handles_channel_resolution_failures_and_missing_thread_permissions(self) -> None:
        guild = _make_guild(guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="Vanished", baseline_snapshot_id=1)],
        )

        for status, expected_status in (
            (GuildChannelStatus.NOT_FOUND, GuildRosterWatchPostStatus.SKIPPED_MISSING_CHANNEL),
            (GuildChannelStatus.WRONG_GUILD, GuildRosterWatchPostStatus.SKIPPED_MISSING_CHANNEL),
            (GuildChannelStatus.TRANSIENT_ERROR, GuildRosterWatchPostStatus.FAILED_ERROR),
        ):
            with _patch_delivery(resolution_status=status) as mocks:
                res = await post_guild_roster_watch_update(
                    guild=guild,
                    config=config,
                    curr_time=_T0,
                    missing_guild_keys=("vanished",),
                    today_snapshots={},
                )
            assert res.status is expected_status
            mocks.create_post.assert_not_awaited()

        thread = _make_channel(
            channel_id=777,
            guild_id=111,
            channel_type=discord.ChannelType.public_thread,
            perms=discord.Permissions(view_channel=True, send_messages_in_threads=False, embed_links=False),
        )
        with _patch_delivery(channel=thread) as perm_mocks:
            perm_res = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                missing_guild_keys=("vanished",),
                today_snapshots={},
            )
        assert perm_res.status is GuildRosterWatchPostStatus.SKIPPED_MISSING_PERMISSIONS
        assert perm_res.missing_permissions == ("send_messages_in_threads", "embed_links")
        assert perm_res.is_retryable is False
        perm_mocks.create_post.assert_not_awaited()

    async def test_retries_completion_write_and_flags_reconciliation_on_exhaustion(self) -> None:
        guild = _make_guild(guild_id=111)
        channel = _make_channel(channel_id=777, guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="Vanished", baseline_snapshot_id=1)],
        )
        post_record = _make_post_record(server_id=111, utc_day=_DAY_2, departed_count=0, missing_guild_count=1)

        # Attempt 1 fails transiently, attempt 2 succeeds.
        with _patch_delivery(
            channel=channel,
            embed_color=0x224466,
            create_post_side_effect=[RuntimeError("blip"), post_record],
            patch_sleep=True,
        ) as mocks:
            recovered = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                missing_guild_keys=("vanished",),
                today_snapshots={},
            )
        assert recovered.status is GuildRosterWatchPostStatus.POSTED
        assert recovered.recorded is True
        assert mocks.create_post.await_count == 2
        assert mocks.sleep is not None
        mocks.sleep.assert_awaited_once()

        # All 3 attempts fail -> FAILED_ERROR requiring reconciliation without re-sending.
        with _patch_delivery(
            channel=channel,
            embed_color=0x224466,
            create_post_side_effect=RuntimeError("db down"),
            patch_sleep=True,
        ) as fail_mocks:
            unrecorded = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                missing_guild_keys=("vanished",),
                today_snapshots={},
            )
        assert fail_mocks.create_post.await_count == 3
        assert unrecorded.status is GuildRosterWatchPostStatus.FAILED_ERROR
        assert unrecorded.messages_sent == 1
        assert unrecorded.page_count == 1
        assert unrecorded.needs_record_reconciliation is True
        assert unrecorded.is_retryable is False

    async def test_send_failure_retryability_across_first_and_later_pages(self) -> None:
        guild = _make_guild(guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="BigGuild", baseline_snapshot_id=1)],
        )
        prior_members = tuple(f"MemberName{i:03d}" for i in range(170))
        baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="BigGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=prior_members,
        )
        today = _make_snapshot(
            snapshot_id=2,
            guild_name="BigGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=(),
        )

        # First-page transient 503 is retryable; Forbidden is not.
        ch_transient = _make_channel()
        ch_transient.send.side_effect = _make_http_exception(status=503)
        with _patch_delivery(channel=ch_transient, embed_color=0x333333):
            transient_res = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={"bigguild": today},
                prior_daily_snapshots={},
                baseline_snapshots={1: baseline},
                registered_rows=(),
            )
        assert transient_res.status is GuildRosterWatchPostStatus.FAILED_SEND
        assert transient_res.messages_sent == 0
        assert transient_res.is_retryable is True

        ch_forbidden = _make_channel()
        ch_forbidden.send.side_effect = discord.Forbidden(MagicMock(status=403), "forbidden")
        with _patch_delivery(channel=ch_forbidden, embed_color=0x333333):
            forbidden_res = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={"bigguild": today},
                prior_daily_snapshots={},
                baseline_snapshots={1: baseline},
                registered_rows=(),
            )
        assert forbidden_res.status is GuildRosterWatchPostStatus.FAILED_SEND
        assert forbidden_res.messages_sent == 0
        assert forbidden_res.is_retryable is False

        # Partial multi-page failure (page 1 sent, page 2 failed) is NOT retryable to avoid duplicate page 1.
        ch_partial = _make_channel()
        ch_partial.send.side_effect = [None, _make_http_exception(status=503)]
        with _patch_delivery(channel=ch_partial, embed_color=0x333333):
            partial_res = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={"bigguild": today},
                prior_daily_snapshots={},
                baseline_snapshots={1: baseline},
                registered_rows=(),
            )
        assert partial_res.status is GuildRosterWatchPostStatus.FAILED_SEND
        assert partial_res.page_count >= 2
        assert partial_res.messages_sent == 1
        assert partial_res.is_retryable is False

        # Non-HTTPException failure (e.g., TimeoutError) on page 2 preserves messages_sent so retries never double-post.
        ch_timeout_partial = _make_channel()
        ch_timeout_partial.send.side_effect = [None, TimeoutError("timed out")]
        with _patch_delivery(channel=ch_timeout_partial, embed_color=0x333333):
            timeout_partial_res = await post_guild_roster_watch_update(
                guild=guild,
                config=config,
                curr_time=_T0,
                today_snapshots={"bigguild": today},
                prior_daily_snapshots={},
                baseline_snapshots={1: baseline},
                registered_rows=(),
            )
        assert timeout_partial_res.status is GuildRosterWatchPostStatus.FAILED_ERROR
        assert timeout_partial_res.page_count >= 2
        assert timeout_partial_res.messages_sent == 1
        assert timeout_partial_res.is_retryable is False
        assert timeout_partial_res.needs_record_reconciliation is False

    async def test_concurrent_calls_serialize_under_lock_and_post_once(self) -> None:
        guild = _make_guild(guild_id=111)
        posted_ids: set[int] = set()
        first_send_entered = asyncio.Event()
        release_first_send = asyncio.Event()
        ch_locked = _make_channel()

        async def _slow_send(**kwargs: object) -> None:
            first_send_entered.set()
            await release_first_send.wait()

        ch_locked.send.side_effect = _slow_send

        async def _fake_get_posted(*, utc_day: date) -> set[int]:
            return set(posted_ids)

        async def _fake_create_post(
            *,
            server_id: int,
            utc_day: date,
            departed_count: int,
            missing_guild_count: int,
            posted_at: datetime,
        ) -> GuildRosterWatchPostRecord:
            posted_ids.add(server_id)
            return _make_post_record(
                server_id=server_id,
                utc_day=utc_day,
                departed_count=departed_count,
                missing_guild_count=missing_guild_count,
                posted_at=posted_at,
            )

        locks: KeyedAsyncLock[tuple[int, date]] = KeyedAsyncLock()
        missing_cfg = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="Vanished", baseline_snapshot_id=1)],
        )
        with _patch_delivery(
            get_posted_side_effect=_fake_get_posted,
            create_post_side_effect=_fake_create_post,
            channel=ch_locked,
            embed_color=0x333333,
        ):
            task_1 = asyncio.create_task(
                post_guild_roster_watch_update(
                    guild=guild,
                    config=missing_cfg,
                    curr_time=_T0,
                    missing_guild_keys=("vanished",),
                    today_snapshots={},
                    locks=locks,
                )
            )
            await first_send_entered.wait()
            task_2 = asyncio.create_task(
                post_guild_roster_watch_update(
                    guild=guild,
                    config=missing_cfg,
                    curr_time=_T0,
                    missing_guild_keys=("vanished",),
                    today_snapshots={},
                    locks=locks,
                )
            )
            await asyncio.sleep(0)
            assert not task_2.done()
            release_first_send.set()
            res_1, res_2 = await asyncio.gather(task_1, task_2)

        assert isinstance(res_1, GuildRosterWatchPostResult)
        assert isinstance(res_2, GuildRosterWatchPostResult)
        assert {res_1.status, res_2.status} == {
            GuildRosterWatchPostStatus.POSTED,
            GuildRosterWatchPostStatus.SKIPPED_ALREADY_POSTED,
        }
        assert ch_locked.send.await_count == 1
        assert len(locks) == 0
