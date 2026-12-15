import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Final

import discord
from discord import app_commands

from data.metrics.constants import MetricOutcome
from data.party.constants import PartyAccess
from data.rotation.types import RotationListEntry
from handlers.common import (
    mark_command_error_outcome,
    run_autocomplete_lookup,
    set_command_metric_outcome,
    validate_interaction_guild,
)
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
    RotationRef,
    SlotAutocompleteResult,
    TeamAutocompleteCandidate,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import (
    edit_ephemeral_deferred_error,
    ensure_interaction_deferred,
    send_ephemeral_followup_error,
)
from views.common import sanitize_db_error_message
from views.rotation.formatting.errors import format_rotation_error_message
from views.rotation.formatting.notices import build_rotation_notice_embed

logger = logging.getLogger(__name__)

MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH: Final[int] = 100
MAX_AUTOCOMPLETE_CHOICES: Final[int] = 25


def resolve_interaction_channel_id(*, interaction: discord.Interaction) -> int | None:
    """Extracts a positive integer channel ID from `interaction.channel` or `interaction.channel_id`."""
    channel_id = getattr(getattr(interaction, "channel", None), "id", None)
    if isinstance(channel_id, int) and not isinstance(channel_id, bool) and channel_id > 0:
        return channel_id
    raw_channel_id = getattr(interaction, "channel_id", None)
    if isinstance(raw_channel_id, int) and not isinstance(raw_channel_id, bool) and raw_channel_id > 0:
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


def _truncate_autocomplete_label(*, label: str) -> str:
    """Caps an autocomplete choice label at Discord's 100-character limit with an ellipsis."""
    if len(label) <= MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH:
        return label
    return f"{label[: MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH - 1]}…"


def build_rotation_autocomplete_choices(*, entries: Sequence[RotationListEntry]) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices displaying `alias [🔒] - Name`."""
    choices: list[app_commands.Choice[str]] = []
    for entry in entries[:MAX_ROTATION_AUTOCOMPLETE_RESULTS]:
        lock = " 🔒" if entry.access == PartyAccess.PRIVATE else ""
        label = _truncate_autocomplete_label(label=f"{entry.alias}{lock} - {entry.name}")
        choices.append(app_commands.Choice(name=label, value=entry.alias))
    return choices


def build_team_autocomplete_choices(
    *,
    entries: Sequence[TeamAutocompleteCandidate],
) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices for teams in the bound channel's rotation."""
    return [
        app_commands.Choice(
            name=_truncate_autocomplete_label(label=entry.name),
            value=entry.name,
        )
        for entry in entries[:MAX_AUTOCOMPLETE_CHOICES]
    ]


def build_slot_autocomplete_choices(*, result: SlotAutocompleteResult) -> list[app_commands.Choice[str]]:
    """Builds up to 25 slot autocomplete choices (bare names for 1 team, `[team] slot` + UUID for 2+ teams)."""
    choices: list[app_commands.Choice[str]] = []
    for entry in result.entries[:MAX_AUTOCOMPLETE_CHOICES]:
        if result.is_multi_team:
            # Multi-team rotations encode the immutable slot UUID as value so duplicate or ':' names never collide.
            label = _truncate_autocomplete_label(label=f"[{entry.team_name}] {entry.slot_name}")
            value = str(entry.slot_id)
        else:
            # Single-team rotations pass the clean slot name directly for readable UX.
            label = _truncate_autocomplete_label(label=entry.slot_name)
            value = entry.slot_name
        choices.append(app_commands.Choice(name=label, value=value))
    return choices


async def _run_channel_autocomplete[T](
    *,
    interaction: discord.Interaction,
    target_label: str,
    loader: Callable[[GuildContext, int], Awaitable[T]],
) -> T | None:
    """Runs a channel-scoped autocomplete lookup inside the 1.25s budget, returning None if invalid or timed out."""
    # Step 1: Require a guild context and channel ID before scheduling any cache/DB lookup.
    try:
        ctx = GuildContext.from_interaction(interaction=interaction)
    except ValueError:
        return None

    channel_id = resolve_interaction_channel_id(interaction=interaction)
    if channel_id is None:
        return None

    # Step 2: Execute the lookup under the shared 1.25s autocomplete timeout guard.
    return await run_autocomplete_lookup(
        interaction=interaction,
        lookup=loader(ctx, channel_id),
        log=logger,
        description=f"{target_label} (server={ctx.guild_id}, channel={channel_id})",
    )


async def handle_slash_rotation_alias_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
    scope: RotationAutocompleteScope,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 rotation alias autocomplete choices within the 1.25s lookup budget."""
    try:
        ctx = GuildContext.from_interaction(interaction=interaction)
    except ValueError:
        return []

    entries = await run_autocomplete_lookup(
        interaction=interaction,
        lookup=load_rotation_autocomplete_candidates(
            ctx=ctx,
            user=interaction.user,
            scope=scope,
            prefix=current,
        ),
        log=logger,
        description=f"rotation autocomplete candidates (scope={scope}, server={ctx.guild_id})",
    )
    if entries is None:
        return []
    return build_rotation_autocomplete_choices(entries=entries)


async def handle_slash_rotation_team_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 team autocomplete choices for the interaction's bound rotation channel."""
    entries = await _run_channel_autocomplete(
        interaction=interaction,
        target_label="rotation team autocomplete candidates",
        loader=lambda ctx, channel_id: load_team_autocomplete_candidates(
            ctx=ctx,
            channel_id=channel_id,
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
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 slot autocomplete choices for the interaction's bound rotation channel."""
    result = await _run_channel_autocomplete(
        interaction=interaction,
        target_label="rotation slot autocomplete candidates",
        loader=lambda ctx, channel_id: load_slot_autocomplete_candidates(
            ctx=ctx,
            channel_id=channel_id,
            query=current,
        ),
    )
    if result is None:
        return []
    return build_slot_autocomplete_choices(result=result)


async def execute_ephemeral_rotation_command[ResultT](
    *,
    interaction: discord.Interaction,
    action: str,
    command_label: str,
    log: logging.Logger,
    operation: Callable[[GuildContext, RotationRef], Awaitable[ResultT]],
) -> tuple[GuildContext, ResultT, int] | None:
    """Validates guild scope, defers ephemerally, executes a bound-channel operation, and handles errors."""
    # Phase 1: Verify the interaction came from a server and defer ephemerally before touching DB state.
    if not await validate_interaction_guild(interaction=interaction):
        return None

    ctx = GuildContext.from_interaction(interaction=interaction)
    await ensure_interaction_deferred(interaction=interaction, ephemeral=True)

    # Phase 2: Resolve the channel's bound rotation, run the service call, and load the guild embed color.
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action=action)
        result = await operation(ctx, rotation_ref)
        embed_color = await get_embed_color(guild_id=ctx.guild_id)
    except AdminPermissionError:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
        return None
    except RotationError as err:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=format_rotation_error_message(error=err),
        )
        return None
    except Exception as err:
        # Mark database or unexpected errors appropriately and hide internal details from Discord users.
        mark_command_error_outcome(target=interaction, exc=err)
        log.exception("Failed to process %s in server %s", command_label, ctx.guild_id)
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
        )
        return None

    return ctx, result, embed_color
