import logging

import discord

logger = logging.getLogger(__name__)


async def send_ephemeral_notice(*, interaction: discord.Interaction, message: str) -> None:
    """Sends an ephemeral interaction notice via initial response or followup, ignoring Discord HTTP errors."""
    try:
        if interaction.response.is_done() is True:
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        guild = getattr(interaction, "guild", None)
        guild_id = getattr(guild, "id", None) or getattr(interaction, "guild_id", None)
        logger.warning(
            "Failed to send ephemeral notice in server %s",
            guild_id,
            exc_info=True,
        )
