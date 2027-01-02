from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, assert_never

import discord

from domain.classicrank.constants import CLASSICRANK_GUILD_NAME_MAX_LENGTH
from domain.classicrank.models import ClassicRankGuild
from domain.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from domain.guild_roster_watch.models import (
    FoundWatchedGuildRegistration,
    NotFoundWatchedGuildRegistration,
    UnavailableWatchedGuildRegistration,
)
from services.server_config.common import ALLOWED_ANNOUNCEMENT_CHANNEL_TYPES
from services.server_config.errors import ServerConfigError
from services.server_config.guild_roster_watch import (
    RegisterWatchedGuildResult,
    confirm_register_watched_guild,
    get_server_guild_roster_watch_config,
    is_guild_roster_watch_enabled,
    prepare_register_watched_guild,
    remove_watched_guild,
    update_guild_roster_watch_channel,
)
from utils.constants import SERVER_CONFIG_LOAD_ERROR
from utils.discord_text import escape_discord_text
from utils.interactions import DeferredNoticeMode, send_deferred_ephemeral_notice, send_ephemeral_notice
from views.components import build_default_channel_values, edit_view_from_interaction
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    authorize_admin_server_config,
    authorize_caller_interaction,
    defer_and_authorize_admin_interaction,
    defer_and_authorize_admin_server_config,
)
from views.server_config.formatting import SERVER_CONFIG_EDIT_TIMEOUT_SECONDS, format_server_config_error_message
from views.server_config.guild_roster_watch_formatting import (
    GUILD_ROSTER_WATCH_CONFIRM_TIMEOUT_SECONDS,
    GUILD_ROSTER_WATCH_LOOKUP_ERROR,
    GUILD_ROSTER_WATCH_SAVE_ERROR,
    build_guild_register_confirm_embed,
    build_guild_register_confirmed_embed,
    build_guild_roster_watch_reset_prompt_embed,
    format_watched_guild_not_found_message,
    format_watched_guild_unavailable_message,
)
from views.server_config.reset import GuildRosterWatchResetConfirmView

if TYPE_CHECKING:
    from views.server_config.guild_roster_watch_editor import GuildRosterWatchConfigEditView

logger = logging.getLogger(__name__)


class _ConfirmRegisterGuildButton(discord.ui.Button["GuildRegisterConfirmView"]):
    """Primary button that persists a verified guild and its initial baseline roster."""

    def __init__(self) -> None:
        super().__init__(label="Register", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            result = await confirm_register_watched_guild(
                ctx=ctx,
                guild=view.target_guild,
            )
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Failed to register watched guild %r for server %s",
                view.target_guild.name,
                ctx.guild_id,
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GUILD_ROSTER_WATCH_SAVE_ERROR),
            )
            return

        view.disable_all()
        view.stop()
        confirmed_embed = build_guild_register_confirmed_embed(
            guild=view.target_guild,
            fetched_at=view.fetched_at,
            embed_color=view.embed_color,
        )
        if interaction.response.is_done() is True:
            await interaction.edit_original_response(
                embed=confirmed_embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.edit_message(
                embed=confirmed_embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        if view.on_confirmed is not None:
            await view.on_confirmed(result)


class _CancelRegisterGuildButton(discord.ui.Button["GuildRegisterConfirmView"]):
    """Secondary button that cancels guild registration without saving anything."""

    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        view.disable_all()
        view.stop()
        cancelled_embed = discord.Embed(
            title="Registration Cancelled",
            description="No changes were made to your watched guilds.",
            color=view.embed_color,
        )
        await interaction.response.edit_message(
            embed=cancelled_embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GuildRegisterConfirmView(ViewContextMixin, discord.ui.View):
    """Ephemeral Register/Cancel confirmation card for adding a verified Windia guild."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        target_guild: ClassicRankGuild,
        fetched_at: datetime,
        on_confirmed: Callable[[RegisterWatchedGuildResult], Awaitable[None]] | None = None,
        timeout: float = GUILD_ROSTER_WATCH_CONFIRM_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        # Stored as `target_guild` so it does not shadow ViewContextMixin.guild (discord.Guild).
        self.target_guild = target_guild
        self.fetched_at = fetched_at
        self.on_confirmed = on_confirmed
        self.message: discord.Message | None = None
        self.register_button = _ConfirmRegisterGuildButton()
        self.cancel_button = _CancelRegisterGuildButton()
        self.add_item(self.register_button)
        self.add_item(self.cancel_button)

    def disable_all(self) -> None:
        """Disables both registration confirmation buttons."""
        self.register_button.disabled = True
        self.cancel_button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message is None:
            return
        timeout_embed = discord.Embed(
            title="Registration Timed Out",
            description="Guild registration confirmation timed out. No changes were made.",
            color=self.embed_color,
        )
        try:
            await self.message.edit(
                embed=timeout_embed,
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.NotFound, discord.HTTPException):
            logger.debug(
                "Could not edit timed-out guild registration confirmation message %s",
                getattr(self.message, "id", None),
            )


class RegisterWatchedGuildModal(discord.ui.Modal):
    """Single-field modal for looking up a Windia MapleStory guild on ClassicRank."""

    def __init__(
        self,
        *,
        editor_view: GuildRosterWatchConfigEditView,
        timeout: float = SERVER_CONFIG_EDIT_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(title="Register Windia Guild", timeout=timeout)
        self.editor_view = editor_view
        self.guild_name_input: discord.ui.TextInput[RegisterWatchedGuildModal] = discord.ui.TextInput(
            label="Windia Guild Name",
            style=discord.TextStyle.short,
            required=True,
            max_length=CLASSICRANK_GUILD_NAME_MAX_LENGTH,
            placeholder="Enter exact in-game guild name (e.g. ChaneI)",
        )
        self.add_item(self.guild_name_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # Phase 1: Defer ephemerally and re-verify admin access before making an external ClassicRank lookup.
        latest_server_config = await defer_and_authorize_admin_server_config(
            interaction=interaction,
            author_id=self.editor_view.author_id,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        if latest_server_config is None:
            return

        self.editor_view.view_ctx = replace(
            self.editor_view.view_ctx,
            guild=interaction.guild,
            embed_color=latest_server_config.embed_color.hex_value,
        )
        ctx = self.editor_view.sync_guild_context(interaction=interaction)

        # Phase 2: Validate eligibility and look up the guild on ClassicRank.
        try:
            result = await prepare_register_watched_guild(
                ctx=ctx,
                raw_name=self.guild_name_input.value,
            )
        except ServerConfigError as err:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            return
        except Exception as err:
            logger.exception("Failed to prepare watched guild registration for server %s", ctx.guild_id)
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GUILD_ROSTER_WATCH_LOOKUP_ERROR),
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            return

        # Phase 3: Show confirmation card on match, or close-match / unavailable feedback otherwise.
        match result:
            case FoundWatchedGuildRegistration():
                confirm_view = GuildRegisterConfirmView(
                    view_ctx=self.editor_view.view_ctx,
                    target_guild=result.guild,
                    fetched_at=result.fetched_at,
                    on_confirmed=self.editor_view.handle_guild_registered,
                )
                confirm_view.message = await interaction.edit_original_response(
                    embed=build_guild_register_confirm_embed(
                        guild=result.guild,
                        fetched_at=result.fetched_at,
                        embed_color=self.editor_view.embed_color,
                    ),
                    view=confirm_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            case NotFoundWatchedGuildRegistration():
                await send_deferred_ephemeral_notice(
                    interaction=interaction,
                    message=format_watched_guild_not_found_message(result=result),
                    deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
                )
            case UnavailableWatchedGuildRegistration():
                await send_deferred_ephemeral_notice(
                    interaction=interaction,
                    message=format_watched_guild_unavailable_message(result=result),
                    deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
                )
            case _:
                assert_never(result)


class GuildRosterWatchChannelSelect(discord.ui.ChannelSelect["GuildRosterWatchConfigEditView"]):
    """Single-channel selector for choosing or clearing the guild roster watch announcement channel."""

    def __init__(self, *, channel_id: int | None) -> None:
        super().__init__(
            channel_types=list(ALLOWED_ANNOUNCEMENT_CHANNEL_TYPES),
            placeholder="Select announcement channel (clear to unset)...",
            min_values=0,
            max_values=1,
            default_values=build_default_channel_values(channel_id=channel_id),
        )

    def sync_selected(self, *, channel_id: int | None) -> None:
        """Updates the channel dropdown's default value to match `channel_id`."""
        self.default_values = build_default_channel_values(channel_id=channel_id)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: GuildRosterWatchConfigEditView | None = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        selected_channel = self.values[0] if self.values else None
        try:
            result = await update_guild_roster_watch_channel(
                ctx=ctx,
                channel=selected_channel,
            )
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to save guild roster watch channel for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GUILD_ROSTER_WATCH_SAVE_ERROR),
            )
            return

        note = (
            "Cleared the guild roster watch announcement channel."
            if result.config.channel_id is None
            else f"Updated announcement channel to <#{result.config.channel_id}>."
        )
        view.sync_from_config(
            config=result.config,
            guild=ctx.guild,
            missing_permissions=result.missing_permissions,
            note=note,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class RemoveWatchedGuildButton(discord.ui.Button["GuildRosterWatchConfigEditView"]):
    """Per-row button that immediately removes a watched guild without an extra confirmation prompt."""

    def __init__(self, *, guild_name: str, disabled: bool = False) -> None:
        super().__init__(label="Remove", style=discord.ButtonStyle.danger, disabled=disabled)
        self.guild_name = guild_name

    async def callback(self, interaction: discord.Interaction) -> None:
        view: GuildRosterWatchConfigEditView | None = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            result = await remove_watched_guild(
                ctx=ctx,
                guild_name=self.guild_name,
            )
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Failed to remove watched guild %r for server %s",
                self.guild_name,
                ctx.guild_id,
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GUILD_ROSTER_WATCH_SAVE_ERROR),
            )
            return

        removed_name = result.removed_guild.guild_name if result.removed_guild is not None else self.guild_name
        safe_name = escape_discord_text(text=removed_name)
        note = (
            f"Removed **{safe_name}** from watched guilds."
            if result.was_removed
            else f"**{safe_name}** was already removed."
        )
        view.sync_from_config(
            config=result.config,
            guild=ctx.guild,
            note=note,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class RegisterWatchedGuildButton(discord.ui.Button["GuildRosterWatchConfigEditView"]):
    """Button that opens the guild registration modal without an extra database query."""

    def __init__(self, *, disabled: bool = False) -> None:
        super().__init__(label="Register Guild", style=discord.ButtonStyle.primary, disabled=disabled)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: GuildRosterWatchConfigEditView | None = self.view
        if view is None:
            return
        # Authorize without deferring so interaction.response.send_modal responds inside Discord's 3-second ACK window.
        latest_server_config = await authorize_admin_server_config(
            interaction=interaction,
            author_id=view.author_id,
        )
        if latest_server_config is None:
            return
        if view.message is None and interaction.message is not None:
            view.message = interaction.message
        view.view_ctx = replace(
            view.view_ctx,
            guild=interaction.guild,
            embed_color=latest_server_config.embed_color.hex_value,
        )

        if not is_guild_roster_watch_enabled():
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=ServerConfigError.guild_roster_watch_disabled()),
            )
            return

        current_guilds = view.config.guilds if view.config is not None else ()
        if len(current_guilds) >= GUILD_ROSTER_WATCH_MAX_GUILDS:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(
                    error=ServerConfigError.guild_roster_watch_too_many_guilds(max_guilds=GUILD_ROSTER_WATCH_MAX_GUILDS)
                ),
            )
            return

        await interaction.response.send_modal(RegisterWatchedGuildModal(editor_view=view))


class ResetGuildRosterWatchButton(discord.ui.Button["GuildRosterWatchConfigEditView"]):
    """Button that opens an ephemeral confirmation prompt to reset only guild roster watch settings."""

    def __init__(self) -> None:
        super().__init__(label="Reset", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: GuildRosterWatchConfigEditView | None = self.view
        if view is None:
            return
        # Phase 1: Defer ephemerally and verify admin permission before loading the latest watch config.
        latest_server_config = await defer_and_authorize_admin_server_config(
            interaction=interaction,
            author_id=view.author_id,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        if latest_server_config is None:
            return
        if not is_guild_roster_watch_enabled():
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=ServerConfigError.guild_roster_watch_disabled()),
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            return
        if view.message is None and interaction.message is not None:
            view.message = interaction.message

        # Phase 2: Load current guild roster watch settings for the confirmation summary.
        ctx = view.sync_guild_context(interaction=interaction)
        try:
            latest_watch_config = await get_server_guild_roster_watch_config(ctx=ctx)
        except Exception as err:
            logger.exception("Failed to load guild roster watch config for reset prompt in server %s", ctx.guild_id)
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=SERVER_CONFIG_LOAD_ERROR),
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            return

        # Phase 3: Sync embed theming and replace the thinking placeholder with the confirmation prompt.
        view.view_ctx = replace(
            view.view_ctx,
            guild=interaction.guild,
            embed_color=latest_server_config.embed_color.hex_value,
        )
        confirm_view = GuildRosterWatchResetConfirmView(
            view_ctx=view.view_ctx,
            on_confirmed=view.handle_reset_confirmed,
        )
        confirm_view.message = await interaction.edit_original_response(
            embed=build_guild_roster_watch_reset_prompt_embed(
                config=latest_watch_config,
                embed_color=latest_server_config.embed_color.hex_value,
            ),
            view=confirm_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class DoneGuildRosterWatchEditingButton(discord.ui.Button["GuildRosterWatchConfigEditView"]):
    """Button that closes the guild roster watch editor panel and disables its controls."""

    def __init__(self) -> None:
        super().__init__(label="Done", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: GuildRosterWatchConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        view.disable_all()
        view.stop()
        view.render_editor_layout(
            title="Guild Roster Watch Configuration (Closed)",
            note="Finished editing guild roster watch settings.",
            include_hint=False,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)
