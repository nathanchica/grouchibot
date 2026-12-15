from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
from discord.ext import commands

from data.party.constants import PartyAccess, PartyMembershipType
from data.rotation.models import Rotation
from data.rotation.types import RotationSummary, RotationTeamSummary
from tests.factories import make_party_member, make_rotation


def make_bot() -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.get_user = MagicMock(return_value=None)
    bot.get_guild = MagicMock(return_value=None)
    return bot


def make_member(user_id: int = 222, *, display_name: str = "Alice", bot: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = False
    member.display_name = display_name
    member.display_avatar = MagicMock(url=f"https://cdn.example/{user_id}.png")
    member.mention = f"<@{user_id}>"
    return member


def make_interaction(
    *,
    guild_id: int | None = 111,
    raw_guild_id: int | None = None,
    channel_id: int | None = 555,
    raw_channel_id: int | None = None,
    actor_id: int = 222,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id is None:
        interaction.guild = None
        interaction.guild_id = raw_guild_id
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        guild.get_member = MagicMock(return_value=None)
        guild.get_role = MagicMock(return_value=None)
        interaction.guild = guild
        interaction.guild_id = guild_id

    if channel_id is None:
        interaction.channel = None
        interaction.channel_id = raw_channel_id
    else:
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = channel_id
        channel.type = discord.ChannelType.text
        channel.guild = interaction.guild
        interaction.channel = channel
        interaction.channel_id = channel_id

    interaction.user = make_member(actor_id)
    interaction.client = make_bot()
    interaction.message = None
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()

    async def _mark_done(*args, **kwargs):
        interaction.response.is_done.return_value = True

    interaction.response.defer = AsyncMock(side_effect=_mark_done)
    interaction.original_response = AsyncMock(return_value=MagicMock(spec=discord.Message))
    interaction.edit_original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return interaction


def make_test_rotation(*, alias: str = "hene", channel_id: int = 555) -> Rotation:
    curr_time = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    member = make_party_member(
        user_id=222,
        membership_type=PartyMembershipType.PERMANENT,
        joined_at=curr_time,
        expires_at=None,
    )
    return make_rotation(
        id=uuid4(),
        server_id=111,
        name="Henesys Map Hold",
        alias=alias,
        access=PartyAccess.PUBLIC,
        description="24/7 rotation",
        role_id=999,
        channel_id=channel_id,
        created_by=222,
        leader_ids=[222],
        members=[member],
        created_at=curr_time,
        updated_at=curr_time,
    )


def make_summary(*, rotation: Rotation | None = None) -> RotationSummary:
    rot = rotation or make_test_rotation()
    return RotationSummary(
        rotation_id=rot.id,
        server_id=rot.server_id,
        name=rot.party.name,
        alias=rot.party.alias,
        access=rot.party.access,
        description=rot.party.description,
        role_id=rot.party.role_id,
        channel_id=rot.party.channel_id,
        status=rot.status,
        horizon_end_utc=rot.horizon_end_utc,
        sticky_message_id=rot.sticky_message_id,
        started_at=rot.started_at,
        leader_ids=tuple(rot.party.leader_ids),
        member_count=1,
        teams=tuple(
            RotationTeamSummary(team_id=t.id, name=t.name, sort_order=t.sort_order, slot_count=len(t.slots))
            for t in rot.teams
        ),
        is_member=True,
    )


def assert_allowed_mentions_none(mock_call: AsyncMock) -> dict[str, object]:
    kwargs = mock_call.await_args.kwargs
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    return kwargs
