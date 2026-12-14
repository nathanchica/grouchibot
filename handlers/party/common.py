from collections.abc import Sequence
from typing import Final

import discord
from discord import app_commands

from data.party.constants import PartyAccess
from data.party.types import PartyListEntry
from services.party.queries import MAX_PARTY_AUTOCOMPLETE_RESULTS

MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH: Final[int] = 100


def build_party_autocomplete_choices(*, entries: Sequence[PartyListEntry]) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices displaying `alias [🔒] - Name`."""
    choices: list[app_commands.Choice[str]] = []
    for entry in entries[:MAX_PARTY_AUTOCOMPLETE_RESULTS]:
        lock = " 🔒" if entry.access == PartyAccess.PRIVATE else ""
        label = f"{entry.alias}{lock} - {entry.name}"
        if len(label) > MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH:
            label = f"{label[: MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH - 1]}…"
        choices.append(app_commands.Choice(name=label, value=entry.alias))
    return choices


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
