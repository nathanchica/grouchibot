"""Shared test builders for `tests/handlers/rotation_v2`."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import discord

from data.rotation_v2.constants import (
    RotationAccess,
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationStatus,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    RotationCheckinRecord,
    RotationFillRequestRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamRecord,
    RotationTeamSummary,
)
from services.rotation_v2.fills import OpenedFillRequest
from services.rotation_v2.sticky import ClaimableGapDescriptor

NOW = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)


def make_rotation(
    *,
    rotation_id: UUID | None = None,
    server_id: int = 100,
    channel_id: int = 200,
    alias: str = "main",
    name: str = "Main Rotation",
    status: RotationStatus = RotationStatus.RUNNING,
    role_id: int | None = 300,
    sticky_message_id: int | None = None,
) -> RotationRecord:
    return RotationRecord(
        id=rotation_id or uuid4(),
        server_id=server_id,
        channel_id=channel_id,
        name=name,
        alias=alias,
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=role_id,
        status=status,
        horizon_end_utc=NOW + timedelta(hours=24) if status is RotationStatus.RUNNING else None,
        sticky_message_id=sticky_message_id,
        started_at=NOW if status is RotationStatus.RUNNING else None,
        created_by=1,
        created_at=NOW,
        updated_at=NOW,
    )


def make_binding(
    *,
    rotation: RotationRecord | None = None,
    status: RotationStatus | None = None,
) -> CachedRotationChannelBinding:
    rot = rotation or make_rotation()
    return CachedRotationChannelBinding(
        server_id=rot.server_id,
        channel_id=rot.channel_id,
        rotation_id=rot.id,
        alias=rot.alias,
        status=status if status is not None else rot.status,
    )


def make_team(
    *,
    rotation_id: UUID,
    team_id: UUID | None = None,
    name: str = "Team 1",
    sort_order: int = 1,
) -> RotationTeamRecord:
    return RotationTeamRecord(
        id=team_id or uuid4(),
        rotation_id=rotation_id,
        name=name,
        sort_order=sort_order,
        created_at=NOW,
        updated_at=NOW,
    )


def make_slot(
    *,
    rotation_id: UUID,
    team_id: UUID,
    slot_id: UUID | None = None,
    name: str = "Top",
    sort_order: int = 1,
    priority_user_ids: tuple[int, ...] = (),
) -> RotationSlotRecord:
    return RotationSlotRecord(
        id=slot_id or uuid4(),
        rotation_id=rotation_id,
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_user_ids=priority_user_ids,
        created_at=NOW,
        updated_at=NOW,
    )


def make_summary(
    *,
    rotation: RotationRecord | None = None,
    leader_ids: tuple[int, ...] = (1,),
) -> RotationSummary:
    rot = rotation or make_rotation()
    team_id = uuid4()
    slot = RotationSlotSummary(
        slot_id=uuid4(),
        team_id=team_id,
        name="Top",
        sort_order=1,
        seeded_user_id=None,
        seeded_block_count=None,
        priority_count=0,
        active_user_id=None,
        active_state=None,
    )
    team = RotationTeamSummary(
        team_id=team_id,
        name="Team 1",
        sort_order=1,
        slot_count=1,
        slots=(slot,),
        seeded_slot_count=0,
        active_slot_count=0,
    )
    return RotationSummary(
        rotation=rot,
        leader_ids=leader_ids,
        member_count=1,
        teams=(team,),
        is_member=False,
    )


def make_checkin(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int = 10,
    message_id: int | None = 500,
    status: RotationCheckinStatus = RotationCheckinStatus.PINGED,
) -> RotationCheckinRecord:
    return RotationCheckinRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        user_id=user_id,
        shift_start_utc=NOW + timedelta(minutes=30),
        shift_end_utc=NOW + timedelta(minutes=90),
        pinged_at=NOW,
        deadline_at=NOW + timedelta(minutes=25),
        status=status,
        message_id=message_id,
        resolved_at=None if status is RotationCheckinStatus.PINGED else NOW,
        created_at=NOW,
        updated_at=NOW,
    )


def make_fill(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    holder_user_id: int | None = None,
    prompt_message_id: int | None = 600,
    status: RotationFillStatus = RotationFillStatus.ACTIVE,
) -> RotationFillRequestRecord:
    return RotationFillRequestRecord(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        holder_user_id=holder_user_id,
        gap_start_utc=NOW,
        gap_end_utc=NOW + timedelta(minutes=60),
        current_target_block_utc=NOW,
        reason=RotationFillReason.COVER_REQUESTED
        if holder_user_id is not None
        else RotationFillReason.ROTATION_STARTED,
        status=status,
        pinged_user_ids=(),
        next_ping_at=NOW + timedelta(minutes=5),
        prompt_message_id=prompt_message_id,
        requested_by_user_id=holder_user_id,
        created_at=NOW,
        updated_at=NOW,
    )


def make_opened_fill(
    *,
    rotation: RotationRecord,
    slot: RotationSlotRecord | None = None,
    team_name: str = "Team 1",
    holder_user_id: int | None = None,
    ping_user_ids: tuple[int, ...] = (20, 21),
    prompt_message_id: int | None = None,
) -> OpenedFillRequest:
    resolved_slot = slot or make_slot(rotation_id=rotation.id, team_id=uuid4())
    fill = make_fill(
        rotation_id=rotation.id,
        slot_id=resolved_slot.id,
        holder_user_id=holder_user_id,
        prompt_message_id=prompt_message_id,
    )
    return OpenedFillRequest(
        fill_request=fill,
        slot=resolved_slot,
        team_name=team_name,
        initial_ping_user_ids=ping_user_ids,
        remaining_candidate_count=0,
        has_more_candidates=False,
    )


def make_gap(
    *,
    slot_id: UUID | None = None,
    team_name: str = "Team 1",
    slot_name: str = "Top",
    is_needs_cover: bool = False,
) -> ClaimableGapDescriptor:
    return ClaimableGapDescriptor(
        slot_id=slot_id or uuid4(),
        team_name=team_name,
        slot_name=slot_name,
        gap_start_utc=NOW,
        gap_end_utc=NOW + timedelta(minutes=60),
        is_needs_cover=is_needs_cover,
    )


def make_http_exception(
    *, code: int, status: int = 403, cls: type[discord.HTTPException] = discord.HTTPException
) -> discord.HTTPException:
    resp: Any = SimpleNamespace(status=status, reason="error")
    err = cls(resp, {"code": code, "message": "err"})
    err.code = code
    return err


def make_channel(*, channel_id: int = 200, guild_id: int = 100) -> MagicMock:
    partial_msgs: dict[int, MagicMock] = {}

    def _get_partial(message_id: int) -> MagicMock:
        msg = partial_msgs.get(message_id)
        if msg is None:
            msg = MagicMock(id=message_id, edit=AsyncMock(), delete=AsyncMock())
            partial_msgs[message_id] = msg
        return msg

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.guild = SimpleNamespace(id=guild_id)
    channel.type = discord.ChannelType.text
    channel.send = AsyncMock(side_effect=lambda **_kw: MagicMock(id=900))
    channel.get_partial_message = MagicMock(side_effect=_get_partial)
    channel.partial_msgs = partial_msgs
    return channel


def make_interaction(
    *,
    guild_id: int | None = 100,
    channel_id: int = 200,
    user_id: int = 10,
    channel: object | None = None,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    guild = MagicMock(spec=discord.Guild) if guild_id is not None else None
    if guild is not None:
        guild.id = guild_id
        guild.members = []
        guild.chunked = True
        guild.get_member = MagicMock(return_value=None)
    interaction.guild = guild
    interaction.guild_id = guild_id
    interaction.channel_id = channel_id
    interaction.channel = (
        channel if channel is not None else make_channel(channel_id=channel_id, guild_id=guild_id or 100)
    )
    user = MagicMock(spec=discord.Member)
    user.id = user_id
    user.bot = False
    user.system = False
    user.roles = []
    user.guild = guild
    user.guild_permissions = discord.Permissions(administrator=False)
    interaction.user = user
    interaction.response = MagicMock(
        is_done=MagicMock(return_value=False),
        defer=AsyncMock(),
        send_message=AsyncMock(),
        send_modal=AsyncMock(),
        edit_message=AsyncMock(),
    )
    interaction.followup = MagicMock(send=AsyncMock(return_value=MagicMock(id=777)))
    interaction.edit_original_response = AsyncMock(return_value=MagicMock(id=777))
    interaction.delete_original_response = AsyncMock()
    interaction.original_response = AsyncMock(return_value=MagicMock(id=777))
    interaction.extras = {}
    return interaction
