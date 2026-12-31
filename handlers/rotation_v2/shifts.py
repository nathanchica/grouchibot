"""Slash command handlers for rotation v2 cover requests and visual schedule views."""

import logging
from typing import assert_never

import discord
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from data.rotation_v2.protocols import RotationUnitOfWorkFactory
from data.user_settings.queries import get_user_settings
from handlers.common import (
    mark_command_error_outcome,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.rotation_v2.cover import CoverRequestMode, request_cover
from services.rotation_v2.queries import get_rotation_schedule
from utils.constants import GENERIC_ERROR
from utils.interactions import ensure_interaction_deferred, send_deferred_error
from views.context import ViewContext
from views.rotation_v2.common import (
    build_interaction_membership_snapshot,
    resolve_rotation_embed_color,
)
from views.rotation_v2.formatting.shifts import (
    format_cover_future_released_notice,
    format_cover_request_ephemeral_notice,
)
from views.rotation_v2.schedule_image import (
    build_rotation_schedule_payload,
    resolve_schedule_player_labels,
)
from views.rotation_v2.schedule_view import RotationScheduleView
from views.rotation_v2.shift_views import StaticShiftCardView

from .common import (
    execute_ephemeral_rotation_command,
    format_handled_rotation_error,
    post_public_rotation_view,
    resolve_channel_rotation_ref,
    resolve_runtime_and_dispatcher,
    send_ephemeral_embed,
)
from .delivery_helpers import resolve_has_multiple_teams
from .runtime import RotationV2Runtime

logger = logging.getLogger(__name__)


async def handle_slash_rotation_cover(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    when: str | None = None,
    duration: str | None = None,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Requests immediate, pre-start imminent, or future cover for a caller's shift."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="cover",
        command_label="/rotation cover",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: request_cover(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            raw_when=when,
            raw_duration=duration,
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
    has_multiple_teams = await resolve_has_multiple_teams(
        rotation_id=result.rotation.id,
        uow_factory=uow_factory,
        log=logger,
    )
    vacate = result.vacate_result
    cancelled_message_ids = (
        *result.cancelled_checkin_message_ids,
        *result.cancelled_fill_message_ids,
        *(vacate.cancelled_checkin_message_ids if vacate is not None else ()),
        *(vacate.cancelled_fill_message_ids if vacate is not None else ()),
    )
    if resolved_runtime is not None and cancelled_message_ids:
        await resolved_runtime.delivery.delete_channel_messages(
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            message_ids=cancelled_message_ids,
        )

    match result.mode:
        case CoverRequestMode.ACTIVE_NEEDS_COVER:
            if resolved_runtime is not None and result.opened_fill is not None:
                await resolved_runtime.delivery.deliver_opened_fills(
                    rotation=result.rotation,
                    opened_fills=(result.opened_fill,),
                    has_multiple_teams=has_multiple_teams,
                )
        case CoverRequestMode.IMMINENT_OPEN:
            if resolved_runtime is not None and vacate is not None and vacate.opened_fills:
                await resolved_runtime.delivery.deliver_opened_fills(
                    rotation=result.rotation,
                    opened_fills=vacate.opened_fills,
                    has_multiple_teams=has_multiple_teams,
                )
        case CoverRequestMode.FUTURE_RELEASE:
            notice_text = format_cover_future_released_notice(
                result=result,
                requester_user_id=interaction.user.id,
                has_multiple_teams=has_multiple_teams,
            )
            view = StaticShiftCardView(card_text=notice_text, embed_color=embed_color)
            await post_public_rotation_view(
                runtime=resolved_runtime,
                interaction=interaction,
                server_id=result.rotation.server_id,
                channel_id=result.rotation.channel_id,
                rotation_id=result.rotation.id,
                view=view,
                log=logger,
                failure_label="future cover notice",
            )
        case _ as unreachable:
            assert_never(unreachable)

    await send_ephemeral_embed(
        interaction=interaction,
        description=format_cover_request_ephemeral_notice(
            result=result,
            has_multiple_teams=has_multiple_teams,
        ),
        embed_color=embed_color,
    )


async def handle_slash_rotation_schedule(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    team: str | None = None,
    public: bool = False,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Renders the 12-hour visual team schedule timeline privately in caller TZ or publicly in UTC."""
    if not await validate_interaction_guild(interaction=interaction):
        return
    guild = interaction.guild
    assert guild is not None
    is_ephemeral = not public
    await ensure_interaction_deferred(interaction=interaction, ephemeral=is_ephemeral)
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action="schedule")
        timezone: str | None = None
        if not public:
            settings = await get_user_settings(user_id=interaction.user.id, use_cache=True)
            timezone = settings.timezone
        schedule = await get_rotation_schedule(
            server_id=guild.id,
            rotation=rotation_ref,
            team=team,
            uow_factory=uow_factory,
        )
        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
        player_labels = await resolve_schedule_player_labels(
            result=schedule,
            guild=guild,
            bot=bot,
        )
        payload = await build_rotation_schedule_payload(
            result=schedule,
            player_labels=player_labels,
            timezone=timezone,
            embed_color=embed_color,
        )
    except Exception as err:
        handled = format_handled_rotation_error(error=err)
        if handled is not None:
            set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
            await send_deferred_error(interaction=interaction, message=handled, is_ephemeral=is_ephemeral)
            return
        mark_command_error_outcome(target=interaction, exc=err)
        logger.exception("Failed to load /rotation schedule in server %s", guild.id)
        await send_deferred_error(interaction=interaction, message=GENERIC_ERROR, is_ephemeral=is_ephemeral)
        return

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color, bot=bot)
    view = RotationScheduleView(
        view_ctx=view_ctx,
        schedule=schedule,
        player_labels=player_labels,
        timezone=timezone,
        is_public=public,
        is_ephemeral=is_ephemeral,
        interaction=interaction if is_ephemeral else None,
    )
    try:
        if is_ephemeral:
            view.message = await interaction.edit_original_response(
                content=None,
                embeds=[payload.embed] if payload.embed is not None else [],
                attachments=[payload.file] if payload.file is not None else [],
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if payload.embed is not None and payload.file is not None:
            view.message = await interaction.followup.send(
                embed=payload.embed,
                file=payload.file,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
        elif payload.embed is not None:
            view.message = await interaction.followup.send(
                embed=payload.embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
        elif payload.file is not None:
            view.message = await interaction.followup.send(
                file=payload.file,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
        else:
            view.message = await interaction.followup.send(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
    except BaseException:
        view.stop()
        raise
