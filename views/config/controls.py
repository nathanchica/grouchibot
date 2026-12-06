from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

import discord

from db.constants import EmbedColor
from services.config.actions import (
    clear_fame_emoji,
    update_admin_roles,
    update_blocked_roles,
    update_embed_color,
    update_party_divider_role,
)
from services.config.common import (
    ensure_not_self_lockout,
    extract_blocked_role_ids,
    extract_custom_admin_role_ids,
)
from services.config.errors import ConfigError
from utils.interactions import send_ephemeral_notice
from views.common import (
    authorize_admin_config,
    authorize_admin_interaction,
    authorize_caller_interaction,
    sanitize_db_error_message,
)
from views.config.formatting import (
    CONFIG_SAVE_ERROR,
    MAX_ROLE_SELECT_VALUES,
    build_reset_prompt_embed,
    format_config_error_message,
)
from views.config.reset import ConfigResetConfirmView

if TYPE_CHECKING:
    from views.config.editor import ConfigEditView

logger = logging.getLogger(__name__)


def _build_default_role_values(
    *,
    role_ids: Sequence[str],
    guild: discord.Guild | None,
) -> list[discord.SelectDefaultValue]:
    defaults: list[discord.SelectDefaultValue] = []
    for role_id in role_ids:
        if not role_id.isdigit():
            continue
        numeric_id = int(role_id)
        if guild is not None and guild.get_role(numeric_id) is None:
            continue
        defaults.append(discord.SelectDefaultValue(id=numeric_id, type=discord.SelectDefaultValueType.role))
        if len(defaults) >= MAX_ROLE_SELECT_VALUES:
            break
    return defaults


class EmbedColorSelect(discord.ui.Select["ConfigEditView"]):
    """Dropdown for picking the server's preset embed color."""

    def __init__(self, *, selected_color: EmbedColor) -> None:
        options = [
            discord.SelectOption(
                label=color.value.capitalize(),
                value=color.value,
                description=f"#{color.hex_value:06X}",
                default=(color == selected_color),
            )
            for color in EmbedColor
        ]
        super().__init__(
            placeholder="Choose embed color...",
            min_values=1,
            max_values=1,
            options=options,
        )

    def sync_selected(self, *, selected_color: EmbedColor) -> None:
        for option in self.options:
            option.default = option.value == selected_color.value

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        selected_value = self.values[0]
        try:
            updated_config = await update_embed_color(
                ctx=ctx,
                embed_color=selected_value,
            )
        except Exception as err:
            logger.exception("Failed to save embed color for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=f"Updated embed color to `{updated_config.embed_color.value}`.",
        )
        await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class AdminRolesSelect(discord.ui.RoleSelect["ConfigEditView"]):
    """Multi-role picker for configuring custom bot admin roles without pinging."""

    def __init__(self, *, role_ids: Sequence[str], guild: discord.Guild | None) -> None:
        super().__init__(
            placeholder="Select admin roles (clear all for default perms)...",
            min_values=0,
            max_values=MAX_ROLE_SELECT_VALUES,
            default_values=_build_default_role_values(role_ids=role_ids, guild=guild),
        )

    def sync_selected(self, *, role_ids: Sequence[str], guild: discord.Guild | None) -> None:
        self.default_values = _build_default_role_values(role_ids=role_ids, guild=guild)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        proposed_role_ids = extract_custom_admin_role_ids(
            roles=self.values,
            guild_id=ctx.guild_id,
        )
        try:
            updated_config = await update_admin_roles(
                ctx=ctx,
                actor=interaction.user,
                proposed_role_ids=proposed_role_ids,
            )
        except ConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to save admin roles for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note="Updated admin roles.",
        )
        await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class BlockedRolesSelect(discord.ui.RoleSelect["ConfigEditView"]):
    """Multi-role picker for configuring server blocked roles without pinging."""

    def __init__(self, *, role_ids: Sequence[str], guild: discord.Guild | None) -> None:
        super().__init__(
            placeholder="Select blocked roles (clear all to unblock)...",
            min_values=0,
            max_values=MAX_ROLE_SELECT_VALUES,
            default_values=_build_default_role_values(role_ids=role_ids, guild=guild),
        )

    def sync_selected(self, *, role_ids: Sequence[str], guild: discord.Guild | None) -> None:
        self.default_values = _build_default_role_values(role_ids=role_ids, guild=guild)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            proposed_role_ids = extract_blocked_role_ids(
                roles=self.values,
                guild_id=ctx.guild_id,
            )
            updated_config = await update_blocked_roles(
                ctx=ctx,
                actor=interaction.user,
                proposed_role_ids=proposed_role_ids,
            )
        except ConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to save blocked roles for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        note = "Updated blocked roles." if updated_config.blocked_role_ids else "Cleared blocked roles."
        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=note,
        )
        await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class PartyDividerRoleSelect(discord.ui.RoleSelect["ConfigEditView"]):
    """Single-role picker for configuring the divider role under which party roles are placed."""

    def __init__(self, *, role_id: str | None, guild: discord.Guild | None) -> None:
        super().__init__(
            placeholder="Select party divider role (clear to unset)...",
            min_values=0,
            max_values=1,
            default_values=_build_default_role_values(role_ids=[role_id] if role_id else [], guild=guild),
        )

    def sync_selected(self, *, role_id: str | None, guild: discord.Guild | None) -> None:
        self.default_values = _build_default_role_values(role_ids=[role_id] if role_id else [], guild=guild)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        selected_role = self.values[0] if self.values else None
        try:
            updated_config = await update_party_divider_role(
                ctx=ctx,
                role=selected_role,
            )
        except ConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to save party divider role for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        note = (
            "Updated party divider role."
            if updated_config.party_divider_role_id is not None
            else "Cleared party divider role."
        )
        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=note,
        )
        await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class PickEmojiButton(discord.ui.Button["ConfigEditView"]):
    """Section accessory button that enters reaction-picker mode for fame or defame emoji."""

    def __init__(self, *, field: Literal["fame", "defame"]) -> None:
        label = "Edit Fame Emoji" if field == "fame" else "Edit Defame Emoji"
        super().__init__(label=label, style=discord.ButtonStyle.primary)
        self.field: Literal["fame", "defame"] = field

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        latest_config = await authorize_admin_config(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if latest_config is None:
            return
        if view.message is None and interaction.message is not None:
            view.message = interaction.message
        view.sync_from_config(config=latest_config, guild=interaction.guild, rebuild=False)
        await view.enter_emoji_picker(field=self.field, interaction=interaction)


class ClearPendingEmojiButton(discord.ui.Button["ConfigEditView"]):
    """Button shown during emoji picking to unset the currently edited emoji field."""

    def __init__(self) -> None:
        super().__init__(label="Clear Emoji", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        field = view.pending_emoji_field
        if field is None:
            return
        latest_config = await authorize_admin_config(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if latest_config is None:
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            updated_config = await clear_fame_emoji(
                ctx=ctx,
                config=latest_config,
                field=field,
            )
        except ConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to clear %s fame emoji for server %s", field, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        view.exit_emoji_picker(guild=ctx.guild, rebuild=False)
        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=f"Cleared the **{field}** reaction emoji.",
        )
        await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class CancelPendingEmojiButton(discord.ui.Button["ConfigEditView"]):
    """Button shown during emoji picking to abort waiting and restore the main editor."""

    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        ):
            return

        view.exit_emoji_picker(guild=interaction.guild, note="Cancelled emoji selection.")
        await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class ResetAllButton(discord.ui.Button["ConfigEditView"]):
    """Button that opens an ephemeral confirmation prompt before resetting all settings."""

    def __init__(self) -> None:
        super().__init__(label="Reset All", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        latest_config = await authorize_admin_config(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if latest_config is None:
            return

        try:
            ensure_not_self_lockout(user=interaction.user, proposed_role_ids=[])
        except ConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_config_error_message(error=err),
            )
            return

        view.view_ctx = view.view_ctx.with_interaction(interaction=interaction)
        confirm_view = ConfigResetConfirmView(
            view_ctx=replace(
                view.view_ctx,
                embed_color=latest_config.embed_color.hex_value,
            ),
            config=latest_config,
            on_confirmed=view.handle_reset_confirmed,
        )
        await interaction.response.send_message(
            embed=build_reset_prompt_embed(config=latest_config, guild=interaction.guild),
            view=confirm_view,
            ephemeral=True,
        )
        try:
            confirm_view.message = await interaction.original_response()
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not fetch ephemeral reset confirmation response in server %s", interaction.guild.id)


class DoneEditingButton(discord.ui.Button["ConfigEditView"]):
    """Button that closes the editor panel and disables its controls."""

    def __init__(self) -> None:
        super().__init__(label="Done", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        ):
            return

        if view.is_picking_emoji:
            view.exit_emoji_picker(guild=interaction.guild, rebuild=False)
        view.disable_all()
        view.stop()
        view.render_editor_layout(
            guild=interaction.guild,
            title="Server Configuration (Closed)",
            note="Finished editing server configuration.",
            include_hint=False,
        )
        await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())
