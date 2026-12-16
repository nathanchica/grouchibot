from collections.abc import Sequence

import discord
from discord import app_commands

from data.party.types import PartyListEntry
from handlers.common import build_aliased_autocomplete_choices
from services.party.queries import MAX_PARTY_AUTOCOMPLETE_RESULTS


def build_party_autocomplete_choices(*, entries: Sequence[PartyListEntry]) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices displaying `alias [🔒] - Name`."""
    return build_aliased_autocomplete_choices(
        entries=entries,
        limit=MAX_PARTY_AUTOCOMPLETE_RESULTS,
    )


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
