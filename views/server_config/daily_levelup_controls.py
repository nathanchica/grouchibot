from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

import discord

from domain.daily_levelup.constants import (
    DAILY_LEVELUP_MAX_ALLOWED_ROLES,
    DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
    DEFAULT_DAILY_LEVELUP_MESSAGE,
)
from services.classicrank.daily_levelup_types import DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE
from services.server_config.common import ALLOWED_ANNOUNCEMENT_CHANNEL_TYPES
from services.server_config.daily_levelup import (
    get_server_daily_levelup_config,
    preview_daily_levelup_config,
    resolve_daily_levelup_show_streaks,
    update_daily_levelup_allowed_roles,
    update_daily_levelup_channel,
    update_daily_levelup_message,
    update_daily_levelup_show_streaks,
)
from services.server_config.errors import ServerConfigError
from utils.constants import SERVER_CONFIG_LOAD_ERROR
from utils.interactions import DeferredNoticeMode, send_deferred_ephemeral_notice, send_ephemeral_notice
from views.components import build_default_channel_values, build_default_role_values, edit_view_from_interaction
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    authorize_admin_server_config,
    authorize_caller_interaction,
    defer_and_authorize_admin_interaction,
    defer_and_authorize_admin_server_config,
)
from views.server_config.daily_levelup_formatting import (
    DAILY_LEVELUP_PREVIEW_ERROR,
    DAILY_LEVELUP_SAVE_ERROR,
    build_daily_levelup_reset_prompt_embed,
    format_daily_levelup_preview_header,
)
from views.server_config.formatting import SERVER_CONFIG_EDIT_TIMEOUT_SECONDS, format_server_config_error_message
from views.server_config.reset import DailyLevelupResetConfirmView

if TYPE_CHECKING:
    from views.server_config.daily_levelup_editor import DailyLevelupConfigEditView

logger = logging.getLogger(__name__)


class DailyLevelupChannelSelect(discord.ui.ChannelSelect["DailyLevelupConfigEditView"]):
    """Single-channel selector for choosing or clearing the daily level-up announcement channel."""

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
        view: DailyLevelupConfigEditView | None = self.view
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
            result = await update_daily_levelup_channel(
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
            logger.exception("Failed to save daily level-up channel for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=DAILY_LEVELUP_SAVE_ERROR),
            )
            return

        note = (
            "Cleared the daily level-up announcement channel."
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


class DailyLevelupRolesSelect(discord.ui.RoleSelect["DailyLevelupConfigEditView"]):
    """Multi-role picker for choosing up to 25 allowed roles for daily level-up announcements."""

    def __init__(self, *, role_ids: Sequence[int | str], guild: discord.Guild | None) -> None:
        super().__init__(
            placeholder="Select allowed roles (clear all to disable)...",
            min_values=0,
            max_values=DAILY_LEVELUP_MAX_ALLOWED_ROLES,
            default_values=build_default_role_values(
                role_ids=role_ids,
                guild=guild,
                limit=DAILY_LEVELUP_MAX_ALLOWED_ROLES,
            ),
        )

    def sync_selected(self, *, role_ids: Sequence[int | str], guild: discord.Guild | None) -> None:
        """Updates the role dropdown's default values to match `role_ids`."""
        self.default_values = build_default_role_values(
            role_ids=role_ids,
            guild=guild,
            limit=DAILY_LEVELUP_MAX_ALLOWED_ROLES,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: DailyLevelupConfigEditView | None = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        proposed_role_ids = [role.id for role in self.values]
        try:
            updated_config = await update_daily_levelup_allowed_roles(
                ctx=ctx,
                proposed_role_ids=proposed_role_ids,
            )
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to save daily level-up allowed roles for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=DAILY_LEVELUP_SAVE_ERROR),
            )
            return

        note = "Updated allowed roles." if updated_config.allowed_role_ids else "Cleared allowed roles."
        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=note,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class EditDailyLevelupMessageModal(discord.ui.Modal):
    """Modal for editing or clearing the daily level-up announcement message."""

    def __init__(
        self,
        *,
        editor_view: DailyLevelupConfigEditView,
        current_message: str | None,
        timeout: float = SERVER_CONFIG_EDIT_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(title="Edit Daily Level-Up Message", timeout=timeout)
        self.editor_view = editor_view
        self.message_input: discord.ui.TextInput[EditDailyLevelupMessageModal] = discord.ui.TextInput(
            label="Announcement Message",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
            default=current_message or "",
            placeholder=f"Leave blank for default: {DEFAULT_DAILY_LEVELUP_MESSAGE}",
        )
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=self.editor_view.author_id,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        ):
            return

        ctx = self.editor_view.sync_guild_context(interaction=interaction)
        try:
            updated_config = await update_daily_levelup_message(
                ctx=ctx,
                message=self.message_input.value,
            )
        except ServerConfigError as err:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
            return
        except Exception as err:
            logger.exception("Failed to save daily level-up message for server %s", ctx.guild_id)
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=DAILY_LEVELUP_SAVE_ERROR),
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
            return

        note = (
            "Updated daily level-up message."
            if updated_config.message is not None
            else "Cleared custom message (using default)."
        )
        self.editor_view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=note,
        )
        await edit_view_from_interaction(interaction=interaction, view=self.editor_view)


class EditDailyLevelupMessageButton(discord.ui.Button["DailyLevelupConfigEditView"]):
    """Section accessory button that opens a modal to edit or clear the announcement message."""

    def __init__(self) -> None:
        super().__init__(label="Edit Message", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: DailyLevelupConfigEditView | None = self.view
        if view is None:
            return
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
        # Read the current message from view state so send_modal responds well within Discord's 3-second ACK window.
        modal = EditDailyLevelupMessageModal(
            editor_view=view,
            current_message=view.config.message if view.config is not None else None,
        )
        await interaction.response.send_modal(modal)


class ToggleDailyLevelupStreaksButton(discord.ui.Button["DailyLevelupConfigEditView"]):
    """Section accessory button that toggles whether daily level-up cards display streaks."""

    def __init__(self, *, show_streaks: bool) -> None:
        super().__init__()
        self.sync_enabled(show_streaks=show_streaks)

    def sync_enabled(self, *, show_streaks: bool) -> None:
        """Updates the button label and style to offer the opposite streak state."""
        self.label = "Disable Streaks" if show_streaks else "Enable Streaks"
        self.style = discord.ButtonStyle.secondary if show_streaks else discord.ButtonStyle.primary

    async def callback(self, interaction: discord.Interaction) -> None:
        view: DailyLevelupConfigEditView | None = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        next_show_streaks = not resolve_daily_levelup_show_streaks(config=view.config)
        try:
            updated_config = await update_daily_levelup_show_streaks(
                ctx=ctx,
                show_streaks=next_show_streaks,
            )
        except Exception as err:
            logger.exception("Failed to save daily level-up streaks toggle for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=DAILY_LEVELUP_SAVE_ERROR),
            )
            return

        note = (
            "Enabled level-up streaks on daily announcements."
            if resolve_daily_levelup_show_streaks(config=updated_config)
            else "Disabled level-up streaks on daily announcements."
        )
        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=note,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class PreviewDailyLevelupButton(discord.ui.Button["DailyLevelupConfigEditView"]):
    """Button that renders an ephemeral admin-only daily level-up preview without recording a post."""

    def __init__(self) -> None:
        super().__init__(label="Preview", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: DailyLevelupConfigEditView | None = self.view
        if view is None:
            return
        # Phase 1: Defer ephemerally and verify admin permission before rendering card images.
        if (
            await defer_and_authorize_admin_server_config(
                interaction=interaction,
                author_id=view.author_id,
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            is None
        ):
            return

        # Phase 2: Build the read-only preview pages (live diff or labeled sample rows).
        ctx = view.sync_guild_context(interaction=interaction)
        try:
            preview = await preview_daily_levelup_config(
                ctx=ctx,
                member=interaction.user,
            )
        except Exception as err:
            logger.exception("Failed to render daily level-up preview for server %s", ctx.guild_id)
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=DAILY_LEVELUP_PREVIEW_ERROR),
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            return

        if preview is None or not preview.pages:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=DAILY_LEVELUP_PREVIEW_ERROR,
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            return

        # Phase 3: Replace the deferred thinking message with stacked embeds (up to 10 per message).
        header = format_daily_levelup_preview_header(preview=preview)
        first_batch = preview.pages[:DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE]
        await interaction.edit_original_response(
            content=header,
            embeds=[page.embed for page in first_batch],
            attachments=[page.file for page in first_batch],
            allowed_mentions=discord.AllowedMentions.none(),
        )
        for start in range(
            DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE,
            len(preview.pages),
            DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE,
        ):
            batch = preview.pages[start : start + DAILY_LEVELUP_MAX_EMBEDS_PER_MESSAGE]
            await interaction.followup.send(
                embeds=[page.embed for page in batch],
                files=[page.file for page in batch],
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class ResetDailyLevelupButton(discord.ui.Button["DailyLevelupConfigEditView"]):
    """Button that opens an ephemeral confirmation prompt to reset only daily level-up settings."""

    def __init__(self) -> None:
        super().__init__(label="Reset", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: DailyLevelupConfigEditView | None = self.view
        if view is None:
            return
        # Phase 1: Defer ephemerally so loading the latest config never misses Discord's 3-second ACK window.
        latest_server_config = await defer_and_authorize_admin_server_config(
            interaction=interaction,
            author_id=view.author_id,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        if latest_server_config is None:
            return
        if view.message is None and interaction.message is not None:
            view.message = interaction.message

        # Phase 2: Load current daily level-up settings for the confirmation diff summary.
        ctx = view.sync_guild_context(interaction=interaction)
        try:
            latest_daily_config = await get_server_daily_levelup_config(ctx=ctx)
        except Exception as err:
            logger.exception("Failed to load daily level-up config for reset prompt in server %s", ctx.guild_id)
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
        confirm_view = DailyLevelupResetConfirmView(
            view_ctx=view.view_ctx,
            on_confirmed=view.handle_reset_confirmed,
        )
        confirm_view.message = await interaction.edit_original_response(
            embed=build_daily_levelup_reset_prompt_embed(
                config=latest_daily_config,
                guild=interaction.guild,
                embed_color=latest_server_config.embed_color.hex_value,
            ),
            view=confirm_view,
        )


class DoneDailyLevelupEditingButton(discord.ui.Button["DailyLevelupConfigEditView"]):
    """Button that closes the daily level-up editor panel and disables its controls."""

    def __init__(self) -> None:
        super().__init__(label="Done", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: DailyLevelupConfigEditView | None = self.view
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
            guild=interaction.guild,
            title="Daily Level-Up Configuration (Closed)",
            note="Finished editing daily level-up settings.",
            include_hint=False,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)
