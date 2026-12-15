import logging
from collections.abc import Sequence
from typing import Final

import discord
from discord import app_commands

from data.party.constants import PartyAccess
from data.rotation.types import RotationListEntry
from handlers.common import run_autocomplete_lookup
from services.context import GuildContext
from services.rotation.errors import RotationError
from services.rotation.rotations import (
    MAX_ROTATION_AUTOCOMPLETE_RESULTS,
    load_rotation_autocomplete_candidates,
)
from services.rotation.types import RotationAutocompleteScope, RotationRef
from utils.interactions import edit_ephemeral_deferred_error, send_ephemeral_followup_error
from views.rotation.formatting.notices import build_rotation_notice_embed

logger = logging.getLogger(__name__)

MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH: Final[int] = 100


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


def build_rotation_autocomplete_choices(*, entries: Sequence[RotationListEntry]) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices displaying `alias [🔒] - Name`."""
    choices: list[app_commands.Choice[str]] = []
    for entry in entries[:MAX_ROTATION_AUTOCOMPLETE_RESULTS]:
        lock = " 🔒" if entry.access == PartyAccess.PRIVATE else ""
        label = f"{entry.alias}{lock} - {entry.name}"
        if len(label) > MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH:
            label = f"{label[: MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH - 1]}…"
        choices.append(app_commands.Choice(name=label, value=entry.alias))
    return choices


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
