"""Shared slash command, autocomplete, and deferred response helpers for rotation handlers."""

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import TypeGuard

import discord
from discord import app_commands
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from data.rotation.types import RotationListEntry
from handlers.common import (
    MAX_AUTOCOMPLETE_CHOICES,
    build_aliased_autocomplete_choices,
    build_autocomplete_choice,
    mark_command_error_outcome,
    run_guild_autocomplete_lookup,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.availability.errors import AvailabilityError
from services.common import get_embed_color
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError
from services.rotation.rotations import (
    MAX_ROTATION_AUTOCOMPLETE_RESULTS,
    load_rotation_autocomplete_candidates,
)
from services.rotation.slots import load_slot_autocomplete_candidates
from services.rotation.teams import load_team_autocomplete_candidates
from services.rotation.types import (
    RotationAutocompleteScope,
    RotationChannelAutocompleteScope,
    RotationRef,
    SlotAutocompleteResult,
    TeamAutocompleteCandidate,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import (
    DeferredNoticeMode,
    delete_deferred_public_placeholder,
    edit_ephemeral_deferred_error,
    edit_original_view,
    ensure_interaction_deferred,
    send_ephemeral_followup_error,
)
from views.availability.formatting import format_availability_error_message
from views.common import sanitize_db_error_message
from views.rotation.formatting.errors import format_rotation_error_message
from views.rotation.formatting.notices import build_rotation_notice_embed

logger = logging.getLogger(__name__)


def is_positive_snowflake(value: object) -> TypeGuard[int]:
    """Returns True when `value` is a positive integer Discord snowflake ID."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def resolve_interaction_channel_id(*, interaction: discord.Interaction) -> int | None:
    """Extracts a positive integer channel ID from `interaction.channel` or `interaction.channel_id`."""
    channel_id = getattr(getattr(interaction, "channel", None), "id", None)
    if is_positive_snowflake(channel_id):
        return channel_id
    raw_channel_id = getattr(interaction, "channel_id", None)
    if is_positive_snowflake(raw_channel_id):
        return raw_channel_id
    return None


def resolve_channel_rotation_ref(*, interaction: discord.Interaction, action: str) -> RotationRef:
    """Builds a channel-bound `RotationRef`, raising `channel_not_bound` if no channel ID is available."""
    channel_id = resolve_interaction_channel_id(interaction=interaction)
    if channel_id is None:
        raise RotationError.channel_not_bound(channel_id=None, action=action)
    return RotationRef.by_channel(channel_id)


def resolve_optional_alias_rotation_ref(
    *,
    interaction: discord.Interaction,
    alias: str | None,
    action: str,
) -> RotationRef:
    """Targets `alias` when supplied, or falls back to the interaction's current channel."""
    if alias is not None:
        return RotationRef.by_alias(alias)
    return resolve_channel_rotation_ref(interaction=interaction, action=action)


async def send_deferred_error(
    *,
    interaction: discord.Interaction,
    message: str,
    is_ephemeral: bool,
) -> None:
    """Routes a deferred error reply to edit the ephemeral placeholder or delete-and-followup publicly."""
    if is_ephemeral:
        await edit_ephemeral_deferred_error(interaction=interaction, message=message)
    else:
        await send_ephemeral_followup_error(interaction=interaction, message=message)


async def send_ephemeral_embed(
    *,
    interaction: discord.Interaction,
    description: str,
    embed_color: int,
) -> None:
    """Sends a non-pinging ephemeral embed via `edit_original_response` if deferred, else `send_message`."""
    embed = build_rotation_notice_embed(description=description, embed_color=embed_color)
    is_done = getattr(interaction.response, "is_done", None)
    if callable(is_done) and is_done() is True:
        await interaction.edit_original_response(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    await interaction.response.send_message(
        embed=embed,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def send_deferred_ephemeral_embed(
    *,
    interaction: discord.Interaction,
    description: str,
    embed_color: int,
    is_ephemeral: bool,
    log: logging.Logger | None = None,
) -> None:
    """Sends a deferred ephemeral embed, cleaning up any public thinking placeholder if a race occurred."""
    embed = build_rotation_notice_embed(description=description, embed_color=embed_color)
    if is_ephemeral:
        # Normal ephemeral defer: edit the private placeholder directly in place.
        await interaction.edit_original_response(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    # Running -> stopped race: delete the public thinking placeholder first, and abort if deletion fails
    # so Discord does not turn the ephemeral followup into a public reply.
    if not await delete_deferred_public_placeholder(interaction=interaction, log=log or logger):
        return

    await interaction.followup.send(
        embed=embed,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def publish_public_rotation_view(
    *,
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
    is_ephemeral: bool,
    ephemeral_confirmation: str,
    allowed_mentions: discord.AllowedMentions | None = None,
    log: logging.Logger | None = None,
) -> None:
    """Posts a rotation `LayoutView` publicly, handling cold-cache ephemeral deferrals cleanly."""
    if not is_ephemeral:
        await edit_original_view(
            interaction=interaction,
            view=view,
            allowed_mentions=allowed_mentions,
        )
        return

    # Cold-cache deferrals start as an ephemeral thinking placeholder; post publicly to the channel
    # so holder mentions and announcements remain visible, then resolve the private placeholder.
    active_log = log or logger
    resolved_mentions = allowed_mentions if allowed_mentions is not None else discord.AllowedMentions.none()
    channel = getattr(interaction, "channel", None)
    send_fn = getattr(channel, "send", None)
    if not callable(send_fn):
        # Fall back to the ephemeral response without pinging when no sendable channel is attached.
        active_log.warning(
            "Interaction channel %s cannot send publicly; falling back to ephemeral rotation response",
            getattr(channel, "id", None),
        )
        await edit_original_view(
            interaction=interaction,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    try:
        await send_fn(view=view, allowed_mentions=resolved_mentions)
    except discord.HTTPException:
        # Fall back to the ephemeral response without pinging if posting to the channel fails.
        active_log.warning(
            "Failed to post public rotation view to channel %s; falling back to ephemeral response",
            getattr(channel, "id", None),
            exc_info=True,
        )
        await edit_original_view(
            interaction=interaction,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    except Exception:
        # Stop the view before propagating unexpected failures so no dangling view task remains.
        view.stop()
        raise

    try:
        await interaction.edit_original_response(
            content=ephemeral_confirmation,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        active_log.debug("Could not update ephemeral placeholder after public rotation post", exc_info=True)


def build_rotation_autocomplete_choices(*, entries: Sequence[RotationListEntry]) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices displaying `alias [🔒] - Name`."""
    return build_aliased_autocomplete_choices(
        entries=entries,
        limit=MAX_ROTATION_AUTOCOMPLETE_RESULTS,
    )


def build_team_autocomplete_choices(
    *,
    entries: Sequence[TeamAutocompleteCandidate],
) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices for teams in the bound channel's rotation."""
    return [
        build_autocomplete_choice(name=entry.name, value=entry.name) for entry in entries[:MAX_AUTOCOMPLETE_CHOICES]
    ]


def build_slot_autocomplete_choices(*, result: SlotAutocompleteResult) -> list[app_commands.Choice[str]]:
    """Builds up to 25 slot autocomplete choices (bare names for 1 team, `[team] slot` + UUID for 2+ teams)."""
    choices: list[app_commands.Choice[str]] = []
    for entry in result.entries[:MAX_AUTOCOMPLETE_CHOICES]:
        if result.is_multi_team:
            # Multi-team rotations encode the immutable slot UUID as value so duplicate or ':' names never collide.
            label = f"[{entry.team_name}] {entry.slot_name}"
            value = str(entry.slot_id)
        else:
            # Single-team rotations pass the clean slot name directly for readable UX.
            label = entry.slot_name
            value = entry.slot_name
        choices.append(build_autocomplete_choice(name=label, value=value))
    return choices


async def _run_channel_autocomplete[T](
    *,
    interaction: discord.Interaction,
    target_label: str,
    loader: Callable[[GuildContext, int], Awaitable[T]],
) -> T | None:
    """Runs a channel-scoped autocomplete lookup inside the 1.25s budget, returning None if invalid or timed out."""
    # Require a positive channel ID before creating any lookup coroutine or hitting the timeout wrapper.
    channel_id = resolve_interaction_channel_id(interaction=interaction)
    if channel_id is None:
        return None

    return await run_guild_autocomplete_lookup(
        interaction=interaction,
        log=logger,
        description=lambda ctx: f"{target_label} (server={ctx.guild_id}, channel={channel_id})",
        loader=lambda ctx: loader(ctx, channel_id),
    )


async def handle_slash_rotation_alias_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
    scope: RotationAutocompleteScope,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 rotation alias autocomplete choices within the 1.25s lookup budget."""
    entries = await run_guild_autocomplete_lookup(
        interaction=interaction,
        log=logger,
        description=lambda ctx: f"rotation autocomplete candidates (scope={scope}, server={ctx.guild_id})",
        loader=lambda ctx: load_rotation_autocomplete_candidates(
            ctx=ctx,
            user=interaction.user,
            scope=scope,
            prefix=current,
        ),
    )
    if entries is None:
        return []
    return build_rotation_autocomplete_choices(entries=entries)


async def handle_slash_rotation_team_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
    scope: RotationChannelAutocompleteScope = "leader_or_admin",
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 team autocomplete choices for the interaction's bound rotation channel."""
    entries = await _run_channel_autocomplete(
        interaction=interaction,
        target_label="rotation team autocomplete candidates",
        loader=lambda ctx, channel_id: load_team_autocomplete_candidates(
            ctx=ctx,
            channel_id=channel_id,
            user=interaction.user,
            scope=scope,
            query=current,
        ),
    )
    if entries is None:
        return []
    return build_team_autocomplete_choices(entries=entries)


async def handle_slash_rotation_slot_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
    scope: RotationChannelAutocompleteScope = "leader_or_admin",
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 slot autocomplete choices for the interaction's bound rotation channel."""
    result = await _run_channel_autocomplete(
        interaction=interaction,
        target_label="rotation slot autocomplete candidates",
        loader=lambda ctx, channel_id: load_slot_autocomplete_candidates(
            ctx=ctx,
            channel_id=channel_id,
            user=interaction.user,
            scope=scope,
            query=current,
        ),
    )
    if result is None:
        return []
    return build_slot_autocomplete_choices(result=result)


async def execute_bound_rotation_command[ResultT](
    *,
    interaction: discord.Interaction,
    action: str,
    command_label: str,
    log: logging.Logger,
    operation: Callable[[GuildContext, RotationRef], Awaitable[ResultT]],
    bot: commands.Bot | None = None,
    default_ephemeral: bool = True,
) -> tuple[GuildContext, ResultT, int, bool] | None:
    """Validates guild scope, preserves or performs deferral, executes a bound-channel operation, and handles errors."""
    # Phase 1: Ensure the command was invoked inside a server and resolve the deferral visibility mode.
    if not await validate_interaction_guild(interaction=interaction):
        return None

    deferred_mode = await ensure_interaction_deferred(interaction=interaction, ephemeral=default_ephemeral)
    # Fall back to default_ephemeral when an externally deferred interaction has no stored mode metadata.
    is_ephemeral = (
        default_ephemeral
        if deferred_mode is DeferredNoticeMode.NONE
        else deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING
    )
    ctx = GuildContext.from_interaction(interaction=interaction, bot=bot)

    # Phase 2: Resolve the channel's bound rotation, run the service call, and load the guild embed color.
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action=action)
        result = await operation(ctx, rotation_ref)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=ADMIN_PERMISSION_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return None
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=format_rotation_error_message(error=err),
            is_ephemeral=is_ephemeral,
        )
        return None
    except AvailabilityError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await send_deferred_error(
            interaction=interaction,
            message=format_availability_error_message(error=err),
            is_ephemeral=is_ephemeral,
        )
        return None
    except Exception as err:
        # Mark database or unexpected errors appropriately and hide internal details from Discord users.
        mark_command_error_outcome(target=interaction, exc=err)
        log.exception("Failed to process %s in server %s", command_label, ctx.guild_id)
        await send_deferred_error(
            interaction=interaction,
            message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            is_ephemeral=is_ephemeral,
        )
        return None

    return ctx, result, embed_color, is_ephemeral


async def execute_ephemeral_rotation_command[ResultT](
    *,
    interaction: discord.Interaction,
    action: str,
    command_label: str,
    log: logging.Logger,
    operation: Callable[[GuildContext, RotationRef], Awaitable[ResultT]],
) -> tuple[GuildContext, ResultT, int] | None:
    """Validates guild scope, defers ephemerally, executes a bound-channel operation, and handles errors."""
    executed = await execute_bound_rotation_command(
        interaction=interaction,
        action=action,
        command_label=command_label,
        log=log,
        operation=operation,
        default_ephemeral=True,
    )
    if executed is None:
        return None
    ctx, result, embed_color, _is_ephemeral = executed
    return ctx, result, embed_color
