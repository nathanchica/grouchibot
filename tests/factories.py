from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import discord
from discord import app_commands
from discord.ext import commands

from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.validators import normalize_classicrank_guild_name_key
from data.daily_levelup.models import ServerDailyLevelupConfig, ServerDailyLevelupRole
from data.guild_roster_watch.models import ServerGuildRosterWatchConfig, ServerGuildRosterWatchGuild
from data.party.constants import PartyAccess, PartyCategory, PartyKind, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.rotation.constants import ROTATION_DEFAULT_TEAM_NAME, RotationStatus
from data.rotation.models import Rotation, RotationSlot, RotationTeam
from data.server_config.constants import DEFAULT_EMBED_COLOR, EmbedColor, ServerConfigRoleType
from data.server_config.models import ServerConfig, ServerConfigRole
from data.timeout.models import UserTimeout

_DEFAULT_CREATED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def make_server_config(
    *,
    server_id: int = 111,
    embed_color: EmbedColor = DEFAULT_EMBED_COLOR,
    admin_role_ids: tuple[int, ...] | list[int] = (),
    blocked_role_ids: tuple[int, ...] | list[int] = (),
    party_divider_role_id: int | None = None,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> ServerConfig:
    """Builds an in-memory `ServerConfig` ORM model with explicit defaults and roles."""
    roles = [
        ServerConfigRole(
            server_id=server_id,
            role_id=role_id,
            role_type=ServerConfigRoleType.ADMIN,
            sort_order=idx,
            created_at=created_at,
        )
        for idx, role_id in enumerate(admin_role_ids)
    ] + [
        ServerConfigRole(
            server_id=server_id,
            role_id=role_id,
            role_type=ServerConfigRoleType.BLOCKED,
            sort_order=len(admin_role_ids) + idx,
            created_at=created_at,
        )
        for idx, role_id in enumerate(blocked_role_ids)
    ]
    return ServerConfig(
        server_id=server_id,
        embed_color=embed_color,
        party_divider_role_id=party_divider_role_id,
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
        roles=roles,
        created_at=created_at,
        updated_at=updated_at,
    )


def make_daily_levelup_config(
    *,
    server_id: int = 111,
    channel_id: int | None = None,
    allowed_role_ids: tuple[int, ...] | list[int] = (),
    message: str | None = None,
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> ServerDailyLevelupConfig:
    """Builds an in-memory `ServerDailyLevelupConfig` ORM model with explicit defaults and roles."""
    roles = [
        ServerDailyLevelupRole(
            server_id=server_id,
            role_id=role_id,
            sort_order=idx,
            created_at=created_at,
        )
        for idx, role_id in enumerate(allowed_role_ids)
    ]
    return ServerDailyLevelupConfig(
        server_id=server_id,
        channel_id=channel_id,
        message=message,
        roles=roles,
        created_at=created_at,
        updated_at=updated_at,
    )


def make_watched_guild(
    *,
    server_id: int = 111,
    guild_name: str = "ChaneI",
    world: str = CLASSICRANK_DEFAULT_WORLD,
    normalized_guild_name: str | None = None,
    sort_order: int = 0,
    baseline_snapshot_id: int = 1,
    created_at: datetime = _DEFAULT_CREATED_AT,
) -> ServerGuildRosterWatchGuild:
    """Builds an in-memory `ServerGuildRosterWatchGuild` ORM model with explicit defaults."""
    resolved_key = (
        normalized_guild_name
        if normalized_guild_name is not None
        else normalize_classicrank_guild_name_key(name=guild_name)
    )
    return ServerGuildRosterWatchGuild(
        server_id=server_id,
        world=world,
        normalized_guild_name=resolved_key,
        guild_name=guild_name,
        sort_order=sort_order,
        baseline_snapshot_id=baseline_snapshot_id,
        created_at=created_at,
    )


def make_guild_roster_watch_config(
    *,
    server_id: int = 111,
    channel_id: int | None = None,
    guilds: tuple[ServerGuildRosterWatchGuild, ...] | list[ServerGuildRosterWatchGuild] = (),
    guild_names: tuple[str, ...] | list[str] = (),
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> ServerGuildRosterWatchConfig:
    """Builds an in-memory `ServerGuildRosterWatchConfig` ORM model with optional watched guilds."""
    resolved_guilds = list(guilds)
    if guild_names:
        resolved_guilds.extend(
            make_watched_guild(
                server_id=server_id,
                guild_name=name,
                sort_order=idx,
                baseline_snapshot_id=idx + 1,
                created_at=created_at,
            )
            for idx, name in enumerate(guild_names, start=len(resolved_guilds))
        )
    return ServerGuildRosterWatchConfig(
        server_id=server_id,
        channel_id=channel_id,
        guilds=resolved_guilds,
        created_at=created_at,
        updated_at=updated_at,
    )


def make_user_timeout(
    *,
    server_id: int = 111,
    user_id: int = 222,
    moderator_id: int = 333,
    created_at: datetime = _DEFAULT_CREATED_AT,
    expires_at: datetime | None = None,
) -> UserTimeout:
    """Builds an in-memory `UserTimeout` ORM model."""
    resolved_expires_at = created_at + timedelta(hours=1) if expires_at is None else expires_at
    return UserTimeout(
        server_id=server_id,
        user_id=user_id,
        moderator_id=moderator_id,
        created_at=created_at,
        expires_at=resolved_expires_at,
    )


def make_timeout(*, expires_at: datetime | None = None) -> UserTimeout:
    """Builds a `UserTimeout` for server 111 / user 222 expiring at `expires_at` (default 2026-12-01 15:30 UTC)."""
    return make_user_timeout(
        server_id=111,
        user_id=222,
        moderator_id=333,
        expires_at=expires_at or datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC),
    )


def make_party_member(
    *,
    party_id: UUID | None = None,
    user_id: int = 222,
    membership_type: PartyMembershipType = PartyMembershipType.PERMANENT,
    bio: str | None = None,
    joined_at: datetime = _DEFAULT_CREATED_AT,
    expires_at: datetime | None = None,
) -> PartyMember:
    """Builds an in-memory `PartyMember` ORM model."""
    resolved_party_id = uuid4() if party_id is None else party_id
    return PartyMember(
        party_id=resolved_party_id,
        user_id=user_id,
        membership_type=membership_type,
        bio=bio,
        joined_at=joined_at,
        expires_at=expires_at,
    )


def make_party(
    *,
    id: UUID | None = None,
    server_id: int = 111,
    name: str = "Test Party",
    alias: str = "tp",
    category: PartyCategory = PartyCategory.TRAINING,
    access: PartyAccess = PartyAccess.PUBLIC,
    party_kind: PartyKind = PartyKind.STANDARD,
    description: str | None = None,
    role_id: int | None = None,
    channel_id: int | None = None,
    created_by: int = 100,
    leader_ids: tuple[int, ...] | list[int] = (),
    members: tuple[PartyMember, ...] | list[PartyMember] = (),
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> Party:
    """Builds an in-memory `Party` ORM model with explicit leaders and members."""
    party_id = uuid4() if id is None else id
    leaders = [
        PartyLeader(
            party_id=party_id,
            user_id=uid,
            promoted_at=created_at,
            sort_order=idx,
        )
        for idx, uid in enumerate(leader_ids)
    ]
    resolved_members = [
        PartyMember(
            party_id=party_id,
            user_id=member.user_id,
            membership_type=member.membership_type,
            bio=member.bio,
            joined_at=member.joined_at,
            expires_at=member.expires_at,
        )
        for member in members
    ]
    return Party(
        id=party_id,
        server_id=server_id,
        name=name,
        alias=alias,
        category=category,
        access=access,
        party_kind=party_kind,
        description=description,
        role_id=role_id,
        channel_id=channel_id,
        created_by=created_by,
        leaders=leaders,
        members=resolved_members,
        created_at=created_at,
        updated_at=updated_at,
    )


def make_rotation_team(
    *,
    id: UUID | None = None,
    rotation_id: UUID | None = None,
    name: str = ROTATION_DEFAULT_TEAM_NAME,
    sort_order: int = 1,
    slots: tuple[RotationSlot, ...] | list[RotationSlot] = (),
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> RotationTeam:
    """Builds an in-memory `RotationTeam` ORM model."""
    resolved_rotation_id = uuid4() if rotation_id is None else rotation_id
    team_id = uuid4() if id is None else id
    return RotationTeam(
        id=team_id,
        rotation_id=resolved_rotation_id,
        name=name,
        sort_order=sort_order,
        slots=list(slots),
        created_at=created_at,
        updated_at=updated_at,
    )


def make_rotation_slot(
    *,
    id: UUID | None = None,
    team_id: UUID | None = None,
    name: str = "Main",
    sort_order: int = 1,
    seeded_user_id: int | None = None,
    seeded_duration_seconds: int | None = None,
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> RotationSlot:
    """Builds an in-memory `RotationSlot` ORM model."""
    resolved_team_id = uuid4() if team_id is None else team_id
    slot_id = uuid4() if id is None else id
    return RotationSlot(
        id=slot_id,
        team_id=resolved_team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=seeded_user_id,
        seeded_duration_seconds=seeded_duration_seconds,
        created_at=created_at,
        updated_at=updated_at,
    )


def make_rotation(
    *,
    id: UUID | None = None,
    server_id: int = 111,
    name: str = "Test Rotation",
    alias: str = "tr",
    access: PartyAccess = PartyAccess.PUBLIC,
    description: str | None = None,
    role_id: int | None = None,
    channel_id: int = 555,
    created_by: int = 100,
    leader_ids: tuple[int, ...] | list[int] = (),
    members: tuple[PartyMember, ...] | list[PartyMember] = (),
    status: RotationStatus = RotationStatus.STOPPED,
    horizon_end_utc: datetime | None = None,
    sticky_message_id: int | None = None,
    started_at: datetime | None = None,
    teams: tuple[RotationTeam, ...] | list[RotationTeam] | None = None,
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> Rotation:
    """Builds an in-memory `Rotation` ORM model paired with its backing `Party` and teams."""
    rotation_id = uuid4() if id is None else id
    party = make_party(
        id=rotation_id,
        server_id=server_id,
        name=name,
        alias=alias,
        category=PartyCategory.TRAINING,
        access=access,
        party_kind=PartyKind.ROTATION,
        description=description,
        role_id=role_id,
        channel_id=channel_id,
        created_by=created_by,
        leader_ids=leader_ids,
        members=members,
        created_at=created_at,
        updated_at=updated_at,
    )
    resolved_teams = (
        [
            make_rotation_team(
                rotation_id=rotation_id,
                name=ROTATION_DEFAULT_TEAM_NAME,
                sort_order=1,
                created_at=created_at,
                updated_at=updated_at,
            )
        ]
        if teams is None
        else list(teams)
    )
    return Rotation(
        id=rotation_id,
        server_id=server_id,
        party_kind=PartyKind.ROTATION,
        status=status,
        horizon_end_utc=horizon_end_utc,
        sticky_message_id=sticky_message_id,
        started_at=started_at,
        party=party,
        teams=resolved_teams,
        created_at=created_at,
        updated_at=updated_at,
    )


def make_mock_guild(*, guild_id: int = 111) -> MagicMock:
    """Returns a `discord.Guild` mock with an `id` and a `me` member."""
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.me = MagicMock(spec=discord.Member)
    guild.me.display_name = "grouchibot"
    return guild


def make_mock_interaction(
    *,
    bot: commands.Bot,
    guild: MagicMock | None = None,
    guild_id: int | None = None,
    user_id: int = 222,
    interaction_type: discord.InteractionType = discord.InteractionType.application_command,
    command: app_commands.Command | None = None,
    response_done: bool = False,
) -> MagicMock:
    """Returns a `discord.Interaction` mock wired with async `response`/`followup` senders."""
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild = guild
    interaction.guild_id = guild_id
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = user_id
    interaction.type = interaction_type
    interaction.command = command
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.send_message = AsyncMock()
    interaction.response.autocomplete = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def make_mock_context(
    *,
    guild: MagicMock | None = None,
    author_id: int | None = 222,
    invoked_with: object = "unknowncmd",
) -> MagicMock:
    """Returns a mention-command `commands.Context` mock with an async `reply`."""
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = guild
    if author_id is None:
        ctx.author = None
    else:
        ctx.author = MagicMock(spec=discord.Member)
        ctx.author.id = author_id
    ctx.channel = MagicMock(id=555)
    ctx.command = None
    ctx.invoked_with = invoked_with
    ctx.reply = AsyncMock()
    return ctx
