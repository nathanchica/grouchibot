import discord
from discord import app_commands
from discord.ext import commands

from handlers.rotation_v2.common import (
    handle_slash_rotation_alias_autocomplete,
    handle_slash_rotation_slot_autocomplete,
    handle_slash_rotation_team_autocomplete,
)
from handlers.rotation_v2.hooks import (
    handle_rotation_v2_member_remove,
    handle_rotation_v2_member_update,
    handle_rotation_v2_message,
    handle_rotation_v2_raw_member_remove,
)
from handlers.rotation_v2.lifecycle import (
    handle_rotation_v2_channel_or_thread_deleted,
    handle_rotation_v2_channel_update,
    handle_rotation_v2_thread_update,
    handle_slash_rotation_start,
    handle_slash_rotation_stop,
)
from handlers.rotation_v2.roster import (
    handle_slash_rotation_demote,
    handle_slash_rotation_join,
    handle_slash_rotation_leave,
    handle_slash_rotation_member_add,
    handle_slash_rotation_member_remove,
    handle_slash_rotation_promote,
)
from handlers.rotation_v2.rotations import (
    handle_slash_rotation_availability,
    handle_slash_rotation_channel,
    handle_slash_rotation_create,
    handle_slash_rotation_delete,
    handle_slash_rotation_edit,
    handle_slash_rotation_list,
    handle_slash_rotation_view,
)
from handlers.rotation_v2.runtime import RotationV2Runtime, set_rotation_v2_runtime
from handlers.rotation_v2.shifts import (
    handle_slash_rotation_cover,
    handle_slash_rotation_schedule,
)
from handlers.rotation_v2.slots import (
    handle_slash_rotation_slot_add,
    handle_slash_rotation_slot_assign,
    handle_slash_rotation_slot_priority,
    handle_slash_rotation_slot_remove,
    handle_slash_rotation_slot_rename,
    handle_slash_rotation_slot_swap,
    handle_slash_rotation_slot_unassign,
)
from handlers.rotation_v2.teams import (
    handle_slash_rotation_team_add,
    handle_slash_rotation_team_remove,
    handle_slash_rotation_team_rename,
)
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from services.rotation_v2.constants import RotationStopReason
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
        # Return the raw wrapper so the handler can fall back to REST fetch_channel on cache miss.
        return value


@app_commands.guild_only()
class RotationCog(
    commands.GroupCog,
    group_name="rotation",
    group_description="Create, view, and manage channel-bound player rotations",
):
    """Slash commands and gateway listeners for channel-bound player rotations."""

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
        self.runtime = RotationV2Runtime(bot=bot)

    async def cog_load(self) -> None:
        """Starts the rotation v2 runtime and registers persistent views and global hooks when DB is enabled."""
        if getattr(self.bot, "connect_db", False):
            # Register the global singleton only after startup succeeds so a failed start leaves no stale reference.
            self.runtime.start(
                register_dynamic_items=True,
                register_view_runtime=True,
                register_global_hooks=True,
            )
            set_rotation_v2_runtime(self.runtime)

    async def cog_unload(self) -> None:
        """Stops the rotation v2 runtime and clears any hooks and global references it owns."""
        await self.runtime.aclose()

    async def _autocomplete_all_rotations(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_alias_autocomplete(
            interaction=interaction,
            current=current,
            admin_only=False,
        )

    async def _autocomplete_admin_rotations(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_alias_autocomplete(
            interaction=interaction,
            current=current,
            admin_only=True,
        )

    async def _autocomplete_bound_teams(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_team_autocomplete(
            interaction=interaction,
            current=current,
            leader_or_admin_only=True,
        )

    async def _autocomplete_public_bound_teams(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_team_autocomplete(
            interaction=interaction,
            current=current,
            leader_or_admin_only=False,
        )

    async def _autocomplete_bound_slots(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await handle_slash_rotation_slot_autocomplete(
            interaction=interaction,
            current=current,
            leader_or_admin_only=True,
        )

    @app_commands.command(
        name="create",
        description="(Admin) Create a rotation bound to this channel",
        extras=slash_defer_extras(SlashDeferPolicy.NONE),
    )
    async def create_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Opens the Create Rotation modal and posts a public rotation card on submit."""
        await handle_slash_rotation_create(
            bot=self.bot,
            interaction=interaction,
            runtime=self.runtime,
        )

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
            runtime=self.runtime,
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
        name="schedule",
        description="View the 12-hour team schedule chart for this rotation",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL_UNLESS_PUBLIC),
    )
    @app_commands.describe(
        team="Optional team to display (defaults to the first team)",
        public="Post the schedule chart publicly in UTC instead of privately in your timezone",
    )
    @app_commands.autocomplete(team=_autocomplete_public_bound_teams)
    async def rotation_schedule_slash(
        self,
        interaction: discord.Interaction,
        *,
        team: str | None = None,
        public: bool = False,
    ) -> None:
        """Displays the 12-hour visual schedule chart for this channel's rotation."""
        await handle_slash_rotation_schedule(
            bot=self.bot,
            interaction=interaction,
            team=team,
            public=public,
        )

    @app_commands.command(
        name="cover",
        description="Request immediate cover or release a future portion of your shift",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        when="Optional start time to cover (e.g. now, in 1h, 8:30pm; defaults to now)",
        duration="Optional duration (e.g. 1h, 60m, until 9:00, all; defaults to 30m)",
    )
    async def rotation_cover_slash(
        self,
        interaction: discord.Interaction,
        *,
        when: str | None = None,
        duration: str | None = None,
    ) -> None:
        """Requests active cover or releases a future portion of the caller's shift."""
        await handle_slash_rotation_cover(
            bot=self.bot,
            interaction=interaction,
            when=when,
            duration=duration,
            runtime=self.runtime,
        )

    @app_commands.command(
        name="edit",
        description="(Leader/Admin) Edit this channel's rotation settings",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def edit_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Prompts ephemerally to open the pre-filled Edit Rotation modal."""
        await handle_slash_rotation_edit(
            interaction=interaction,
            runtime=self.runtime,
        )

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
            runtime=self.runtime,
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
        await handle_slash_rotation_delete(
            bot=self.bot,
            interaction=interaction,
            alias=alias,
            runtime=self.runtime,
        )

    @app_commands.command(
        name="start",
        description="(Leader/Admin) Start this channel's rotation and build its 24-hour schedule",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IN_BOUND_ROTATION),
    )
    async def start_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Starts this channel's rotation, consumes pre-start seeds, and posts the 24-hour schedule."""
        await handle_slash_rotation_start(
            bot=self.bot,
            interaction=interaction,
            runtime=self.runtime,
        )

    @app_commands.command(
        name="stop",
        description="(Leader/Admin) Stop this channel's running rotation",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION),
    )
    async def stop_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Stops this channel's running rotation and posts a public confirmation card."""
        await handle_slash_rotation_stop(
            bot=self.bot,
            interaction=interaction,
            runtime=self.runtime,
        )

    @app_commands.command(
        name="join",
        description="Join this channel's rotation roster",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def join_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Joins this channel's rotation roster after checking prerequisites."""
        await handle_slash_rotation_join(
            bot=self.bot,
            interaction=interaction,
            runtime=self.runtime,
        )

    @app_commands.command(
        name="leave",
        description="Leave this channel's rotation roster",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    async def leave_rotation_slash(self, interaction: discord.Interaction) -> None:
        """Removes you from this channel's rotation roster."""
        await handle_slash_rotation_leave(
            bot=self.bot,
            interaction=interaction,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_member_add(
            bot=self.bot,
            interaction=interaction,
            user=user,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_member_remove(
            bot=self.bot,
            interaction=interaction,
            user=user,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_team_add(
            interaction=interaction,
            name=name,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_team_rename(
            interaction=interaction,
            team=team,
            name=name,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_team_remove(
            bot=self.bot,
            interaction=interaction,
            team=team,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_slot_add(
            bot=self.bot,
            interaction=interaction,
            name=name,
            team=team,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_slot_rename(
            interaction=interaction,
            slot=slot,
            name=name,
            team=team,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_slot_remove(
            bot=self.bot,
            interaction=interaction,
            slot=slot,
            team=team,
            runtime=self.runtime,
        )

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
        await handle_slash_rotation_slot_priority(
            bot=self.bot,
            interaction=interaction,
            slot=slot,
            team=team,
        )

    @slot.command(
        name="assign",
        description="(Leader/Admin) Assign a player to a slot",
        extras=slash_defer_extras(SlashDeferPolicy.PUBLIC_IN_RUNNING_ROTATION),
    )
    @app_commands.describe(
        slot="Map slot to assign (or <team>:<slot>)",
        user="Roster member to assign to this slot",
        duration="Optional shift duration up to 18h (e.g. 30m, 2h, until 9:00; defaults to 30m)",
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
            runtime=self.runtime,
        )

    @slot.command(
        name="unassign",
        description="(Leader/Admin) Unassign a player from a slot",
        extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL),
    )
    @app_commands.describe(
        slot="Map slot to unassign (or <team>:<slot>)",
        when="Optional start time while running (e.g. now, in 2hrs, tomorrow 6pm; defaults to now)",
        duration="Optional duration span to unassign while running (e.g. 1h, 60m, until 9:00)",
        team="Optional team filter when multiple teams share a slot name",
    )
    @app_commands.autocomplete(slot=_autocomplete_bound_slots, team=_autocomplete_bound_teams)
    async def rotation_slot_unassign_slash(
        self,
        interaction: discord.Interaction,
        *,
        slot: str,
        when: str | None = None,
        duration: str | None = None,
        team: str | None = None,
    ) -> None:
        """Clears a stopped slot seed ephemerally or confirms unassigning a running slot."""
        await handle_slash_rotation_slot_unassign(
            bot=self.bot,
            interaction=interaction,
            slot=slot,
            when=when,
            duration=duration,
            team=team,
            runtime=self.runtime,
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
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Auto-stops a running rotation in O(1) memory when its bound guild channel is deleted."""
        await handle_rotation_v2_channel_or_thread_deleted(
            bot=self.bot,
            guild_id=getattr(getattr(channel, "guild", None), "id", None),
            channel_id=channel.id,
            reason=RotationStopReason.CHANNEL_DELETED,
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread) -> None:
        """Auto-stops a running rotation in O(1) memory when its bound cached thread is deleted."""
        await handle_rotation_v2_channel_or_thread_deleted(
            bot=self.bot,
            guild_id=getattr(getattr(thread, "guild", None), "id", None),
            channel_id=thread.id,
            reason=RotationStopReason.CHANNEL_DELETED,
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        """Auto-stops a running rotation when an uncached or archived bound thread is deleted."""
        # Cached thread deletes are already dispatched to `on_thread_delete`.
        if payload.thread is not None:
            return
        await handle_rotation_v2_channel_or_thread_deleted(
            bot=self.bot,
            guild_id=payload.guild_id,
            channel_id=payload.thread_id,
            reason=RotationStopReason.CHANNEL_DELETED,
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        """Auto-stops a running rotation when its bound thread becomes locked."""
        await handle_rotation_v2_thread_update(
            bot=self.bot,
            before=before,
            after=after,
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel,
    ) -> None:
        """Auto-stops a running rotation when the bot loses view or send permissions in its channel."""
        await handle_rotation_v2_channel_update(
            bot=self.bot,
            before=before,
            after=after,
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Notifies the rotation hook worker in O(1) memory when a member's blocked roles change."""
        await handle_rotation_v2_member_update(
            bot=self.bot,
            before=before,
            after=after,
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Cleans up departed members from guild rotations with zero DB work for non-rotation guilds."""
        await handle_rotation_v2_member_remove(
            bot=self.bot,
            member=member,
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        """Cleans up uncached departed members from guild rotations when on_member_remove does not fire."""
        # Cached member departures are already dispatched to `on_member_remove`.
        if isinstance(payload.user, discord.Member):
            return
        await handle_rotation_v2_raw_member_remove(
            bot=self.bot,
            payload=payload,
            runtime=self.runtime,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Tracks messages on sticky board channels in O(1) memory without DB queries."""
        handle_rotation_v2_message(
            bot=self.bot,
            message=message,
            runtime=self.runtime,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RotationCog(bot))
