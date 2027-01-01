"""Validation, locking, and cache write-through handlers for server-level config mutations."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.config import get_guild_applications_config_cache
from data.guild_applications.config_mutations.common import (
    STATEFUL_GUILD_CHANNEL_SLOTS,
    require_immutable_channel_transition,
)
from data.guild_applications.errors import (
    GuildApplicationChannelConflictError,
    GuildApplicationWaitlistRoleConflictError,
)
from data.guild_applications.models import ServerApplicationConfig, ServerApplicationGuild
from data.guild_applications.mutation_validators import UpdateServerApplicationConfigInput
from utils.types import UNSET, UnsetType


def _require_no_server_channel_collisions(
    *,
    target_slot: str,
    channel_id: int,
    guilds: Sequence[ServerApplicationGuild],
) -> None:
    for guild in guilds:
        for slot in STATEFUL_GUILD_CHANNEL_SLOTS:
            existing_id: int | None = getattr(guild, slot)
            if existing_id == channel_id:
                raise GuildApplicationChannelConflictError(
                    channel_id=channel_id,
                    target_slot=target_slot,
                    conflicting_slot=slot,
                    conflicting_guild_config_id=guild.id,
                )


def _require_no_waitlist_role_conflicts(
    *,
    waitlist_role_id: int,
    guilds: Sequence[ServerApplicationGuild],
) -> None:
    for guild in guilds:
        for role in guild.roles:
            if role.role_id == waitlist_role_id:
                raise GuildApplicationWaitlistRoleConflictError(
                    role_id=waitlist_role_id,
                    conflicting_guild_config_id=guild.id,
                    conflicting_action_kind=role.action_kind,
                )


async def handle_update_server_application_config(
    *,
    server_id: int,
    curr_time: datetime,
    landing_channel_id: int | UnsetType | None = UNSET,
    waitlist_status_channel_id: int | UnsetType | None = UNSET,
    waitlist_status_message_id: int | UnsetType | None = UNSET,
    waitlist_role_id: int | UnsetType | None = UNSET,
) -> ServerApplicationConfig:
    """Validates and updates server-level guild applications settings, writing through the config cache."""
    params = UpdateServerApplicationConfigInput.model_validate(
        {
            "server_id": server_id,
            "curr_time": curr_time,
            "landing_channel_id": landing_channel_id,
            "waitlist_status_channel_id": waitlist_status_channel_id,
            "waitlist_status_message_id": waitlist_status_message_id,
            "waitlist_role_id": waitlist_role_id,
        }
    )

    async def _write(session: AsyncSession) -> ServerApplicationConfig:
        # Lock order: server config advisory lock -> parent row FOR UPDATE.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        existing_guilds = existing.guilds if existing is not None else []
        existing_landing = existing.landing_channel_id if existing is not None else None
        existing_waitlist_status = existing.waitlist_status_channel_id if existing is not None else None
        existing_waitlist_msg = existing.waitlist_status_message_id if existing is not None else None

        # Enforce immutability on both server-wide stateful channel bindings.
        if not isinstance(params.landing_channel_id, UnsetType) and existing is not None:
            require_immutable_channel_transition(
                slot="landing_channel_id",
                current_channel_id=existing_landing,
                requested_channel_id=params.landing_channel_id,
            )
        if not isinstance(params.waitlist_status_channel_id, UnsetType) and existing is not None:
            require_immutable_channel_transition(
                slot="waitlist_status_channel_id",
                current_channel_id=existing_waitlist_status,
                requested_channel_id=params.waitlist_status_channel_id,
            )

        effective_landing = (
            existing_landing if isinstance(params.landing_channel_id, UnsetType) else params.landing_channel_id
        )
        effective_waitlist_status = (
            existing_waitlist_status
            if isinstance(params.waitlist_status_channel_id, UnsetType)
            else params.waitlist_status_channel_id
        )
        effective_waitlist_msg = (
            existing_waitlist_msg
            if isinstance(params.waitlist_status_message_id, UnsetType)
            else params.waitlist_status_message_id
        )

        # Reject overlap between Landing and Waitlist Status channels and require a channel for the status message.
        if (
            effective_landing is not None
            and effective_waitlist_status is not None
            and effective_landing == effective_waitlist_status
        ):
            target_slot = (
                "waitlist_status_channel_id"
                if existing_waitlist_status is None and not isinstance(params.waitlist_status_channel_id, UnsetType)
                else "landing_channel_id"
            )
            conflicting_slot = (
                "landing_channel_id" if target_slot == "waitlist_status_channel_id" else "waitlist_status_channel_id"
            )
            raise GuildApplicationChannelConflictError(
                channel_id=effective_landing,
                target_slot=target_slot,
                conflicting_slot=conflicting_slot,
                conflicting_guild_config_id=None,
            )
        if effective_waitlist_msg is not None and effective_waitlist_status is None:
            raise ValueError("waitlist_status_message_id requires waitlist_status_channel_id to be set")

        # Check newly assigned server channels against every registered guild's stateful channels.
        if not isinstance(params.landing_channel_id, UnsetType) and params.landing_channel_id is not None:
            _require_no_server_channel_collisions(
                target_slot="landing_channel_id",
                channel_id=params.landing_channel_id,
                guilds=existing_guilds,
            )
        if (
            not isinstance(params.waitlist_status_channel_id, UnsetType)
            and params.waitlist_status_channel_id is not None
        ):
            _require_no_server_channel_collisions(
                target_slot="waitlist_status_channel_id",
                channel_id=params.waitlist_status_channel_id,
                guilds=existing_guilds,
            )

        # Reject Waitlist Role overlap with any guild's configured Accept/Reject role lists.
        if not isinstance(params.waitlist_role_id, UnsetType) and params.waitlist_role_id is not None:
            _require_no_waitlist_role_conflicts(
                waitlist_role_id=params.waitlist_role_id,
                guilds=existing_guilds,
            )

        return await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            landing_channel_id=params.landing_channel_id,
            waitlist_status_channel_id=params.waitlist_status_channel_id,
            waitlist_status_message_id=params.waitlist_status_message_id,
            waitlist_role_id=params.waitlist_role_id,
        )

    return await get_guild_applications_config_cache().save_through_cache(
        server_id=params.server_id,
        operation=_write,
        idempotent=True,
        operation_name="guild_applications.update_server_config",
    )
