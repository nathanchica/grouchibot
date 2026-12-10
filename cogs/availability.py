import logging
from typing import Final

import discord
from discord import app_commands
from discord.ext import commands, tasks

from data.client import is_client_initialized
from handlers.availability.mention import handle_mention_availability
from handlers.availability.slash import (
    handle_slash_availability_clear,
    handle_slash_availability_edit,
    handle_slash_availability_special_add,
    handle_slash_availability_special_edit,
    handle_slash_availability_view,
)
from services.availability.actions import sweep_expired_special_availability
from services.availability.types import AvailabilityClearScope, AvailabilityOverrideMode

logger = logging.getLogger(__name__)

AVAILABILITY_EXPIRATION_SWEEP_INTERVAL_HOURS: Final[int] = 6


@app_commands.guild_only()
class AvailabilityCog(
    commands.GroupCog,
    group_name="availability",
    group_description="View and manage your personal availability schedule",
):
    """Slash and mention commands for global personal availability schedules plus expired-override sweeps."""

    special = app_commands.Group(
        name="special",
        description="Manage date-specific special hours and days off",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        """Starts the periodic expired-override sweep when DB connections are enabled."""
        if getattr(self.bot, "connect_db", False) and not self.sweep_expired_overrides.is_running():
            self.sweep_expired_overrides.start()

    async def cog_unload(self) -> None:
        """Stops the periodic expired-override sweep when the cog unloads."""
        if self.sweep_expired_overrides.is_running():
            self.sweep_expired_overrides.cancel()

    @tasks.loop(hours=AVAILABILITY_EXPIRATION_SWEEP_INTERVAL_HOURS)
    async def sweep_expired_overrides(self) -> None:
        """Silently sweeps expired special-date overrides past the global grace window."""
        if not is_client_initialized():
            return
        try:
            await sweep_expired_special_availability()
        except Exception:
            logger.exception("Background availability override expiration sweep failed")

    @sweep_expired_overrides.before_loop
    async def before_sweep_expired_overrides(self) -> None:
        """Waits until the bot is ready before running background availability sweeps."""
        await self.bot.wait_until_ready()

    @app_commands.command(name="view", description="View your availability (or another member's)")
    @app_commands.describe(
        user="Server member to inspect (defaults to yourself)",
        public="Post publicly in UTC with a View in My Timezone button instead of privately",
    )
    async def view_availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member | None = None,
        public: bool = False,
    ) -> None:
        """Displays effective availability privately in your timezone or publicly in UTC."""
        await handle_slash_availability_view(interaction=interaction, user=user, public=public)

    @app_commands.command(name="edit", description="Edit your recurring weekly availability schedule")
    async def edit_availability_slash(self, interaction: discord.Interaction) -> None:
        """Opens a pre-filled modal to edit or clear your recurring weekly schedule."""
        await handle_slash_availability_edit(interaction=interaction)

    @special.command(name="add", description="Add or update special hours or days off for specific dates")
    @app_commands.describe(
        schedule="Special schedule (e.g. 'Dec 18 8-10pm', 'Dec 24-26 off', 'now for 2h')",
        mode="Whether to add onto or replace regular weekly hours (defaults to replace, or add for 'now for ...')",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Add (extra hours)", value=AvailabilityOverrideMode.ADD.value),
            app_commands.Choice(name="Replace (override regular hours)", value=AvailabilityOverrideMode.REPLACE.value),
        ]
    )
    async def special_add_slash(
        self,
        interaction: discord.Interaction,
        *,
        schedule: str,
        mode: app_commands.Choice[str] | None = None,
    ) -> None:
        """Adds or updates special-date overrides and shows interactive Add/Replace feedback."""
        await handle_slash_availability_special_add(
            interaction=interaction,
            schedule=schedule,
            mode=mode.value if mode is not None else None,
        )

    @special.command(name="edit", description="Bulk-edit all of your active special hours and days off")
    async def special_edit_slash(self, interaction: discord.Interaction) -> None:
        """Opens a pre-filled modal to edit or clear all active special-date overrides."""
        await handle_slash_availability_special_edit(interaction=interaction)

    @app_commands.command(name="clear", description="Clear your saved availability schedule")
    @app_commands.describe(scope="Which part of your saved availability to clear (defaults to all)")
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="All (weekly + special)", value=AvailabilityClearScope.ALL.value),
            app_commands.Choice(name="Weekly schedule only", value=AvailabilityClearScope.WEEKLY.value),
            app_commands.Choice(name="Special hours only", value=AvailabilityClearScope.SPECIAL.value),
        ]
    )
    async def clear_availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        scope: app_commands.Choice[str] | None = None,
    ) -> None:
        """Prompts for confirmation before clearing saved weekly, special, or all availability."""
        await handle_slash_availability_clear(
            interaction=interaction,
            scope=scope.value if scope is not None else AvailabilityClearScope.ALL,
        )

    @commands.group(name="availability", aliases=["avail"], invoke_without_command=True, case_insensitive=True)
    async def availability_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """View personal availability schedules via mention commands."""
        await handle_mention_availability(bot=self.bot, context=context, args=args)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AvailabilityCog(bot))
