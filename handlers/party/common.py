import logging
from collections.abc import Sequence
from typing import Final

import discord
from discord import app_commands
from discord.ext import commands

from db.constants import PartyAccess
from db.parties import MAX_PARTY_AUTOCOMPLETE_RESULTS, PartyListEntry
from views.party.formatting import PartyAnnouncementChunk

logger = logging.getLogger(__name__)

MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH: Final[int] = 100


def build_party_autocomplete_choices(*, entries: Sequence[PartyListEntry]) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices displaying `alias [🔒] — Name`."""
    choices: list[app_commands.Choice[str]] = []
    for entry in entries[:MAX_PARTY_AUTOCOMPLETE_RESULTS]:
        lock = " 🔒" if entry.access == PartyAccess.PRIVATE else ""
        label = f"{entry.alias}{lock} — {entry.name}"
        if len(label) > MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH:
            label = f"{label[: MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH - 1]}…"
        choices.append(app_commands.Choice(name=label, value=entry.alias))
    return choices


async def send_mention_announcement_chunks(
    *,
    context: commands.Context,
    chunks: Sequence[PartyAnnouncementChunk],
) -> bool:
    """Sends announcement chunks for a mention command, returning True if chunk 0 was delivered."""
    if not chunks:
        return False

    first = chunks[0]
    try:
        await context.reply(
            first.content,
            mention_author=False,
            allowed_mentions=first.allowed_mentions,
        )
    except discord.HTTPException:
        logger.warning(
            "Failed to send mention party announcement in channel %s",
            getattr(context.channel, "id", None),
            exc_info=True,
        )
        return False

    for chunk in chunks[1:]:
        try:
            await context.channel.send(
                chunk.content,
                allowed_mentions=chunk.allowed_mentions,
            )
        except discord.HTTPException:
            logger.warning(
                "Failed to send overflow party announcement chunk in channel %s",
                getattr(context.channel, "id", None),
                exc_info=True,
            )
            break

    return True


async def send_slash_announcement_chunks(
    *,
    interaction: discord.Interaction,
    chunks: Sequence[PartyAnnouncementChunk],
) -> bool:
    """Sends announcement chunks via slash interaction followups, returning True if chunk 0 succeeded."""
    if not chunks:
        return False

    first = chunks[0]
    try:
        await interaction.followup.send(
            first.content,
            allowed_mentions=first.allowed_mentions,
        )
    except discord.HTTPException:
        logger.warning(
            "Failed to send slash party announcement in server %s",
            getattr(getattr(interaction, "guild", None), "id", None),
            exc_info=True,
        )
        return False

    for chunk in chunks[1:]:
        try:
            await interaction.followup.send(
                chunk.content,
                allowed_mentions=chunk.allowed_mentions,
            )
        except discord.HTTPException:
            logger.warning(
                "Failed to send overflow slash party announcement chunk in server %s",
                getattr(getattr(interaction, "guild", None), "id", None),
                exc_info=True,
            )
            break

    return True


async def send_modal_public_embed(
    *,
    interaction: discord.Interaction,
    embed: discord.Embed,
) -> None:
    """Sends a public non-pinging embed response from a modal submit interaction."""
    if interaction.response.is_done() is True:
        await interaction.followup.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.send_message(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
