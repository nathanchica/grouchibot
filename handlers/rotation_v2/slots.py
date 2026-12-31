"""Slash command handlers for rotation v2 slot management and leader overrides."""

import logging
from uuid import UUID

import discord
from discord.ext import commands

from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.grid import floor_30m
from data.rotation_v2.protocols import RotationChannelCacheProtocol, RotationUnitOfWorkFactory
from services.rotation_v2.common import RotationActor, RotationRef, SlotRef
from services.rotation_v2.constants import DEFAULT_SEED_BLOCK_COUNT
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.overrides.assign import AssignSlotResult, assign_slot
from services.rotation_v2.overrides.seeds import (
    ClearSlotSeedResult,
    SetSlotSeedResult,
    clear_slot_seed,
    set_slot_seed,
)
from services.rotation_v2.overrides.swap import swap_slots
from services.rotation_v2.overrides.unassign import (
    SlotUnassignContext,
    UnassignSlotResult,
    prepare_slot_unassign,
)
from services.rotation_v2.shift_helpers import parse_shift_duration_blocks
from services.rotation_v2.slots import (
    DeleteSlotResult,
    add_slot,
    prepare_slot_delete,
    prepare_slot_priority_editor,
    rename_slot,
)
from utils.interactions import edit_original_view
from utils.user import resolve_display_names
from views.context import ViewContext
from views.rotation_v2.common import build_server_membership_snapshot
from views.rotation_v2.delete_view import SlotDeleteConfirmView
from views.rotation_v2.formatting.notices import (
    format_rotation_slot_added_message,
    format_rotation_slot_renamed_message,
)
from views.rotation_v2.formatting.overrides import (
    format_rotation_slot_seed_cleared_message,
    format_rotation_slot_seeded_message,
)
from views.rotation_v2.override_views import (
    RotationSlotUnassignConfirmView,
    build_rotation_slot_assigned_view,
    build_rotation_slot_unassigned_view,
    build_rotation_slots_swapped_view,
)
from views.rotation_v2.priority_view import SlotPriorityEditorView

from .common import (
    execute_bound_rotation_command,
    execute_ephemeral_rotation_command,
    load_server_channel_bindings,
    post_public_rotation_view,
    publish_public_rotation_view,
    resolve_channel_cache,
    resolve_runtime_and_dispatcher,
    send_deferred_ephemeral_embed,
    send_ephemeral_embed,
)
from .delivery_helpers import resolve_has_multiple_teams
from .runtime import RotationV2Runtime
from .validation import RotationDiscordValidationError, validate_rotation_member_target

logger = logging.getLogger(__name__)


def _parse_slot_ref(*, slot: str) -> SlotRef | str:
    """Converts UUID strings emitted by multi-team autocomplete into `SlotRef.by_id`."""
    cleaned = slot.strip()
    try:
        return SlotRef.by_id(UUID(cleaned))
    except ValueError:
        return slot


def _is_non_now_token(raw: str | None) -> bool:
    if raw is None:
        return False
    cleaned = " ".join(raw.strip().split()).lower()
    return bool(cleaned and cleaned != "now")


def _is_until_duration(raw: str | None) -> bool:
    if raw is None:
        return False
    cleaned = " ".join(raw.strip().split()).lower()
    return cleaned == "until" or cleaned.startswith("until ")


def _parse_seed_block_count(*, duration: str | None, when: str | None) -> int:
    """Validates and parses stopped-rotation seed inputs into a positive block count."""
    if _is_non_now_token(when):
        raise RotationDiscordValidationError(
            "Start time (`when`) only applies while the rotation is running. Pre-start assignments begin when "
            "`/rotation start` runs."
        )
    if _is_until_duration(duration):
        raise RotationDiscordValidationError(
            "Pre-start seed durations cannot use `until`. Use a relative duration like `30m`, `1h`, or `2h`."
        )
    return parse_shift_duration_blocks(
        raw_duration=duration,
        start_block_utc=floor_30m(ts=resolve_utc_now()),
        default_blocks=DEFAULT_SEED_BLOCK_COUNT,
    )


async def _load_channel_status(
    *,
    server_id: int,
    rotation_ref: RotationRef,
    channel_cache: RotationChannelCacheProtocol | None,
    runtime: RotationV2Runtime | None,
    uow_factory: RotationUnitOfWorkFactory | None,
) -> RotationStatus | None:
    if rotation_ref.channel_id is None:
        return None
    cache = resolve_channel_cache(channel_cache=channel_cache, runtime=runtime)
    server_bindings = await load_server_channel_bindings(
        cache=cache,
        server_id=server_id,
        uow_factory=uow_factory,
        operation_name="rotation_v2.slots.load_channel_bindings",
    )
    binding = server_bindings.get(rotation_ref.channel_id)
    return binding.status if binding is not None else None


async def handle_slash_rotation_slot_add(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    name: str,
    team: str | None = None,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Adds a named map slot to a team in the bound channel's rotation (Leader/Admin only)."""
    del bot
    _resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_add",
        command_label="/rotation slot add",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: add_slot(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            name=name,
            team=team,
            membership=build_server_membership_snapshot(guild=interaction.guild, server_id=guild_id),
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_slot_added_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_slot_rename(
    *,
    interaction: discord.Interaction,
    slot: str,
    name: str,
    team: str | None = None,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Renames an existing map slot in the bound channel's rotation (Leader/Admin only)."""
    _resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    slot_ref = _parse_slot_ref(slot=slot)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_rename",
        command_label="/rotation slot rename",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: rename_slot(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            slot=slot_ref,
            new_name=name,
            team=team,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color = executed
    await send_ephemeral_embed(
        interaction=interaction,
        description=format_rotation_slot_renamed_message(result=result),
        embed_color=embed_color,
    )


async def handle_slash_rotation_slot_remove(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    slot: str,
    team: str | None = None,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Validates slot removal guards and shows an ephemeral delete confirmation card (Leader/Admin only)."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    slot_ref = _parse_slot_ref(slot=slot)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_delete",
        command_label="/rotation slot remove",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: prepare_slot_delete(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            slot=slot_ref,
            team=team,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, delete_ctx, embed_color = executed

    async def _on_deleted(confirm_interaction: discord.Interaction, result: DeleteSlotResult) -> None:
        del confirm_interaction
        if resolved_runtime is not None:
            await resolved_runtime.delivery.delete_channel_messages(
                server_id=result.rotation.server_id,
                channel_id=result.rotation.channel_id,
                message_ids=(*result.deleted_fill_message_ids, *result.deleted_checkin_message_ids),
            )

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = SlotDeleteConfirmView(
        view_ctx=view_ctx,
        context=delete_ctx,
        is_ephemeral=True,
        interaction=interaction,
        on_confirmed=_on_deleted,
        dispatcher=dispatcher,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_rotation_slot_priority(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    slot: str,
    team: str | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Loads a slot's priority pool and opens the interactive ephemeral `SlotPriorityEditorView`."""
    slot_ref = _parse_slot_ref(slot=slot)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_priority",
        command_label="/rotation slot priority",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: prepare_slot_priority_editor(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            slot=slot_ref,
            team=team,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    guild_id, _actor, editor_ctx, embed_color = executed
    del guild_id
    display_names = await resolve_display_names(
        guild=interaction.guild,
        user_ids=editor_ctx.priority_user_ids,
        bot=bot,
    )
    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color, bot=bot)
    view = SlotPriorityEditorView(
        view_ctx=view_ctx,
        rotation=editor_ctx.rotation,
        team=editor_ctx.team,
        slot=editor_ctx.slot,
        priority_user_ids=editor_ctx.priority_user_ids,
        display_names=display_names,
        is_ephemeral=True,
        interaction=interaction,
    )
    await edit_original_view(interaction=interaction, view=view)


async def _execute_slot_assign(
    *,
    guild: discord.Guild | None,
    guild_id: int,
    actor: RotationActor,
    rotation_ref: RotationRef,
    slot: str,
    user: discord.Member,
    duration: str | None,
    when: str | None,
    team: str | None,
    dispatcher,
    runtime: RotationV2Runtime | None,
    channel_cache: RotationChannelCacheProtocol | None,
    uow_factory: RotationUnitOfWorkFactory | None,
) -> SetSlotSeedResult | AssignSlotResult:
    slot_ref = _parse_slot_ref(slot=slot)
    target_id = validate_rotation_member_target(target=user, guild_id=guild_id, action="slot_assign")
    membership = build_server_membership_snapshot(guild=guild, server_id=guild_id, extra_members=(user,))
    status = await _load_channel_status(
        server_id=guild_id,
        rotation_ref=rotation_ref,
        channel_cache=channel_cache,
        runtime=runtime,
        uow_factory=uow_factory,
    )

    # Only take the stopped fast path when the inputs are valid seed inputs; running-only options
    # (`when` / `until`) go through `assign_slot` first so auth and live status are checked
    # authoritatively before rejecting them.
    has_running_only_option = _is_non_now_token(when) or _is_until_duration(duration)
    if status is RotationStatus.STOPPED and not has_running_only_option:
        block_count = _parse_seed_block_count(duration=duration, when=when)
        try:
            return await set_slot_seed(
                server_id=guild_id,
                actor=actor,
                rotation=rotation_ref,
                slot=slot_ref,
                user_id=target_id,
                block_count=block_count,
                team=team,
                membership=membership,
                uow_factory=uow_factory,
            )
        except RotationV2ServiceError as err:
            # Handle race where /rotation start completed between cache read and DB lock.
            if err.code is not RotationV2ErrorCode.SEED_REQUIRES_STOPPED:
                raise

    try:
        return await assign_slot(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            slot=slot_ref,
            user_id=target_id,
            raw_duration=duration,
            raw_when=when,
            team=team,
            membership=membership,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        )
    except RotationV2ServiceError as err:
        # Handle race where /rotation stop completed between cache read and DB lock.
        if err.code is not RotationV2ErrorCode.ROTATION_NOT_RUNNING:
            raise
        block_count = _parse_seed_block_count(duration=duration, when=when)
        return await set_slot_seed(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            slot=slot_ref,
            user_id=target_id,
            block_count=block_count,
            team=team,
            membership=membership,
            uow_factory=uow_factory,
        )


async def handle_slash_rotation_slot_assign(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    slot: str,
    user: discord.Member,
    duration: str | None = None,
    when: str | None = None,
    team: str | None = None,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Pre-seeds a stopped slot ephemerally or assigns a running slot publicly (Leader/Admin only)."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_bound_rotation_command(
        interaction=interaction,
        action="slot_assign",
        command_label="/rotation slot assign",
        log=logger,
        default_ephemeral=True,
        operation=lambda guild_id, actor, rotation_ref: _execute_slot_assign(
            guild=interaction.guild,
            guild_id=guild_id,
            actor=actor,
            rotation_ref=rotation_ref,
            slot=slot,
            user=user,
            duration=duration,
            when=when,
            team=team,
            dispatcher=dispatcher,
            runtime=resolved_runtime,
            channel_cache=channel_cache,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color, is_ephemeral = executed
    has_multiple_teams = await resolve_has_multiple_teams(
        rotation_id=result.rotation.id,
        uow_factory=uow_factory,
        log=logger,
    )
    if isinstance(result, SetSlotSeedResult):
        await send_deferred_ephemeral_embed(
            interaction=interaction,
            description=format_rotation_slot_seeded_message(result=result, has_multiple_teams=has_multiple_teams),
            embed_color=embed_color,
            is_ephemeral=is_ephemeral,
            log=logger,
        )
        return

    if resolved_runtime is not None:
        await resolved_runtime.delivery.delete_channel_messages(
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            message_ids=(*result.closed_fill_message_ids, *result.cancelled_checkin_message_ids),
        )
    view, allowed_mentions = build_rotation_slot_assigned_view(
        result=result,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation="Slot assigned.",
        allowed_mentions=allowed_mentions,
        log=logger,
    )
    if resolved_runtime is not None and result.opened_fills:
        await resolved_runtime.delivery.deliver_opened_fills(
            rotation=result.rotation,
            opened_fills=result.opened_fills,
            has_multiple_teams=has_multiple_teams,
        )


async def _execute_slot_unassign_prepare(
    *,
    guild_id: int,
    actor: RotationActor,
    rotation_ref: RotationRef,
    slot: str,
    when: str | None,
    duration: str | None,
    team: str | None,
    runtime: RotationV2Runtime | None,
    channel_cache: RotationChannelCacheProtocol | None,
    uow_factory: RotationUnitOfWorkFactory | None,
) -> ClearSlotSeedResult | SlotUnassignContext:
    slot_ref = _parse_slot_ref(slot=slot)
    status = await _load_channel_status(
        server_id=guild_id,
        rotation_ref=rotation_ref,
        channel_cache=channel_cache,
        runtime=runtime,
        uow_factory=uow_factory,
    )
    has_running_only_option = _is_non_now_token(when) or (duration is not None and bool(duration.strip()))
    # Only take the stopped fast path when no running-only options are present so auth and
    # live status are checked authoritatively first on stale caches.
    if status is RotationStatus.STOPPED and not has_running_only_option:
        try:
            return await clear_slot_seed(
                server_id=guild_id,
                actor=actor,
                rotation=rotation_ref,
                slot=slot_ref,
                team=team,
                uow_factory=uow_factory,
            )
        except RotationV2ServiceError as err:
            if err.code is not RotationV2ErrorCode.SEED_REQUIRES_STOPPED:
                raise

    try:
        return await prepare_slot_unassign(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            slot=slot_ref,
            raw_when=when,
            raw_duration=duration,
            team=team,
            uow_factory=uow_factory,
        )
    except RotationV2ServiceError as err:
        if err.code is not RotationV2ErrorCode.ROTATION_NOT_RUNNING:
            raise
        if has_running_only_option:
            raise RotationDiscordValidationError(
                "`when` and `duration` only apply while the rotation is running."
            ) from err
        return await clear_slot_seed(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            slot=slot_ref,
            team=team,
            uow_factory=uow_factory,
        )


async def handle_slash_rotation_slot_unassign(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    slot: str,
    when: str | None = None,
    duration: str | None = None,
    team: str | None = None,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Clears a stopped seed ephemerally or prompts confirmation before unassigning a running slot."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_ephemeral_rotation_command(
        interaction=interaction,
        action="slot_unassign",
        command_label="/rotation slot unassign",
        log=logger,
        operation=lambda guild_id, actor, rotation_ref: _execute_slot_unassign_prepare(
            guild_id=guild_id,
            actor=actor,
            rotation_ref=rotation_ref,
            slot=slot,
            when=when,
            duration=duration,
            team=team,
            runtime=resolved_runtime,
            channel_cache=channel_cache,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, outcome, embed_color = executed
    has_multiple_teams = await resolve_has_multiple_teams(
        rotation_id=outcome.rotation.id,
        uow_factory=uow_factory,
        log=logger,
    )
    if isinstance(outcome, ClearSlotSeedResult):
        await send_ephemeral_embed(
            interaction=interaction,
            description=format_rotation_slot_seed_cleared_message(
                result=outcome,
                has_multiple_teams=has_multiple_teams,
            ),
            embed_color=embed_color,
        )
        return

    async def _on_unassigned(confirm_interaction: discord.Interaction, result: UnassignSlotResult) -> None:
        del confirm_interaction
        vacate = result.vacate_result
        if resolved_runtime is not None:
            await resolved_runtime.delivery.delete_channel_messages(
                server_id=result.rotation.server_id,
                channel_id=result.rotation.channel_id,
                message_ids=(*vacate.cancelled_checkin_message_ids, *vacate.cancelled_fill_message_ids),
            )
        public_view = build_rotation_slot_unassigned_view(
            result=result,
            has_multiple_teams=has_multiple_teams,
            embed_color=embed_color,
        )
        await post_public_rotation_view(
            runtime=resolved_runtime,
            interaction=interaction,
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            rotation_id=result.rotation.id,
            view=public_view,
            log=logger,
            failure_label="public unassign card",
        )
        if resolved_runtime is not None and vacate.opened_fills:
            await resolved_runtime.delivery.deliver_opened_fills(
                rotation=result.rotation,
                opened_fills=vacate.opened_fills,
                has_multiple_teams=has_multiple_teams,
            )

    view_ctx = ViewContext.from_interaction(interaction=interaction, embed_color=embed_color)
    view = RotationSlotUnassignConfirmView(
        view_ctx=view_ctx,
        context=outcome,
        has_multiple_teams=has_multiple_teams,
        is_ephemeral=True,
        interaction=interaction,
        on_confirmed=_on_unassigned,
        dispatcher=dispatcher,
    )
    await edit_original_view(interaction=interaction, view=view)


async def handle_slash_rotation_slot_swap(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    slot_a: str,
    slot_b: str,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Immediately swaps active holders between two slots in a running rotation (Leader/Admin only)."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    slot_a_ref = _parse_slot_ref(slot=slot_a)
    slot_b_ref = _parse_slot_ref(slot=slot_b)
    executed = await execute_bound_rotation_command(
        interaction=interaction,
        action="slot_swap",
        command_label="/rotation slot swap",
        log=logger,
        default_ephemeral=False,
        operation=lambda guild_id, actor, rotation_ref: swap_slots(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            slot_a=slot_a_ref,
            slot_b=slot_b_ref,
            membership=build_server_membership_snapshot(guild=interaction.guild, server_id=guild_id),
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color, is_ephemeral = executed
    has_multiple_teams = await resolve_has_multiple_teams(
        rotation_id=result.rotation.id,
        uow_factory=uow_factory,
        log=logger,
    )
    if resolved_runtime is not None:
        await resolved_runtime.delivery.delete_channel_messages(
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            message_ids=(*result.closed_fill_message_ids, *result.cancelled_checkin_message_ids),
        )
    view, allowed_mentions = build_rotation_slots_swapped_view(
        result=result,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )
    confirmation = (
        "Slots swapped."
        if result.moved_from_a_user_id is not None and result.moved_from_b_user_id is not None
        else "Slot moved."
    )
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation=confirmation,
        allowed_mentions=allowed_mentions,
        log=logger,
    )
    fills_to_deliver = (*result.migrated_fills, *result.opened_fills)
    if resolved_runtime is not None and fills_to_deliver:
        await resolved_runtime.delivery.deliver_opened_fills(
            rotation=result.rotation,
            opened_fills=fills_to_deliver,
            has_multiple_teams=has_multiple_teams,
        )
