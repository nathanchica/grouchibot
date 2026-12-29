"""Slash command handlers for rotation v2 roster membership and leader management."""

import logging

import discord
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from data.rotation_v2.protocols import RotationChannelCacheProtocol, RotationUnitOfWorkFactory
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.rotation_v2.common import RotationRef
from services.rotation_v2.leaders import demote_leaders, promote_leaders
from services.rotation_v2.members import (
    add_members,
    join_rotation,
    leave_rotation,
    remove_member,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.rotation_v2.common import (
    build_interaction_membership_snapshot,
    build_server_membership_snapshot,
)
from views.rotation_v2.formatting.notices import (
    format_rotation_joined_message,
    format_rotation_leaders_demoted_message,
    format_rotation_leaders_promoted_message,
    format_rotation_left_message,
    format_rotation_member_removed_message,
    format_rotation_members_added_message,
)
from views.rotation_v2.modals import AddRotationMembersModal

from .common import (
    execute_ephemeral_rotation_command,
    format_handled_rotation_error,
    resolve_channel_cache,
    resolve_interaction_channel_id,
    resolve_runtime_and_dispatcher,
    send_ephemeral_embed,
)
from .roles import (
    assign_rotation_role_for_users,
    make_on_members_added_role_sync,
    unassign_rotation_role_for_users,
)
from .runtime import RotationV2Runtime
from .validation import (
    validate_rotation_bound_channel_precheck,
    validate_rotation_member_target,
)

logger = logging.getLogger(__name__)


async def _promote_member(
    *,
    guild_id: int,
    actor,
    rotation_ref: RotationRef,
    user: discord.Member,
    uow_factory: RotationUnitOfWorkFactory | None,
):
    target_id = validate_rotation_member_target(target=user, guild_id=guild_id, action="promote")
    return await promote_leaders(
        server_id=guild_id,
        actor=actor,
        rotation=rotation_ref,
        user_ids=(target_id,),
        uow_factory=uow_factory,
    )


async def _add_single_member(
    *,
    guild: discord.Guild | None,
    guild_id: int,
    actor,
    rotation_ref: RotationRef,
    user: discord.Member,
    dispatcher,
    uow_factory: RotationUnitOfWorkFactory | None,
):
    target_id = validate_rotation_member_target(target=user, guild_id=guild_id, action="member_add")
    return await add_members(
        server_id=guild_id,
        actor=actor,
        rotation=rotation_ref,
        user_ids=(target_id,),
        membership=build_server_membership_snapshot(
            guild=guild,
            server_id=guild_id,
            extra_members=(user,),
        ),
        dispatcher=dispatcher,
        uow_factory=uow_factory,
    )


async def handle_slash_rotation_join(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Joins the bound channel's rotation roster after checking eligibility."""
    del bot
    _resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="join",
        command_label="/rotation join",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: join_rotation(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            membership=build_interaction_membership_snapshot(
                guild=interaction.guild,
                server_id=guild_id,
                user=interaction.user,
            ),
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    members_by_id = {interaction.user.id: interaction.user} if isinstance(interaction.user, discord.Member) else None
    role_warnings = await assign_rotation_role_for_users(
        guild=interaction.guild,
        role_id=result.rotation.role_id,
        alias=result.rotation.alias,
        user_ids=(result.user_id,),
        members_by_id=members_by_id,
    )
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_joined_message(result=result, role_warnings=role_warnings),
        embed_color=embed_color,
    )


async def handle_slash_rotation_leave(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Removes the caller from the bound channel's rotation roster and cleans up shifts."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="leave",
        command_label="/rotation leave",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: leave_rotation(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            membership=build_interaction_membership_snapshot(
                guild=interaction.guild,
                server_id=guild_id,
                user=interaction.user,
            ),
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    members_by_id = {interaction.user.id: interaction.user} if isinstance(interaction.user, discord.Member) else None
    role_warnings = await unassign_rotation_role_for_users(
        guild=interaction.guild,
        role_id=result.rotation.role_id,
        alias=result.rotation.alias,
        user_ids=(result.removed_user_id,),
        members_by_id=members_by_id,
    )
    if resolved_runtime is not None:
        await resolved_runtime.delivery.handle_member_removed_cleanup(result=result)
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_left_message(result=result, role_warnings=role_warnings),
        embed_color=embed_color,
    )


async def handle_slash_rotation_promote(
    *,
    interaction: discord.Interaction,
    user: discord.Member,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Promotes a guild member to rotation leader in the bound channel (Leader/Admin only)."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="promote",
        command_label="/rotation promote",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: _promote_member(
            guild_id=guild_id,
            actor=actor,
            rotation_ref=rotation_ref,
            user=user,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_leaders_promoted_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_demote(
    *,
    interaction: discord.Interaction,
    user: discord.User,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Removes rotation leader status from a user in the bound channel (Leader/Admin only)."""
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="demote",
        command_label="/rotation demote",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: demote_leaders(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            user_ids=(user.id,),
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_leaders_demoted_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_member_add(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    user: discord.Member | None = None,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Opens `AddRotationMembersModal` when `user` is omitted, or immediately adds `user` ephemerally."""
    del bot
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    _resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)

    # Step 1: When no user is supplied, run a zero-DB cache check and open the multi-user modal.
    if user is None:
        channel_id = resolve_interaction_channel_id(interaction=interaction)
        try:
            binding = validate_rotation_bound_channel_precheck(
                guild_id=guild.id,
                channel_id=channel_id,
                action="member_add",
                channel_cache=resolve_channel_cache(channel_cache=channel_cache, runtime=_resolved_runtime),
            )
        except Exception as err:
            handled = format_handled_rotation_error(error=err)
            if handled is not None:
                set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
                await send_ephemeral_notice(interaction=interaction, message=handled)
                return
            mark_command_error_outcome(target=interaction, exc=err)
            logger.exception("Failed precheck for /rotation member add in server %s", guild.id)
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return

        if binding is not None:
            rotation_ref = RotationRef.by_id(binding.rotation_id)
            rotation_alias = binding.alias
        else:
            assert channel_id is not None
            rotation_ref = RotationRef.by_channel(channel_id)
            rotation_alias = None

        modal = AddRotationMembersModal(
            rotation=rotation_ref,
            rotation_alias=rotation_alias,
            author_id=interaction.user.id,
            on_members_added_role_sync=make_on_members_added_role_sync(),
            response_mode="ephemeral_notice",
            dispatcher=dispatcher,
        )
        await interaction.response.send_modal(modal)
        return

    # Step 2: Inline single-member add defers ephemerally and runs immediately.
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="member_add",
        command_label="/rotation member add",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: _add_single_member(
            guild=interaction.guild,
            guild_id=guild_id,
            actor=actor,
            rotation_ref=rotation_ref,
            user=user,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    role_warnings = (
        await assign_rotation_role_for_users(
            guild=interaction.guild,
            role_id=result.rotation.role_id,
            alias=result.rotation.alias,
            user_ids=result.added_user_ids,
            members_by_id={user.id: user},
        )
        if result.added_user_ids
        else ()
    )
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_members_added_message(result=result, role_warnings=role_warnings),
        embed_color=embed_color,
    )


async def handle_slash_rotation_member_remove(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    user: discord.User,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Removes a member (or departed user) from the bound channel's rotation roster (Leader/Admin only)."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="member_remove",
        command_label="/rotation member remove",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: remove_member(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            user_id=user.id,
            membership=build_server_membership_snapshot(
                guild=interaction.guild,
                server_id=guild_id,
            ),
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    role_warnings = (
        await unassign_rotation_role_for_users(
            guild=interaction.guild,
            role_id=result.rotation.role_id,
            alias=result.rotation.alias,
            user_ids=(result.removed_user_id,),
        )
        if result.removed_from_roster
        else ()
    )
    if resolved_runtime is not None:
        await resolved_runtime.delivery.handle_member_removed_cleanup(result=result)
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_member_removed_message(result=result, role_warnings=role_warnings),
        embed_color=embed_color,
    )
