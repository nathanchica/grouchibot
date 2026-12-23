import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.classicrank.constants import ClassicRankGuildSnapshotKind
from data.classicrank.models import ClassicRankGuildRosterSnapshotRecord
from data.classicrank.types import ClassicRankGuild, ClassicRankGuildRosterMember
from data.classicrank.validators import normalize_classicrank_guild_name_key
from data.user_characters.models import UserCharacter
from services.classicrank import guild_roster_watch as service
from services.classicrank.errors import ClassicRankError
from services.classicrank.guild_roster_watch import (
    capture_daily_guild_rosters,
    collect_watched_guild_targets,
    compute_guild_roster_departures,
)
from services.classicrank.guild_roster_watch_types import (
    DepartedGuildMember,
    GuildRosterCaptureResult,
)
from tests.factories import make_guild_roster_watch_config, make_watched_guild
from utils.user import clear_display_name_cache

_DAY_1 = date(2026, 12, 22)
_DAY_2 = date(2026, 12, 23)
_T0 = datetime(2026, 12, 23, 0, 1, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset_display_name_cache() -> Iterator[None]:
    """Ensures cached Discord display names never leak across tests even when an assertion fails."""
    clear_display_name_cache()
    yield
    clear_display_name_cache()


def _make_cr_guild(
    *,
    name: str,
    world: str = "windia",
    member_names: tuple[str, ...] = ("Alice", "Bob"),
    probably_left_names: tuple[str, ...] = (),
) -> ClassicRankGuild:
    roster = tuple(
        ClassicRankGuildRosterMember(
            name=member_name,
            world=world,
            level=100,
            probably_left=member_name in probably_left_names,
        )
        for member_name in member_names
    )
    return ClassicRankGuild(
        world=world,
        name=name,
        display_name=f"{name} Banner",
        members=len(roster),
        roster=roster,
    )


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


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.me = MagicMock(spec=discord.Member)
    guild.get_member = MagicMock(return_value=None)
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "not found"))
    guild.get_channel_or_thread = MagicMock(return_value=None)
    guild.get_channel = MagicMock(return_value=None)
    return guild


def _make_mock_cr_client() -> MagicMock:
    client = MagicMock()
    client.fetch_guild = AsyncMock()
    client.sleep_read_pace = AsyncMock()
    return client


class TestGuildRosterWatchTypes:
    """Validation rules for guild roster watch DTOs."""

    def test_departed_guild_member_validates_user_id(self) -> None:
        with pytest.raises(ValueError, match="user_id"):
            DepartedGuildMember(character_name="Alice", guild_name="ChaneI", user_id=0)
        with pytest.raises(ValueError, match="user_id"):
            DepartedGuildMember(character_name="Alice", guild_name="ChaneI", user_id=-5)
        with pytest.raises(ValueError, match="user_id"):
            DepartedGuildMember(character_name="Alice", guild_name="ChaneI", user_id=True)


class TestCaptureDailyGuildRosters:
    """Daily ClassicRank guild roster capture, deduplication, pacing, and error classification."""

    async def test_validation_errors_and_empty_targets(self) -> None:
        with pytest.raises(ValueError, match="utc_day must be a date"):
            await capture_daily_guild_rosters(curr_time=_T0, utc_day=_T0)
        with pytest.raises(ValueError, match="world"):
            await capture_daily_guild_rosters(curr_time=_T0, world="bad world!")
        with pytest.raises(ValueError, match="guild_names"):
            await capture_daily_guild_rosters(curr_time=_T0, guild_names="ChaneI")

        cr_client = _make_mock_cr_client()
        with (
            patch.object(service, "get_active_guild_roster_watch_configs", new=AsyncMock(return_value=[])),
            patch.object(service, "record_classicrank_guild_daily_snapshot", new=AsyncMock()) as mock_record,
        ):
            result = await capture_daily_guild_rosters(curr_time=_T0, client=cr_client)

        assert result == GuildRosterCaptureResult(
            utc_day=_DAY_2,
            captured_at=_T0,
            total_guilds=0,
            persisted_count=0,
        )
        assert result.is_complete is True
        assert result.is_auth_failure is False
        assert result.is_transient_failure is False
        cr_client.fetch_guild.assert_not_awaited()
        cr_client.sleep_read_pace.assert_not_awaited()
        mock_record.assert_not_awaited()

    async def test_deduplicates_paces_and_preserves_probably_left(self) -> None:
        pst = timezone(timedelta(hours=-8))
        local_now = datetime(2026, 12, 22, 16, 1, 0, tzinfo=pst)
        expected_utc = local_now.astimezone(UTC)

        configs = [
            make_guild_roster_watch_config(server_id=111, channel_id=10, guild_names=("ChaneI", "Caf\u00e9")),
            make_guild_roster_watch_config(server_id=222, channel_id=20, guild_names=("chanei", "CAFE\u0301", "Omega")),
        ]
        targets = collect_watched_guild_targets(configs=configs)
        assert [target.name for target in targets] == ["ChaneI", "Caf\u00e9", "Omega"]

        chanei_payload = _make_cr_guild(name="ChaneI", member_names=("Lumi", "Ghost"), probably_left_names=("Ghost",))
        cafe_payload = _make_cr_guild(name="Caf\u00e9", member_names=("Bean",))
        omega_payload = _make_cr_guild(name="Omega", member_names=("Alpha",))

        cr_client = _make_mock_cr_client()
        cr_client.fetch_guild.side_effect = [chanei_payload, cafe_payload, omega_payload]

        # Simulate an existing daily snapshot for Omega returning None so captured_guild_keys still includes it.
        record_mock = AsyncMock(
            side_effect=[
                _make_snapshot(snapshot_id=10, guild_name="ChaneI"),
                _make_snapshot(snapshot_id=11, guild_name="Caf\u00e9"),
                None,
            ]
        )
        with patch.object(service, "record_classicrank_guild_daily_snapshot", new=record_mock):
            result = await capture_daily_guild_rosters(
                curr_time=local_now,
                client=cr_client,
                active_configs=configs,
            )

        assert result.utc_day == date(2026, 12, 23)
        assert result.captured_at == expected_utc
        assert result.total_guilds == 3
        assert result.persisted_count == 2
        assert result.captured_guild_keys == ("chanei", "caf\u00e9", "omega")
        assert result.is_complete is True
        # Pacing runs strictly between consecutive distinct API requests (2 sleeps for 3 fetches).
        assert cr_client.sleep_read_pace.await_count == 2
        assert [call.kwargs["name"] for call in cr_client.fetch_guild.await_args_list] == [
            "ChaneI",
            "Caf\u00e9",
            "Omega",
        ]

        first_saved_guild = record_mock.await_args_list[0].kwargs["guild"]
        assert any(member.name == "Ghost" and member.probably_left for member in first_saved_guild.roster)

    async def test_separates_invalid_404_and_transient_errors(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        cr_client = _make_mock_cr_client()
        cr_client.fetch_guild.side_effect = [
            ClassicRankError.not_found(name="Disbanded", world="windia"),
            ClassicRankError.upstream_unavailable(status_code=503, reason="down"),
            _make_cr_guild(name="Healthy", member_names=("Hero",)),
        ]
        with (
            caplog.at_level(logging.WARNING, logger=service.__name__),
            patch.object(
                service,
                "record_classicrank_guild_daily_snapshot",
                new=AsyncMock(return_value=_make_snapshot(guild_name="Healthy")),
            ) as mock_record,
        ):
            result = await capture_daily_guild_rosters(
                curr_time=_T0,
                client=cr_client,
                guild_names=("Bad/Name", "Disbanded", "Flaky", "Healthy"),
            )

        assert result.total_guilds == 4
        assert result.persisted_count == 1
        assert result.invalid_guild_names == ("Bad/Name",)
        assert result.missing_guild_keys == ("disbanded",)
        assert result.missing_guild_names == ("Disbanded",)
        assert result.failed_guild_keys == ("flaky",)
        assert result.failed_guild_names == ("Flaky",)
        assert result.captured_guild_keys == ("healthy",)
        assert result.is_complete is False
        assert result.is_auth_failure is False
        assert result.is_transient_failure is True
        # Only the 3 path-safe names hit ClassicRank, with 2 pacing sleeps between them.
        assert cr_client.fetch_guild.await_count == 3
        assert cr_client.sleep_read_pace.await_count == 2
        mock_record.assert_awaited_once()

        # A pure 404 pass stays complete without persisting anything.
        cr_client.fetch_guild.side_effect = ClassicRankError.not_found(name="GhostGuild", world="windia")
        with patch.object(service, "record_classicrank_guild_daily_snapshot", new=AsyncMock()) as mock_404_record:
            only_404 = await capture_daily_guild_rosters(curr_time=_T0, client=cr_client, guild_names=("GhostGuild",))
        assert only_404.is_complete is True
        assert only_404.missing_guild_names == ("GhostGuild",)
        mock_404_record.assert_not_awaited()

    async def test_halts_on_rate_limit(self) -> None:
        cr_client = _make_mock_cr_client()
        cr_client.fetch_guild.side_effect = [
            _make_cr_guild(name="First"),
            ClassicRankError.rate_limited(retry_after_seconds=30.0),
        ]
        with patch.object(
            service,
            "record_classicrank_guild_daily_snapshot",
            new=AsyncMock(return_value=_make_snapshot(guild_name="First")),
        ):
            rate_limited = await capture_daily_guild_rosters(
                curr_time=_T0,
                client=cr_client,
                guild_names=("First", "Second", "Third"),
            )

        assert rate_limited.captured_guild_keys == ("first",)
        assert rate_limited.failed_guild_keys == ("second", "third")
        assert rate_limited.failed_guild_names == ("Second", "Third")
        assert rate_limited.is_transient_failure is True
        assert rate_limited.is_auth_failure is False
        assert cr_client.fetch_guild.await_count == 2

    async def test_halts_on_auth_failed_and_overrides_prior_transient_error(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        cr_client = _make_mock_cr_client()
        cr_client.fetch_guild.side_effect = ClassicRankError.auth_failed(status_code=401, reason="bad key")
        with (
            caplog.at_level(logging.ERROR, logger=service.__name__),
            patch.object(service, "record_classicrank_guild_daily_snapshot", new=AsyncMock()) as mock_auth_record,
        ):
            auth_failed = await capture_daily_guild_rosters(
                curr_time=_T0,
                client=cr_client,
                guild_names=("First", "Second"),
            )

        assert auth_failed.failed_guild_keys == ("first", "second")
        assert auth_failed.is_auth_failure is True
        assert auth_failed.is_transient_failure is False
        assert auth_failed.is_complete is False
        assert any(rec.levelno == logging.ERROR for rec in caplog.records)
        mock_auth_record.assert_not_awaited()

        # AUTH_FAILED overrides an earlier transient 503 so alerting and scheduler gating classify auth failure.
        caplog.clear()
        cr_client.fetch_guild.side_effect = [
            ClassicRankError.upstream_unavailable(status_code=503, reason="blip"),
            ClassicRankError.auth_failed(status_code=401, reason="expired"),
        ]
        with (
            caplog.at_level(logging.ERROR, logger=service.__name__),
            patch.object(service, "record_classicrank_guild_daily_snapshot", new=AsyncMock()),
        ):
            mixed_auth = await capture_daily_guild_rosters(
                curr_time=_T0,
                client=cr_client,
                guild_names=("First", "Second", "Third"),
            )

        assert mixed_auth.failed_guild_keys == ("first", "second", "third")
        assert mixed_auth.is_auth_failure is True
        assert mixed_auth.is_transient_failure is False
        assert any(rec.levelno == logging.ERROR for rec in caplog.records)

    async def test_rejects_world_or_name_mismatch_and_server_invalid_name(self) -> None:
        cr_client = _make_mock_cr_client()
        cr_client.fetch_guild.side_effect = [
            _make_cr_guild(name="Alpha", world="zenith"),
            _make_cr_guild(name="DifferentGuild", world="windia"),
            ClassicRankError.invalid_name(name="BadServerSide", reason="bad_request"),
        ]
        with patch.object(service, "record_classicrank_guild_daily_snapshot", new=AsyncMock()) as mock_record:
            result = await capture_daily_guild_rosters(
                curr_time=_T0,
                client=cr_client,
                guild_names=("Alpha", "Beta", "BadServerSide"),
            )

        assert result.failed_guild_keys == ("alpha", "beta")
        assert result.invalid_guild_names == ("BadServerSide",)
        assert result.persisted_count == 0
        assert result.is_transient_failure is True
        mock_record.assert_not_awaited()


class TestComputeGuildRosterDepartures:
    """Departure diffing, baseline isolation, snapshot normalization, and user resolution."""

    async def test_nfc_case_probably_left_and_rejoins(self) -> None:
        guild = _make_guild(guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=1)],
        )
        baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=date(2026, 12, 20),
            captured_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            member_names=("Alice", "Caf\u00e9", "Ghost", "Rejoiner"),
        )
        # Day 1 prior snapshot: Ghost still listed (probably_left ignored), Cafe uses NFD/uppercase,
        # Rejoiner left and rejoined between checks so they are still present.
        day_1_prior = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 1, tzinfo=UTC),
            member_names=("alice", "CAFE\u0301", "Ghost", "Rejoiner"),
        )
        # Day 2 snapshot: Ghost vanished and Rejoiner left again; Alice and Cafe remain.
        day_2_today = _make_snapshot(
            snapshot_id=3,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("ALICE", "caf\u00e9"),
        )

        diff = await compute_guild_roster_departures(
            guild=guild,
            config=config,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": day_2_today},
            prior_daily_snapshots={"chanei": day_1_prior},
            baseline_snapshots={1: baseline},
            registered_rows=(),
        )

        assert [d.character_name for d in diff.departures] == ["Ghost", "Rejoiner"]
        assert all(d.user_id is None for d in diff.departures)
        assert diff.evaluated_guild_names == ("ChaneI",)
        assert diff.source_captured_at == _T0

    async def test_midday_registration_baseline_isolation(self) -> None:
        # Server A was already watching before Day 1 00:01 UTC; Server B registered mid-day at Day 1 12:00 UTC.
        day_1_daily = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 1, tzinfo=UTC),
            member_names=("Alice", "AlreadyLeftBeforeB", "StillHere"),
        )
        baseline_a = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=date(2026, 12, 19),
            captured_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
            member_names=("Alice", "AlreadyLeftBeforeB", "StillHere"),
        )
        baseline_b = _make_snapshot(
            snapshot_id=3,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
            member_names=("Alice", "StillHere"),
        )
        day_2_today = _make_snapshot(
            snapshot_id=4,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("StillHere",),
        )

        cfg_a = make_guild_roster_watch_config(
            server_id=111,
            channel_id=1,
            guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=1)],
        )
        cfg_b = make_guild_roster_watch_config(
            server_id=222,
            channel_id=2,
            guilds=[make_watched_guild(server_id=222, guild_name="ChaneI", baseline_snapshot_id=3)],
        )

        diff_a = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=111),
            config=cfg_a,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": day_2_today},
            prior_daily_snapshots={"chanei": day_1_daily},
            baseline_snapshots={1: baseline_a},
            registered_rows=(),
        )
        diff_b = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=222),
            config=cfg_b,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": day_2_today},
            prior_daily_snapshots={"chanei": day_1_daily},
            baseline_snapshots={3: baseline_b},
            registered_rows=(),
        )

        assert [d.character_name for d in diff_a.departures] == ["Alice", "AlreadyLeftBeforeB"]
        assert [d.character_name for d in diff_b.departures] == ["Alice"]

    async def test_same_day_registration_after_and_before_capture(self) -> None:
        day_1_daily = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 1, tzinfo=UTC),
            member_names=("Alice", "AlreadyLeftBeforeB", "StillHere"),
        )
        day_2_today = _make_snapshot(
            snapshot_id=4,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("StillHere",),
        )

        # Same-day registration after today's shared snapshot was captured produces zero retroactive alerts
        # and must not pollute evaluated_guild_names or source_captured_at.
        late_baseline = _make_snapshot(
            snapshot_id=5,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_2,
            captured_at=_T0 + timedelta(minutes=5),
            member_names=("StillHere",),
        )
        cfg_late = make_guild_roster_watch_config(
            server_id=333,
            channel_id=3,
            guilds=[make_watched_guild(server_id=333, guild_name="ChaneI", baseline_snapshot_id=5)],
        )
        diff_late = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=333),
            config=cfg_late,
            utc_day=_DAY_2,
            curr_time=_T0 + timedelta(minutes=10),
            today_snapshots={"chanei": day_2_today},
            prior_daily_snapshots={"chanei": day_1_daily},
            baseline_snapshots={5: late_baseline},
            registered_rows=(),
        )
        assert diff_late.departures == ()
        assert diff_late.evaluated_guild_names == ()
        assert diff_late.skipped_guild_names == ()
        assert diff_late.source_captured_at is None

        # Same-day registration before today's capture diffs cleanly against the registration baseline.
        early_baseline = _make_snapshot(
            snapshot_id=50,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_2,
            captured_at=_T0 - timedelta(minutes=5),
            member_names=("EarlyLeaver", "StillHere"),
        )
        cfg_early = make_guild_roster_watch_config(
            server_id=444,
            channel_id=4,
            guilds=[make_watched_guild(server_id=444, guild_name="ChaneI", baseline_snapshot_id=50)],
        )
        diff_early = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=444),
            config=cfg_early,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": day_2_today},
            prior_daily_snapshots={"chanei": day_1_daily},
            baseline_snapshots={50: early_baseline},
            registered_rows=(),
        )
        assert [d.character_name for d in diff_early.departures] == ["EarlyLeaver"]
        assert diff_early.evaluated_guild_names == ("ChaneI",)
        assert diff_early.source_captured_at == _T0

    async def test_rejects_missing_baseline_and_wrong_day_snapshot(self) -> None:
        day_1_daily = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 1, tzinfo=UTC),
            member_names=("Alice", "AlreadyLeftBeforeB", "StillHere"),
        )
        day_2_today = _make_snapshot(
            snapshot_id=4,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("StillHere",),
        )
        baseline_a = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=date(2026, 12, 19),
            captured_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
            member_names=("Alice", "AlreadyLeftBeforeB", "StillHere"),
        )
        cfg_a = make_guild_roster_watch_config(
            server_id=111,
            channel_id=1,
            guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=1)],
        )
        cfg_late = make_guild_roster_watch_config(
            server_id=333,
            channel_id=3,
            guilds=[make_watched_guild(server_id=333, guild_name="ChaneI", baseline_snapshot_id=5)],
        )

        # Missing baseline and mismatched today_snapshot are rejected without polluting evaluated names or timestamp.
        diff_missing_baseline = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=333),
            config=cfg_late,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": day_2_today},
            prior_daily_snapshots={"chanei": day_1_daily},
            baseline_snapshots={},
            registered_rows=(),
        )
        assert diff_missing_baseline.departures == ()
        assert diff_missing_baseline.evaluated_guild_names == ()
        assert diff_missing_baseline.skipped_guild_names == ("ChaneI",)
        assert diff_missing_baseline.source_captured_at is None

        mismatched_baseline = _make_snapshot(
            snapshot_id=5,
            guild_name="OtherGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=date(2026, 12, 19),
            captured_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
            member_names=("Alice",),
        )
        diff_mismatched_baseline = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=333),
            config=cfg_late,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": day_2_today},
            prior_daily_snapshots={"chanei": day_1_daily},
            baseline_snapshots={5: mismatched_baseline},
            registered_rows=(),
        )
        assert diff_mismatched_baseline.departures == ()
        assert diff_mismatched_baseline.evaluated_guild_names == ()
        assert diff_mismatched_baseline.skipped_guild_names == ("ChaneI",)
        assert diff_mismatched_baseline.source_captured_at is None

        wrong_day_today = _make_snapshot(
            snapshot_id=51,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 1, tzinfo=UTC),
            member_names=(),
        )
        diff_wrong_day = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=111),
            config=cfg_a,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": wrong_day_today},
            prior_daily_snapshots={},
            baseline_snapshots={1: baseline_a},
            registered_rows=(),
        )
        assert diff_wrong_day.departures == ()
        assert diff_wrong_day.evaluated_guild_names == ()
        assert diff_wrong_day.skipped_guild_names == ("ChaneI",)
        assert diff_wrong_day.source_captured_at is None

    async def test_leave_rejoin_leave_cycle_across_days(self) -> None:
        baseline_a = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=date(2026, 12, 19),
            captured_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
            member_names=("Alice", "AlreadyLeftBeforeB", "StillHere"),
        )
        day_2_today = _make_snapshot(
            snapshot_id=4,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("StillHere",),
        )
        cfg_a = make_guild_roster_watch_config(
            server_id=111,
            channel_id=1,
            guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=1)],
        )

        day_3 = date(2026, 12, 24)
        day_3_time = datetime(2026, 12, 24, 0, 1, tzinfo=UTC)
        day_4 = date(2026, 12, 25)
        day_4_time = datetime(2026, 12, 25, 0, 1, tzinfo=UTC)
        rejoin_day_3 = _make_snapshot(
            snapshot_id=60,
            guild_name="ChaneI",
            utc_day=day_3,
            captured_at=day_3_time,
            member_names=("StillHere", "Alice"),
        )
        leave_again_day_4 = _make_snapshot(
            snapshot_id=61,
            guild_name="ChaneI",
            utc_day=day_4,
            captured_at=day_4_time,
            member_names=("StillHere",),
        )

        diff_rejoin = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=111),
            config=cfg_a,
            utc_day=day_3,
            curr_time=day_3_time,
            today_snapshots={"chanei": rejoin_day_3},
            prior_daily_snapshots={"chanei": day_2_today},
            baseline_snapshots={1: baseline_a},
            registered_rows=(),
        )
        assert diff_rejoin.departures == ()

        diff_leave_again = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=111),
            config=cfg_a,
            utc_day=day_4,
            curr_time=day_4_time,
            today_snapshots={"chanei": leave_again_day_4},
            prior_daily_snapshots={"chanei": rejoin_day_3},
            baseline_snapshots={1: baseline_a},
            registered_rows=(),
        )
        assert [d.character_name for d in diff_leave_again.departures] == ["Alice"]

    async def test_multi_day_outage_and_404_recovery_diff_against_last_good_snapshot(self) -> None:
        baseline_a = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=date(2026, 12, 19),
            captured_at=datetime(2026, 12, 19, 10, 0, tzinfo=UTC),
            member_names=("Alice", "AlreadyLeftBeforeB", "StillHere"),
        )
        day_2_today = _make_snapshot(
            snapshot_id=4,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("StillHere",),
        )
        cfg_a = make_guild_roster_watch_config(
            server_id=111,
            channel_id=1,
            guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=1)],
        )

        # Multi-day outage: prior daily snapshot from 3 days ago still catches departures.
        outage_prior = _make_snapshot(
            snapshot_id=6,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=date(2026, 12, 20),
            captured_at=datetime(2026, 12, 20, 0, 1, tzinfo=UTC),
            member_names=("Alice", "OutageLeaver", "StillHere"),
        )
        diff_outage = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=111),
            config=cfg_a,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": day_2_today},
            prior_daily_snapshots={"chanei": outage_prior},
            baseline_snapshots={1: baseline_a},
            registered_rows=(),
        )
        assert [d.character_name for d in diff_outage.departures] == ["Alice", "OutageLeaver"]

        # Recovery after a prior 404 day diffs cleanly against the last known good daily snapshot.
        recovery_today = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("  stayhere\u200b  ",),
        )
        recovery_baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=date(2026, 12, 19),
            captured_at=datetime(2026, 12, 19, 0, 1, tzinfo=UTC),
            member_names=("StayHere", "LeftDuring404"),
        )
        recovery_prior = _make_snapshot(
            snapshot_id=3,
            guild_name="ChaneI",
            utc_day=date(2026, 12, 20),
            captured_at=datetime(2026, 12, 20, 0, 1, tzinfo=UTC),
            member_names=("StayHere", "LeftDuring404"),
        )
        recovery_diff = await compute_guild_roster_departures(
            guild=_make_guild(guild_id=111),
            config=make_guild_roster_watch_config(
                server_id=111,
                channel_id=777,
                guilds=[make_watched_guild(server_id=111, guild_name="ChaneI", baseline_snapshot_id=1)],
            ),
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"chanei": recovery_today},
            prior_daily_snapshots={"chanei": recovery_prior},
            baseline_snapshots={1: recovery_baseline},
            registered_rows=(),
        )
        assert [d.character_name for d in recovery_diff.departures] == ["LeftDuring404"]

    async def test_404_skip_and_left_discord_user_resolution(self) -> None:
        guild = _make_guild(guild_id=111)

        in_server_member = MagicMock(spec=discord.Member)
        in_server_member.display_name = "InServerNick"
        guild.get_member.side_effect = lambda uid: in_server_member if uid == 10 else None

        bot = MagicMock(spec=discord.Client)
        cached_left_user = MagicMock(spec=discord.User)
        cached_left_user.display_name = "LeftServerUser"
        fetched_left_user = MagicMock(spec=discord.User)
        fetched_left_user.display_name = "FetchedGlobalUser"
        bot.get_user.side_effect = lambda uid: cached_left_user if uid == 20 else None
        bot.fetch_user = AsyncMock(
            side_effect=lambda uid: (
                fetched_left_user
                if uid == 30
                else (_ for _ in ()).throw(discord.NotFound(MagicMock(status=404), "gone"))
            )
        )

        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[
                make_watched_guild(server_id=111, guild_name="ActiveGuild", baseline_snapshot_id=1),
                make_watched_guild(server_id=111, guild_name="MissingGuild", baseline_snapshot_id=2),
                make_watched_guild(server_id=111, guild_name="TransientFailGuild", baseline_snapshot_id=3),
            ],
        )
        baseline = _make_snapshot(
            snapshot_id=1,
            guild_name="ActiveGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=("CharInServer", "CharCachedLeft", "CharFetchedLeft", "CharGone", "CharUnreg"),
        )
        today = _make_snapshot(
            snapshot_id=10,
            guild_name="ActiveGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=(),
        )
        registered_rows = (
            _make_user_character(char_id=1, user_id=10, name="charinserver"),
            _make_user_character(char_id=2, user_id=20, name="CharCachedLeft"),
            _make_user_character(char_id=3, user_id=30, name="CharFetchedLeft"),
            _make_user_character(char_id=4, user_id=40, name="CharGone"),
        )

        diff = await compute_guild_roster_departures(
            guild=guild,
            config=config,
            bot=bot,
            utc_day=_DAY_2,
            curr_time=_T0,
            missing_guild_keys=("  MISSINGGUILD  ",),
            today_snapshots={"activeguild": today},
            prior_daily_snapshots={},
            baseline_snapshots={1: baseline},
            registered_rows=registered_rows,
        )

        by_char = {entry.character_name: entry for entry in diff.departures}
        assert by_char["CharInServer"].user_id == 10
        assert by_char["CharInServer"].user_display_name == "InServerNick"
        assert by_char["CharCachedLeft"].user_id == 20
        assert by_char["CharCachedLeft"].user_display_name == "LeftServerUser"
        assert by_char["CharFetchedLeft"].user_id == 30
        assert by_char["CharFetchedLeft"].user_display_name == "FetchedGlobalUser"
        assert by_char["CharGone"].user_id == 40
        assert by_char["CharGone"].user_display_name == "User 40"
        assert by_char["CharUnreg"].user_id is None
        assert by_char["CharUnreg"].user_display_name is None
        assert diff.missing_guild_names == ("MissingGuild",)
        assert diff.skipped_guild_names == ("TransientFailGuild",)

    async def test_normalization_and_db_loader_paths(self) -> None:
        guild = _make_guild(guild_id=111)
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
            member_names=("StayHere", "  Gone\u200bChar "),
        )
        today = _make_snapshot(
            snapshot_id=2,
            guild_name="ChaneI",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("  stayhere\u200b  ",),
        )
        user_char = _make_user_character(char_id=1, user_id=77, name="  gonechar  ")

        # Non-injected DB loader path fetches today, prior, baseline, and user_characters and matches stripped keys.
        with (
            patch.object(
                service,
                "get_classicrank_guild_daily_snapshots_for_day",
                new=AsyncMock(return_value={"chanei": today}),
            ) as mock_today,
            patch.object(
                service,
                "get_latest_prior_classicrank_guild_daily_snapshots",
                new=AsyncMock(return_value={}),
            ) as mock_prior,
            patch.object(
                service,
                "get_classicrank_guild_roster_snapshots_by_ids",
                new=AsyncMock(return_value={1: baseline}),
            ) as mock_baselines,
            patch.object(service, "get_all_user_characters", new=AsyncMock(return_value=[user_char])) as mock_chars,
        ):
            diff = await compute_guild_roster_departures(
                guild=guild,
                config=config,
                utc_day=_DAY_2,
                curr_time=_T0,
            )

        mock_today.assert_awaited_once_with(normalized_guild_names=["chanei"], utc_day=_DAY_2, world="windia")
        mock_prior.assert_awaited_once_with(normalized_guild_names=["chanei"], before_day=_DAY_2, world="windia")
        mock_baselines.assert_awaited_once_with(snapshot_ids=[1])
        mock_chars.assert_awaited_once()
        assert [d.character_name for d in diff.departures] == ["GoneChar"]
        assert diff.departures[0].user_id == 77

        # Short-circuit: when today has no snapshots, skip prior/baseline/user_characters queries.
        with (
            patch.object(
                service,
                "get_classicrank_guild_daily_snapshots_for_day",
                new=AsyncMock(return_value={}),
            ),
            patch.object(service, "get_latest_prior_classicrank_guild_daily_snapshots", new=AsyncMock()) as skip_prior,
            patch.object(service, "get_classicrank_guild_roster_snapshots_by_ids", new=AsyncMock()) as skip_base,
            patch.object(service, "get_all_user_characters", new=AsyncMock()) as skip_chars,
        ):
            empty_diff = await compute_guild_roster_departures(
                guild=guild,
                config=config,
                utc_day=_DAY_2,
                curr_time=_T0,
            )
        assert empty_diff.departures == ()
        skip_prior.assert_not_awaited()
        skip_base.assert_not_awaited()
        skip_chars.assert_not_awaited()

    async def test_legacy_non_path_safe_guild_is_skipped_without_blocking(self) -> None:
        guild = _make_guild(guild_id=111)
        config = make_guild_roster_watch_config(
            server_id=111,
            channel_id=777,
            guilds=[
                make_watched_guild(server_id=111, guild_name="Legacy/Guild", baseline_snapshot_id=1),
                make_watched_guild(server_id=111, guild_name="ValidGuild", baseline_snapshot_id=2),
            ],
        )
        baseline = _make_snapshot(
            snapshot_id=2,
            guild_name="ValidGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.REGISTRATION,
            utc_day=_DAY_1,
            captured_at=datetime(2026, 12, 22, 0, 0, tzinfo=UTC),
            member_names=("Hero",),
        )
        today = _make_snapshot(
            snapshot_id=10,
            guild_name="ValidGuild",
            snapshot_kind=ClassicRankGuildSnapshotKind.DAILY,
            utc_day=_DAY_2,
            captured_at=_T0,
            member_names=("Hero",),
        )

        diff = await compute_guild_roster_departures(
            guild=guild,
            config=config,
            utc_day=_DAY_2,
            curr_time=_T0,
            today_snapshots={"validguild": today},
            prior_daily_snapshots={},
            baseline_snapshots={2: baseline},
            registered_rows=(),
        )
        assert diff.departures == ()
        assert diff.missing_guild_names == ()
        assert diff.skipped_guild_names == ()
        assert diff.evaluated_guild_names == ("ValidGuild",)
