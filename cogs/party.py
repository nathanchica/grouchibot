from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from data.client import is_client_initialized
from data.party.queries import get_next_party_member_expiration
from handlers.party.mention import handle_mention_party
from handlers.party.slash import (
    handle_slash_party_add,
    handle_slash_party_alias_autocomplete,
    handle_slash_party_availability,
    handle_slash_party_channel,
    handle_slash_party_create,
    handle_slash_party_delete,
    handle_slash_party_demote,
    handle_slash_party_edit,
    handle_slash_party_join,
    handle_slash_party_leave,
    handle_slash_party_list,
    handle_slash_party_move,
    handle_slash_party_move_from_autocomplete,
    handle_slash_party_move_to_autocomplete,
    handle_slash_party_promote,
    handle_slash_party_remove,
    handle_slash_party_self,
    handle_slash_party_view,
)
from services.party.members import sweep_expired_party_members
from services.party.scheduler import (
    PartyExpirationScheduler,
    get_party_expiration_scheduler,
    set_party_expiration_scheduler,
)
from utils.interactions import SlashDeferPolicy, slash_defer_extras


@app_commands.guild_only()
class PartyCog(
    commands.GroupCog,
    group_name="party",
    group_description="Create, join, and manage server parties",
):
    """Mention and slash commands for per-server party management plus background temp-member cleanup."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.expiration_scheduler = PartyExpirationScheduler(
            sweep_fn=self._sweep_expired_members,
            next_expiry_fn=self._get_next_expiration,
            wait_until_ready_fn=self._wait_until_ready,
            is_client_initialized_fn=self._is_db_initialized,
        )

    async def cog_load(self) -> None:
        """Starts the background temporary-member expiration scheduler when DB connections are enabled."""
        if getattr(self.bot, "connect_db", False) and not self.expiration_scheduler.is_running:
            self.expiration_scheduler.start()
            set_party_expiration_scheduler(self.expiration_scheduler)

    async def cog_unload(self) -> None:
        """Stops the background temporary-member expiration scheduler when the cog unloads."""
        try:
            await self.expiration_scheduler.aclose()
        finally:
            if get_party_expiration_scheduler() is self.expiration_scheduler:
                set_party_expiration_scheduler(None)

    def _is_db_initialized(self) -> bool:
        return is_client_initialized()

    async def _wait_until_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def _get_next_expiration(self) -> datetime | None:
        return await get_next_party_member_expiration()

    async def _sweep_expired_members(self, curr_time: datetime) -> None:
        await sweep_expired_party_members(bot=self.bot, curr_time=curr_time)

    async def _autocomplete_all_parties(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_party_alias_autocomplete(
            interaction=interaction,
            current=current,
            scope="all",
        )

    async def _autocomplete_member_parties(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_party_alias_autocomplete(
            interaction=interaction,
            current=current,
            scope="member",
        )

    async def _autocomplete_leader_or_admin_parties(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_party_alias_autocomplete(
            interaction=interaction,
            current=current,
            scope="leader_or_admin",
        )

    async def _autocomplete_move_from_parties(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_party_move_from_autocomplete(
            interaction=interaction,
            current=current,
        )

    async def _autocomplete_move_to_parties(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_party_move_to_autocomplete(
            interaction=interaction,
            current=current,
        )

    @app_commands.command(
        name="create",
        description="Create a new party in this server",
        extras=slash_defer_extras(SlashDeferPolicy.NONE),
    )
    async def create_party_slash(self, interaction: discord.Interaction) -> None:
        """Opens the Create Party modal and posts a public party card on submit."""
        await handle_slash_party_create(bot=self.bot, interaction=interaction)

    @app_commands.command(
        name="list",
        description="List all parties in this server",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    async def list_parties_slash(self, interaction: discord.Interaction) -> None:
        """Displays a paginated list of all server parties sorted alphabetically by alias."""
        await handle_slash_party_list(interaction=interaction)

    @app_commands.command(
        name="view",
        description="View a party's details and members",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(alias="The party alias to view")
    @app_commands.autocomplete(alias=_autocomplete_all_parties)
    async def view_party_slash(self, interaction: discord.Interaction, *, alias: str) -> None:
        """Displays the public party card with quick-action buttons."""
        await handle_slash_party_view(bot=self.bot, interaction=interaction, alias=alias)

    @app_commands.command(
        name="availability",
        description="Find party members available now or at a specific time",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(
        alias="The party alias to check",
        when="Optional time to check (e.g. now, in 2hrs, tomorrow 6pm, dec 12 3pm; defaults to now)",
    )
    @app_commands.autocomplete(alias=_autocomplete_all_parties)
    async def party_availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        alias: str,
        when: str | None = None,
    ) -> None:
        """Displays active party members available at `when` (defaulting to now)."""
        await handle_slash_party_availability(
            bot=self.bot,
            interaction=interaction,
            alias=alias,
            when=when,
        )

    @app_commands.command(
        name="join",
        description="Join a party",
        extras=slash_defer_extras(SlashDeferPolicy.NONE),
    )
    @app_commands.describe(alias="The party alias to join")
    @app_commands.autocomplete(alias=_autocomplete_all_parties)
    async def join_party_slash(self, interaction: discord.Interaction, *, alias: str) -> None:
        """Opens the Join Party modal for `<alias>`."""
        await handle_slash_party_join(interaction=interaction, alias=alias)

    @app_commands.command(
        name="leave",
        description="Leave a party",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(alias="The party alias to leave")
    @app_commands.autocomplete(alias=_autocomplete_member_parties)
    async def leave_party_slash(self, interaction: discord.Interaction, *, alias: str) -> None:
        """Removes you from `<alias>`."""
        await handle_slash_party_leave(interaction=interaction, alias=alias)

    @app_commands.command(
        name="self",
        description="View or edit your membership details in a party",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(alias="The party alias to inspect")
    @app_commands.autocomplete(alias=_autocomplete_member_parties)
    async def self_party_slash(self, interaction: discord.Interaction, *, alias: str) -> None:
        """Shows your membership card with an Edit My Info modal button."""
        await handle_slash_party_self(interaction=interaction, alias=alias)

    @app_commands.command(
        name="add",
        description="(Leader/Admin) Add server members to a party",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IF_USER),
    )
    @app_commands.describe(
        alias="The party alias",
        user="Optional server member to add immediately (omit to open the multi-user form)",
    )
    @app_commands.autocomplete(alias=_autocomplete_leader_or_admin_parties)
    async def add_party_member_slash(
        self,
        interaction: discord.Interaction,
        *,
        alias: str,
        user: discord.Member | None = None,
    ) -> None:
        """Opens the Add Members modal when `user` is omitted, or immediately adds `user` permanently."""
        await handle_slash_party_add(interaction=interaction, alias=alias, user=user)

    @app_commands.command(
        name="remove",
        description="(Leader/Admin) Remove a member from a party",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(alias="The party alias", user="The member to remove")
    @app_commands.autocomplete(alias=_autocomplete_leader_or_admin_parties)
    async def remove_party_member_slash(
        self,
        interaction: discord.Interaction,
        *,
        alias: str,
        user: discord.User,
    ) -> None:
        """Removes `user` from `<alias>`."""
        await handle_slash_party_remove(interaction=interaction, alias=alias, user=user)

    @app_commands.command(
        name="move",
        description="(Leader/Admin) Move a server member from one party to another",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(
        user="The server member to move",
        from_party="The party alias to move the member from",
        to_party="The party alias to move the member to",
    )
    @app_commands.autocomplete(
        from_party=_autocomplete_move_from_parties,
        to_party=_autocomplete_move_to_parties,
    )
    async def move_party_member_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member,
        from_party: str,
        to_party: str,
    ) -> None:
        """Moves `user` from `from_party` to `to_party` as a permanent member."""
        await handle_slash_party_move(
            interaction=interaction,
            user=user,
            from_party=from_party,
            to_party=to_party,
        )

    @app_commands.command(
        name="edit",
        description="(Leader/Admin) Edit a party's settings",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(alias="The party alias to edit")
    @app_commands.autocomplete(alias=_autocomplete_leader_or_admin_parties)
    async def edit_party_slash(self, interaction: discord.Interaction, *, alias: str) -> None:
        """Prompts ephemerally to open the pre-filled Edit Party modal for `<alias>`."""
        await handle_slash_party_edit(interaction=interaction, alias=alias)

    @app_commands.command(
        name="channel",
        description="(Leader/Admin) Attach or clear a Discord channel or thread for a party",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(alias="The party alias to configure a channel for")
    @app_commands.autocomplete(alias=_autocomplete_leader_or_admin_parties)
    async def channel_party_slash(self, interaction: discord.Interaction, *, alias: str) -> None:
        """Opens an ephemeral editor to attach or detach a text channel or thread for `<alias>`."""
        await handle_slash_party_channel(interaction=interaction, alias=alias)

    @app_commands.command(
        name="promote",
        description="(Leader/Admin) Promote a server member to party leader",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(alias="The party alias", user="The server member to promote")
    @app_commands.autocomplete(alias=_autocomplete_leader_or_admin_parties)
    async def promote_party_leader_slash(
        self,
        interaction: discord.Interaction,
        *,
        alias: str,
        user: discord.Member,
    ) -> None:
        """Promotes `user` to leader of `<alias>`."""
        await handle_slash_party_promote(interaction=interaction, alias=alias, user=user)

    @app_commands.command(
        name="demote",
        description="(Leader/Admin) Remove party leader status from a user",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC),
    )
    @app_commands.describe(alias="The party alias", user="The party leader to demote")
    @app_commands.autocomplete(alias=_autocomplete_leader_or_admin_parties)
    async def demote_party_leader_slash(
        self,
        interaction: discord.Interaction,
        *,
        alias: str,
        user: discord.User,
    ) -> None:
        """Demotes `user` from leader of `<alias>`."""
        await handle_slash_party_demote(interaction=interaction, alias=alias, user=user)

    @app_commands.command(
        name="delete",
        description="(Leader/Admin) Delete a party",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(alias="The party alias to delete")
    @app_commands.autocomplete(alias=_autocomplete_leader_or_admin_parties)
    async def delete_party_slash(self, interaction: discord.Interaction, *, alias: str) -> None:
        """Prompts ephemerally to confirm deleting `<alias>`."""
        await handle_slash_party_delete(interaction=interaction, alias=alias)

    @commands.group(name="party", aliases=["p"], invoke_without_command=True, case_insensitive=True)
    async def party_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Create, join, and manage server parties via mention commands."""
        await handle_mention_party(bot=self.bot, context=context, args=args)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PartyCog(bot))
