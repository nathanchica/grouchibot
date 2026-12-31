"""Slash command handlers for rotation v2 CRUD, view, list, and availability commands."""

import logging
from collections.abc import Sequence

import discord
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from data.rotation_v2.protocols import RotationChannelCacheProtocol, RotationUnitOfWorkFactory
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.common import RotationRef, ensure_server_admin
from services.rotation_v2.members import RemoveMemberResult
from services.rotation_v2.queries import (
    get_rotation_availability,
    get_rotation_view,
    list_rotations,
)
from services.rotation_v2.rotations import (
    CreateRotationResult,
    DeleteRotationResult,
    move_rotation_channel,
    prepare_rotation_delete,
    prepare_rotation_edit,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    edit_original_view,
    ensure_interaction_deferred,
    send_deferred_error,
    send_ephemeral_notice,
    send_followup_view,
)
from utils.user import resolve_display_names
from views.context import ViewContext
from views.rotation_v2.availability_view import RotationAvailabilityView
from views.rotation_v2.common import (
    collect_summary_display_user_ids,
    resolve_rotation_actor,
    resolve_rotation_embed_color,
)
from views.rotation_v2.delete_view import RotationDeleteConfirmView
from views.rotation_v2.formatting.common import ROTATION_PAGE_SIZE
from views.rotation_v2.formatting.errors import format_rotation_role_warnings
from views.rotation_v2.formatting.notices import format_rotation_channel_updated_message
from views.rotation_v2.info_view import RotationInfoView
from views.rotation_v2.launcher_view import RotationEditLauncherView
from views.rotation_v2.list_view import RotationListView
from views.rotation_v2.modals import CreateRotationModal

from .common import (
    format_handled_rotation_error,
    resolve_channel_cache,
    resolve_channel_rotation_ref,
    resolve_optional_alias_rotation_ref,
    resolve_runtime_and_dispatcher,
    send_ephemeral_embed,
)
from .roles import (
    make_on_created_role_setup,
    make_on_deleted_role_cleanup,
    make_on_edited_role_sync,
    make_on_member_joined_role_sync,
    unassign_rotation_role_for_users,
)
from .runtime import RotationV2Runtime
from .validation import (
    validate_or_resolve_rotation_channel,
    validate_rotation_create_precheck,
)

logger = logging.getLogger(__name__)


def _make_on_member_left_callback(*, runtime: RotationV2Runtime | None):
    """Builds an info-view callback that removes the rotation role and cleans up prompts."""

    async def _on_member_left(
        interaction: discord.Interaction,
        result: RemoveMemberResult,
    ) -> Sequence[PartyRoleWarningCode]:
        members_by_id = (
            {interaction.user.id: interaction.user} if isinstance(interaction.user, discord.Member) else None
        )
        warnings = await unassign_rotation_role_for_users(
            guild=interaction.guild,
            role_id=result.rotation.role_id,
            alias=result.rotation.alias,
            user_ids=(result.removed_user_id,),
            members_by_id=members_by_id,
        )
        if runtime is not None:
            await runtime.delivery.handle_member_removed_cleanup(result=result)
        return warnings

    return _on_member_left


async def _handle_view_error(
    *,
    interaction: discord.Interaction,
    error: Exception,
    is_ephemeral: bool,
    log_message: str,
    server_id: int,
) -> None:
    handled = format_handled_rotation_error(error=error)
    if handled is not None:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(interaction=interaction, message=handled, is_ephemeral=is_ephemeral)
        return
    mark_command_error_outcome(target=interaction, exc=error)
    logger.exception(log_message, server_id)
    await send_deferred_error(interaction=interaction, message=GENERIC_ERROR, is_ephemeral=is_ephemeral)


async def handle_slash_rotation_create(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Runs zero-DB pre-modal checks, opens `CreateRotationModal`, and posts `RotationInfoView`."""
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    guild_id = guild.id
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)

    # Step 1: Validate admin access, channel type/permissions, and cached binding before opening the modal.
    try:
        channel_id = validate_rotation_create_precheck(
            guild_id=guild_id,
            actor=interaction.user,
            channel=interaction.channel,
            guild=guild,
            channel_cache=resolve_channel_cache(channel_cache=channel_cache, runtime=resolved_runtime),
        )
    except Exception as err:
        handled = format_handled_rotation_error(error=err)
        if handled is not None:
            set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
            await send_ephemeral_notice(interaction=interaction, message=handled)
            return
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed precheck for /rotation create in server %s", guild_id)
        await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
        return

    modal_holder: list[CreateRotationModal] = []

    # Step 2: Publish the live overview card once the modal creates the rotation.
    async def _on_created(submit_interaction: discord.Interaction, result: CreateRotationResult) -> None:
        submit_guild = submit_interaction.guild
        assert submit_guild is not None
        summary = await get_rotation_view(
            server_id=submit_guild.id,
            rotation=RotationRef.by_id(result.rotation.id),
            viewer_user_id=submit_interaction.user.id,
            uow_factory=uow_factory,
        )
        display_ids = collect_summary_display_user_ids(summary=summary)
        display_names = await resolve_display_names(
            guild=submit_guild,
            user_ids=display_ids,
            bot=bot,
        )
        embed_color = await resolve_rotation_embed_color(server_id=submit_guild.id)
        view_ctx = ViewContext.from_interaction(
            interaction=submit_interaction,
            embed_color=embed_color,
            bot=bot,
        )
        info_view = RotationInfoView(
            view_ctx=view_ctx,
            summary=summary,
            display_names=display_names,
            is_ephemeral=False,
            known_role_id=summary.rotation.role_id,
            on_member_joined=make_on_member_joined_role_sync(),
            on_member_left=_make_on_member_left_callback(runtime=resolved_runtime),
            dispatcher=dispatcher,
        )
        is_done = getattr(submit_interaction.response, "is_done", None)
        if callable(is_done) and is_done() is True:
            info_view.message = await send_followup_view(
                interaction=submit_interaction,
                view=info_view,
            )
        else:
            try:
                await submit_interaction.response.send_message(
                    view=info_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                info_view.stop()
                raise
            try:
                info_view.message = await submit_interaction.original_response()
            except discord.HTTPException:
                logger.debug("Could not capture original response for created rotation %s", result.rotation.alias)

        role_warnings = modal_holder[0].last_role_warnings if modal_holder else ()
        warning_text = format_rotation_role_warnings(warnings=role_warnings)
        if warning_text is not None:
            await send_ephemeral_notice(interaction=submit_interaction, message=warning_text)

    # Step 3: Open the modal immediately without deferring.
    modal = CreateRotationModal(
        channel_id=channel_id,
        author_id=interaction.user.id,
        on_created_role_setup=make_on_created_role_setup(uow_factory=uow_factory),
        on_success=_on_created,
        response_mode="public_message",
        dispatcher=dispatcher,
    )
    modal_holder.append(modal)
    await interaction.response.send_modal(modal)


async def handle_slash_rotation_list(
    *,
    interaction: discord.Interaction,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Displays an ephemeral paginated list of all rotations in the server sorted by alias."""
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        list_page = await list_rotations(
            server_id=guild.id,
            page=0,
            page_size=ROTATION_PAGE_SIZE,
            uow_factory=uow_factory,
        )
        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
    except Exception as err:
        await _handle_view_error(
            interaction=interaction,
            error=err,
            is_ephemeral=True,
            log_message="Failed to load /rotation list in server %s",
            server_id=guild.id,
        )
        return

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = RotationListView(
        view_ctx=view_ctx,
        list_page=list_page,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_rotation_view(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    alias: str | None = None,
    public: bool = False,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Displays `RotationInfoView` ephemerally by default or publicly when `public=True`."""
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    is_ephemeral = not public
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=is_ephemeral)
    try:
        rotation_ref = resolve_optional_alias_rotation_ref(
            interaction=interaction,
            alias=alias,
            action="view",
        )
        summary = await get_rotation_view(
            server_id=guild.id,
            rotation=rotation_ref,
            viewer_user_id=interaction.user.id,
            uow_factory=uow_factory,
        )
        display_ids = collect_summary_display_user_ids(summary=summary)
        display_names = await resolve_display_names(
            guild=guild,
            user_ids=display_ids,
            bot=bot,
        )
        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
    except Exception as err:
        await _handle_view_error(
            interaction=interaction,
            error=err,
            is_ephemeral=is_ephemeral,
            log_message="Failed to load /rotation view in server %s",
            server_id=guild.id,
        )
        return

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color, bot=bot)
    view = RotationInfoView(
        view_ctx=view_ctx,
        summary=summary,
        display_names=display_names,
        is_ephemeral=is_ephemeral,
        interaction=interaction if is_ephemeral else None,
        on_member_joined=make_on_member_joined_role_sync(),
        on_member_left=_make_on_member_left_callback(runtime=resolved_runtime),
        dispatcher=dispatcher,
    )
    if is_ephemeral:
        await edit_original_view(interaction=interaction, view=view)
        return
    view.message = await send_followup_view(
        interaction=interaction,
        view=view,
    )


async def handle_slash_rotation_availability(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    when: str | None = None,
    public: bool = False,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Lists roster members of the bound channel's rotation available at `when` (default now)."""
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    is_ephemeral = not public
    await ensure_interaction_deferred(interaction=interaction, ephemeral=is_ephemeral)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="availability")
        result = await get_rotation_availability(
            server_id=guild.id,
            rotation=rotation_ref,
            requester_user_id=interaction.user.id,
            raw_when=when,
            uow_factory=uow_factory,
        )
        user_ids = tuple(entry.user_id for entry in result.entries)
        display_names = await resolve_display_names(
            guild=guild,
            user_ids=user_ids,
            bot=bot,
        )
        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
    except Exception as err:
        await _handle_view_error(
            interaction=interaction,
            error=err,
            is_ephemeral=is_ephemeral,
            log_message="Failed to load /rotation availability in server %s",
            server_id=guild.id,
        )
        return

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color, bot=bot)
    view = RotationAvailabilityView(
        view_ctx=view_ctx,
        result=result,
        display_names=display_names,
        is_ephemeral=is_ephemeral,
        interaction=interaction if is_ephemeral else None,
    )
    if is_ephemeral:
        await edit_original_view(interaction=interaction, view=view)
        return
    view.message = await send_followup_view(
        interaction=interaction,
        view=view,
    )


async def handle_slash_rotation_edit(
    *,
    interaction: discord.Interaction,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Sends an ephemeral launcher card opening the pre-populated `EditRotationModal`."""
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    _resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="edit")
        actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
        edit_ctx = await prepare_rotation_edit(
            server_id=guild.id,
            actor=actor,
            rotation=rotation_ref,
            uow_factory=uow_factory,
        )
        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
    except Exception as err:
        await _handle_view_error(
            interaction=interaction,
            error=err,
            is_ephemeral=True,
            log_message="Failed to prepare /rotation edit in server %s",
            server_id=guild.id,
        )
        return

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = RotationEditLauncherView(
        view_ctx=view_ctx,
        rotation=edit_ctx.rotation,
        is_ephemeral=True,
        interaction=interaction,
        on_edited_role_sync=make_on_edited_role_sync(uow_factory=uow_factory),
        dispatcher=dispatcher,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_rotation_channel(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    channel: object,
    alias: str | None = None,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Moves a rotation's bound Discord channel or thread (Server Admin only)."""
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_optional_alias_rotation_ref(
            interaction=interaction,
            alias=alias,
            action="channel",
        )
        actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
        # Authorize server admin before resolving the target channel so non-admins cannot probe REST endpoints.
        ensure_server_admin(actor=actor, action="channel")
        new_channel_id = await validate_or_resolve_rotation_channel(
            bot=bot,
            guild=guild,
            guild_id=guild.id,
            channel=channel,
        )
        result = await move_rotation_channel(
            server_id=guild.id,
            actor=actor,
            rotation=rotation_ref,
            new_channel_id=new_channel_id,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        )
        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
    except Exception as err:
        await _handle_view_error(
            interaction=interaction,
            error=err,
            is_ephemeral=True,
            log_message="Failed to move /rotation channel in server %s",
            server_id=guild.id,
        )
        return

    if result.changed and resolved_runtime is not None:
        await resolved_runtime.delivery.handle_channel_moved(result=result)

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_channel_updated_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_delete(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    alias: str | None = None,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Prompts ephemerally to confirm deleting a rotation (Server Admin only)."""
    del bot
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)
    try:
        rotation_ref = resolve_optional_alias_rotation_ref(
            interaction=interaction,
            alias=alias,
            action="delete",
        )
        actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
        delete_ctx = await prepare_rotation_delete(
            server_id=guild.id,
            actor=actor,
            rotation=rotation_ref,
            uow_factory=uow_factory,
        )
        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
    except Exception as err:
        await _handle_view_error(
            interaction=interaction,
            error=err,
            is_ephemeral=True,
            log_message="Failed to prepare /rotation delete in server %s",
            server_id=guild.id,
        )
        return

    async def _on_deleted(confirm_interaction: discord.Interaction, result: DeleteRotationResult) -> None:
        del confirm_interaction
        if resolved_runtime is not None:
            await resolved_runtime.delivery.delete_channel_messages(
                server_id=result.rotation.server_id,
                channel_id=result.rotation.channel_id,
                message_ids=(*result.deleted_fill_message_ids, *result.deleted_checkin_message_ids),
            )

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = RotationDeleteConfirmView(
        view_ctx=view_ctx,
        context=delete_ctx,
        is_ephemeral=True,
        interaction=interaction,
        on_deleted_role_cleanup=make_on_deleted_role_cleanup(),
        on_confirmed=_on_deleted,
        dispatcher=dispatcher,
    )
    await edit_original_view(interaction=interaction, view=view)
