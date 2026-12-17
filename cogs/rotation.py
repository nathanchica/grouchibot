import discord
from discord import app_commands
from discord.ext import commands

from data.client import is_client_initialized
from handlers.rotation.common import (
    handle_slash_rotation_alias_autocomplete,
    handle_slash_rotation_slot_autocomplete,
    handle_slash_rotation_team_autocomplete,
)
from handlers.rotation.hooks import (
    handle_rotation_member_remove,
    handle_rotation_member_update,
    handle_rotation_raw_member_remove,
)
from handlers.rotation.lifecycle import (
    handle_rotation_channel_or_thread_deleted,
    handle_slash_rotation_start,
    handle_slash_rotation_stop,
)
from handlers.rotation.roster import (
    handle_slash_rotation_demote,
    handle_slash_rotation_join,
    handle_slash_rotation_leave,
    handle_slash_rotation_member_add,
    handle_slash_rotation_member_remove,
    handle_slash_rotation_promote,
)
from handlers.rotation.rotations import (
    handle_slash_rotation_availability,
    handle_slash_rotation_channel,
    handle_slash_rotation_create,
    handle_slash_rotation_delete,
    handle_slash_rotation_edit,
    handle_slash_rotation_list,
    handle_slash_rotation_view,
)
from handlers.rotation.slots import (
    handle_slash_rotation_slot_add,
    handle_slash_rotation_slot_assign,
    handle_slash_rotation_slot_priority,
    handle_slash_rotation_slot_remove,
    handle_slash_rotation_slot_rename,
    handle_slash_rotation_slot_swap,
    handle_slash_rotation_slot_unassign,
)
from handlers.rotation.teams import (
    handle_slash_rotation_team_add,
    handle_slash_rotation_team_remove,
    handle_slash_rotation_team_rename,
)
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from services.rotation.hooks import RotationRecomputeWorker
from services.rotation_hooks import (
    clear_rotation_hook_listeners,
    register_rotation_hook_listeners,
)
from utils.interactions import SlashDeferPolicy, slash_defer_extras


class _RotationChannelTransformer(app_commands.Transformer):
    """Restricts Discord's channel picker to text/thread types while preserving uncached archived threads."""

    @property
    def type(self) -> discord.AppCommandOptionType:
        return discord.AppCommandOptionType.channel

    @property
    def channel_types(self) -> list[discord.ChannelType]:
        return list(ALLOWED_PARTY_CHANNEL_TYPES)

    async def transform(
        self,
        interaction: discord.Interaction,
        value: app_commands.AppCommandChannel | app_commands.AppCommandThread,
        /,
    ) -> app_commands.AppCommandChannel | app_commands.AppCommandThread:
        # Return the raw wrapper so the service layer can fall back to REST fetch_channel on cache miss.
        return value


@app_commands.guild_only()
class RotationCog(
    commands.GroupCog,
    group_name="rotation",
    group_description="Create, view, and manage channel-bound player rotations",
):
    """Slash commands for channel-bound player rotations and rosters."""

    member = app_commands.Group(
        name="member",
        description="(Leader/Admin) Manage rotation roster members",
    )
    team = app_commands.Group(
        name="team",
        description="(Leader/Admin) Manage rotation teams",
    )
    slot = app_commands.Group(
        name="slot",
        description="(Leader/Admin) Manage rotation map slots, priorities, and assignments",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.recompute_worker = RotationRecomputeWorker(
            bot=bot,
            wait_until_ready_fn=self._wait_until_ready,
            is_client_initialized_fn=self._is_db_initialized,
        )

    async def cog_load(self) -> None:
        """Starts the background rotation recompute worker and registers hook listeners when DB is enabled."""
        if getattr(self.bot, "connect_db", False) and not self.recompute_worker.is_running:
            self.recompute_worker.start()
            register_rotation_hook_listeners(
                on_user_updated=self.recompute_worker.enqueue_user_update,
                on_server_config_updated=self.recompute_worker.enqueue_server_config_update,
            )

    async def cog_unload(self) -> None:
        """Stops the background rotation recompute worker and unregisters its hook listeners."""
        try:
            await self.recompute_worker.aclose()
        finally:
            clear_rotation_hook_listeners(
                on_user_updated=self.recompute_worker.enqueue_user_update,
                on_server_config_updated=self.recompute_worker.enqueue_server_config_update,
            )

    def _is_db_initialized(self) -> bool:
        return is_client_initialized()

    async def _wait_until_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def _autocomplete_all_rotations(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_alias_autocomplete(
            interaction=interaction,
            current=current,
            scope="all",
        )

    async def _autocomplete_admin_rotations(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_alias_autocomplete(
            interaction=interaction,
            current=current,
            scope="admin",
        )

    async def _autocomplete_bound_teams(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_team_autocomplete(
            interaction=interaction,
            current=current,
            scope="leader_or_admin",
        )

    async def _autocomplete_bound_slots(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_slot_autocomplete(
            interaction=interaction,
            current=current,
            scope="leader_or_admin",
        )

    @app_commands.command(
        name="create",
        description="(Admin) Create a rotation bound to this channel",
        extras=slash_defer_extras(SlashDeferPolicy.NONE),
    )
    async def create_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Opens the Create Rotation modal and posts a public rotation card on submit."""
        await handle_slash_rotation_create(bot=self.bot, interaction=interaction)

    @app_commands.command(
        name="list",
        description="List all rotations in this server",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def list_rotations_slash(self, interaction: discord.Interaction) -> None:
        """Displays an ephemeral paginated list of all server rotations sorted by alias."""
        await handle_slash_rotation_list(interaction=interaction)

    @app_commands.command(
        name="view",
        description="View a rotation's details, teams, and roster",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC),
    )
    @app_commands.describe(
        alias="Rotation alias to view (defaults to this channel's rotation)",
        public="Post the rotation card publicly in this channel instead of privately",
    )
    @app_commands.autocomplete(alias=_autocomplete_all_rotations)
    async def view_rotation_slash(
        self,
        interaction: discord.Interaction,
        *,
        alias: str | None = None,
        public: bool = False,
    ) -> None:
        """Displays the rotation info card ephemerally by default or publicly when `public=True`."""
        await handle_slash_rotation_view(
            bot=self.bot,
            interaction=interaction,
            alias=alias,
            public=public,
        )

    @app_commands.command(
        name="availability",
        description="Find rotation roster members available now or at a specific time",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC),
    )
    @app_commands.describe(
        when="Optional time to check (e.g. now, in 2hrs, tomorrow 6pm, dec 12 3pm; defaults to now)",
        public="Post the availability list publicly in this channel instead of privately",
    )
    async def rotation_availability_slash(
        self,
        interaction: discord.Interaction,
        *,
        when: str | None = None,
        public: bool = False,
    ) -> None:
        """Displays active roster members of this channel's rotation available at `when`."""
        await handle_slash_rotation_availability(
            bot=self.bot,
            interaction=interaction,
            when=when,
            public=public,
        )

    @app_commands.command(
        name="edit",
        description="(Leader/Admin) Edit this channel's rotation settings",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def edit_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Prompts ephemerally to open the pre-filled Edit Rotation modal."""
        await handle_slash_rotation_edit(interaction=interaction)

    @app_commands.command(
        name="channel",
        description="(Admin) Move a rotation to another text channel or thread",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        channel="Target text channel or unlocked thread to bind this rotation to",
        alias="Rotation alias to move (defaults to this channel's rotation)",
    )
    @app_commands.autocomplete(alias=_autocomplete_admin_rotations)
    async def channel_rotation_slash(
        self,
        interaction: discord.Interaction,
        *,
        channel: app_commands.Transform[
            app_commands.AppCommandChannel | app_commands.AppCommandThread,
            _RotationChannelTransformer,
        ],
        alias: str | None = None,
    ) -> None:
        """Moves a rotation's channel binding to `<channel>`."""
        await handle_slash_rotation_channel(
            bot=self.bot,
            interaction=interaction,
            channel=channel,
            alias=alias,
        )

    @app_commands.command(
        name="delete",
        description="(Admin) Delete a rotation",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(alias="Rotation alias to delete (defaults to this channel's rotation)")
    @app_commands.autocomplete(alias=_autocomplete_admin_rotations)
    async def delete_rotation_slash(
        self,
        interaction: discord.Interaction,
        *,
        alias: str | None = None,
    ) -> None:
        """Prompts ephemerally to confirm deleting a rotation."""
        await handle_slash_rotation_delete(interaction=interaction, alias=alias)

    @app_commands.command(
        name="start",
        description="(Leader/Admin) Start this channel's rotation and build its 24-hour schedule",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION),
    )
    async def start_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Starts this channel's rotation, consumes pre-start seeds, and posts the 24-hour schedule."""
        await handle_slash_rotation_start(bot=self.bot, interaction=interaction)

    @app_commands.command(
        name="stop",
        description="(Leader/Admin) Stop this channel's running rotation",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION),
    )
    async def stop_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Stops this channel's running rotation and posts a public confirmation card."""
        await handle_slash_rotation_stop(bot=self.bot, interaction=interaction)

    @app_commands.command(
        name="join",
        description="Join this channel's rotation roster",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def join_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Joins this channel's rotation roster after checking prerequisites."""
        await handle_slash_rotation_join(interaction=interaction)

    @app_commands.command(
        name="leave",
        description="Leave this channel's rotation roster",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def leave_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Removes you from this channel's rotation roster."""
        await handle_slash_rotation_leave(interaction=interaction)

    @app_commands.command(
        name="promote",
        description="(Leader/Admin) Promote a server member to rotation leader",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(user="Server member to promote to rotation leader")
    async def promote_rotation_leader_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member,
    ) -> None:
        """Promotes `user` to leader of this channel's rotation."""
        await handle_slash_rotation_promote(interaction=interaction, user=user)

    @app_commands.command(
        name="demote",
        description="(Leader/Admin) Remove rotation leader status from a user",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(user="Rotation leader to demote")
    async def demote_rotation_leader_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.User,
    ) -> None:
        """Removes rotation leader status from `user` in this channel's rotation."""
        await handle_slash_rotation_demote(interaction=interaction, user=user)

    @member.command(
        name="add",
        description="(Leader/Admin) Add server members to this rotation roster",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL_IF_USER),
    )
    @app_commands.describe(
        user="Optional server member to add immediately (omit to open the multi-user form)",
    )
    async def add_rotation_member_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.Member | None = None,
    ) -> None:
        """Opens the Add Roster Members modal when `user` is omitted, or immediately adds `user`."""
        await handle_slash_rotation_member_add(interaction=interaction, user=user)

    @member.command(
        name="remove",
        description="(Leader/Admin) Remove a member from this rotation roster",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(user="Roster member to remove")
    async def remove_rotation_member_slash(
        self,
        interaction: discord.Interaction,
        *,
        user: discord.User,
    ) -> None:
        """Removes `user` from this channel's rotation roster."""
        await handle_slash_rotation_member_remove(interaction=interaction, user=user)

    @team.command(
        name="add",
        description="(Leader/Admin) Add a team to this channel's rotation",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(name="Team name (1-50 characters, e.g. Team 1 or ch19)")
    async def add_rotation_team_slash(
        self,
        interaction: discord.Interaction,
        *,
        name: str,
    ) -> None:
        """Adds a team named `name` to this channel's rotation."""
        await handle_slash_rotation_team_add(interaction=interaction, name=name)

    @team.command(
        name="rename",
        description="(Leader/Admin) Rename a team in this channel's rotation",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        team="Team to rename",
        name="New team name (1-50 characters)",
    )
    @app_commands.autocomplete(team=_autocomplete_bound_teams)
    async def rename_rotation_team_slash(
        self,
        interaction: discord.Interaction,
        *,
        team: str,
        name: str,
    ) -> None:
        """Renames `team` in this channel's rotation to `name`."""
        await handle_slash_rotation_team_rename(interaction=interaction, team=team, name=name)

    @team.command(
        name="remove",
        description="(Leader/Admin) Remove a team from this channel's rotation",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(team="Team to remove")
    @app_commands.autocomplete(team=_autocomplete_bound_teams)
    async def remove_rotation_team_slash(
        self,
        interaction: discord.Interaction,
        *,
        team: str,
    ) -> None:
        """Prompts ephemerally to confirm removing `team` from this channel's rotation."""
        await handle_slash_rotation_team_remove(interaction=interaction, team=team)

    @slot.command(
        name="add",
        description="(Leader/Admin) Add a map slot to a team in this rotation",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        name="Slot name (1-30 characters, e.g. Top Platform)",
        team="Team to add the slot to (required when multiple teams exist)",
    )
    @app_commands.autocomplete(team=_autocomplete_bound_teams)
    async def add_rotation_slot_slash(
        self,
        interaction: discord.Interaction,
        *,
        name: str,
        team: str | None = None,
    ) -> None:
        """Adds a map slot named `name` to `team` (or the sole team in 1-team rotations)."""
        await handle_slash_rotation_slot_add(interaction=interaction, name=name, team=team)

    @slot.command(
        name="rename",
        description="(Leader/Admin) Rename a map slot in this rotation",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        slot="Map slot to rename (or <team>:<slot>)",
        name="New slot name (1-30 characters)",
        team="Optional team filter when multiple teams share a slot name",
    )
    @app_commands.autocomplete(slot=_autocomplete_bound_slots, team=_autocomplete_bound_teams)
    async def rename_rotation_slot_slash(
        self,
        interaction: discord.Interaction,
        *,
        slot: str,
        name: str,
        team: str | None = None,
    ) -> None:
        """Renames `slot` in this channel's rotation to `name`."""
        await handle_slash_rotation_slot_rename(interaction=interaction, slot=slot, name=name, team=team)

    @slot.command(
        name="remove",
        description="(Leader/Admin) Remove a map slot from this rotation",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        slot="Map slot to remove (or <team>:<slot>)",
        team="Optional team filter when multiple teams share a slot name",
    )
    @app_commands.autocomplete(slot=_autocomplete_bound_slots, team=_autocomplete_bound_teams)
    async def remove_rotation_slot_slash(
        self,
        interaction: discord.Interaction,
        *,
        slot: str,
        team: str | None = None,
    ) -> None:
        """Prompts ephemerally to confirm removing `slot` from this channel's rotation."""
        await handle_slash_rotation_slot_remove(interaction=interaction, slot=slot, team=team)

    @slot.command(
        name="priority",
        description="(Leader/Admin) Configure priority members for a map slot",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        slot="Map slot to configure priorities for (or <team>:<slot>)",
        team="Optional team filter when multiple teams share a slot name",
    )
    @app_commands.autocomplete(slot=_autocomplete_bound_slots, team=_autocomplete_bound_teams)
    async def rotation_slot_priority_slash(
        self,
        interaction: discord.Interaction,
        *,
        slot: str,
        team: str | None = None,
    ) -> None:
        """Opens the ephemeral priority member editor for `slot`."""
        await handle_slash_rotation_slot_priority(interaction=interaction, slot=slot, team=team)

    @slot.command(
        name="assign",
        description="(Leader/Admin) Assign a player to a slot",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION),
    )
    @app_commands.describe(
        slot="Map slot to assign (or <team>:<slot>)",
        user="Roster member to assign to this slot",
        duration="Optional shift duration (30m to 18h in 30m steps, e.g. 2h or 1h 30m)",
        when="Optional start time while running (e.g. now, in 2hrs, tomorrow 6pm; defaults to now)",
        team="Optional team filter when multiple teams share a slot name",
    )
    @app_commands.autocomplete(slot=_autocomplete_bound_slots, team=_autocomplete_bound_teams)
    async def rotation_slot_assign_slash(
        self,
        interaction: discord.Interaction,
        *,
        slot: str,
        user: discord.Member,
        duration: str | None = None,
        when: str | None = None,
        team: str | None = None,
    ) -> None:
        """Pre-seeds a stopped slot ephemerally or assigns a running slot manually from `when`."""
        await handle_slash_rotation_slot_assign(
            bot=self.bot,
            interaction=interaction,
            slot=slot,
            user=user,
            duration=duration,
            when=when,
            team=team,
        )

    @slot.command(
        name="unassign",
        description="(Leader/Admin) Unassign a player from a slot",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION),
    )
    @app_commands.describe(
        slot="Map slot to unassign (or <team>:<slot>)",
        when="Optional start time while running (e.g. now, in 2hrs, tomorrow 6pm; defaults to now)",
        team="Optional team filter when multiple teams share a slot name",
    )
    @app_commands.autocomplete(slot=_autocomplete_bound_slots, team=_autocomplete_bound_teams)
    async def rotation_slot_unassign_slash(
        self,
        interaction: discord.Interaction,
        *,
        slot: str,
        when: str | None = None,
        team: str | None = None,
    ) -> None:
        """Clears a stopped slot seed ephemerally or vacates a running slot's contiguous chain."""
        await handle_slash_rotation_slot_unassign(
            bot=self.bot,
            interaction=interaction,
            slot=slot,
            when=when,
            team=team,
        )

    @slot.command(
        name="swap",
        description="(Leader/Admin) Immediately swap active holders between two slots",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION),
    )
    @app_commands.describe(
        slot_a="First slot to swap (or <team>:<slot>)",
        slot_b="Second slot to swap (or <team>:<slot>)",
    )
    @app_commands.autocomplete(slot_a=_autocomplete_bound_slots, slot_b=_autocomplete_bound_slots)
    async def rotation_slot_swap_slash(
        self,
        interaction: discord.Interaction,
        *,
        slot_a: str,
        slot_b: str,
    ) -> None:
        """Immediately swaps active shift holders between two slots in this rotation."""
        await handle_slash_rotation_slot_swap(
            bot=self.bot,
            interaction=interaction,
            slot_a=slot_a,
            slot_b=slot_b,
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Auto-stops a running rotation in O(1) memory when its bound guild channel is deleted."""
        await handle_rotation_channel_or_thread_deleted(
            bot=self.bot,
            guild_id=getattr(getattr(channel, "guild", None), "id", None),
            channel_id=channel.id,
            reason="channel_deleted",
        )

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread) -> None:
        """Auto-stops a running rotation in O(1) memory when its bound cached thread is deleted."""
        await handle_rotation_channel_or_thread_deleted(
            bot=self.bot,
            guild_id=getattr(getattr(thread, "guild", None), "id", None),
            channel_id=thread.id,
            reason="thread_deleted",
        )

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        """Auto-stops a running rotation when an uncached or archived bound thread is deleted."""
        # Cached thread deletes are already dispatched to `on_thread_delete`.
        if payload.thread is not None:
            return
        await handle_rotation_channel_or_thread_deleted(
            bot=self.bot,
            guild_id=payload.guild_id,
            channel_id=payload.thread_id,
            reason="thread_deleted",
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Notifies the rotation recompute worker in O(1) memory when a member's blocked roles change."""
        await handle_rotation_member_update(bot=self.bot, before=before, after=after)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Cleans up departed members from guild rotations with zero DB work for non-rotation guilds."""
        await handle_rotation_member_remove(bot=self.bot, member=member)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        """Cleans up uncached departed members from guild rotations when on_member_remove does not fire."""
        # Cached member departures are already dispatched to `on_member_remove`.
        if isinstance(payload.user, discord.Member):
            return
        await handle_rotation_raw_member_remove(bot=self.bot, payload=payload)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RotationCog(bot))
