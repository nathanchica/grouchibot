"""Shared constants and builders for guild applications config mutation tests."""

from datetime import UTC, datetime

from data.guild_applications.models import GuildApplication
from domain.classicrank.models import ClassicRankGuild, ClassicRankGuildRosterMember
from domain.guild_applications.constants import GuildApplicationStatus

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)


def make_cr_guild(*, name: str = "Hive", roster: tuple[ClassicRankGuildRosterMember, ...] = ()) -> ClassicRankGuild:
    return ClassicRankGuild(world="windia", name=name, members=len(roster), roster=roster)


def make_app(
    *,
    app_id: int,
    server_id: int = 100,
    applicant_user_id: int = 200,
    status: GuildApplicationStatus = GuildApplicationStatus.OPEN,
    thread_id: int | None = 700,
) -> GuildApplication:
    return GuildApplication(
        id=app_id,
        guild_config_id=None if status == GuildApplicationStatus.GUILD_REMOVED else 1,
        server_id=server_id,
        world="windia",
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=applicant_user_id,
        status=status,
        submitted_at=NOW if status != GuildApplicationStatus.DRAFT else None,
        thread_id=thread_id,
        last_activity_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
