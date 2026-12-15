from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

import discord

from data.server_config.constants import EmbedColor
from services.server_config.actions import (
    clear_fame_emoji,
    update_admin_roles,
    update_blocked_roles,
    update_embed_color,
    update_party_divider_role,
)
from services.server_config.common import (
    ensure_not_self_lockout,
    extract_blocked_role_ids,
    extract_custom_admin_role_ids,
)
from services.server_config.errors import ServerConfigError
from utils.interactions import send_ephemeral_notice
from views.common import (
    authorize_admin_server_config,
    authorize_caller_interaction,
    defer_and_authorize_admin_interaction,
    defer_and_authorize_admin_server_config,
    edit_view_from_interaction,
    sanitize_db_error_message,
)
from views.server_config.formatting import (
    MAX_ROLE_SELECT_VALUES,
    SERVER_CONFIG_SAVE_ERROR,
    build_server_config_reset_prompt_embed,
    format_server_config_error_message,
)
from views.server_config.reset import ServerConfigResetConfirmView

if TYPE_CHECKING:
    from views.server_config.editor import ServerConfigEditView

logger = logging.getLogger(__name__)


def _build_default_role_values(
    *,
    role_ids: Sequence[int | str],
    guild: discord.Guild | None,
) -> list[discord.SelectDefaultValue]:
    defaults: list[discord.SelectDefaultValue] = []
    for role_id in role_ids:
        if isinstance(role_id, int):
            numeric_id = role_id
        elif isinstance(role_id, str) and role_id.isdigit():
            numeric_id = int(role_id)
        else:
            continue
        if guild is not None and guild.get_role(numeric_id) is None:
            continue
        defaults.append(discord.SelectDefaultValue(id=numeric_id, type=discord.SelectDefaultValueType.role))
        if len(defaults) >= MAX_ROLE_SELECT_VALUES:
            break
    return defaults


class EmbedColorSelect(discord.ui.Select["ServerConfigEditView"]):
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
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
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
                message=sanitize_db_error_message(err=err, fallback=SERVER_CONFIG_SAVE_ERROR),
            )
            return

        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=f"Updated embed color to `{updated_config.embed_color.value}`.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class AdminRolesSelect(discord.ui.RoleSelect["ServerConfigEditView"]):
    """Multi-role picker for configuring custom bot admin roles without pinging."""

    def __init__(self, *, role_ids: Sequence[int | str], guild: discord.Guild | None) -> None:
        super().__init__(
            placeholder="Select admin roles (clear all for default perms)...",
            min_values=0,
            max_values=MAX_ROLE_SELECT_VALUES,
            default_values=_build_default_role_values(role_ids=role_ids, guild=guild),
        )

    def sync_selected(self, *, role_ids: Sequence[int | str], guild: discord.Guild | None) -> None:
        self.default_values = _build_default_role_values(role_ids=role_ids, guild=guild)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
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
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to save admin roles for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=SERVER_CONFIG_SAVE_ERROR),
            )
            return

        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note="Updated admin roles.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class BlockedRolesSelect(discord.ui.RoleSelect["ServerConfigEditView"]):
    """Multi-role picker for configuring server blocked roles without pinging."""

    def __init__(self, *, role_ids: Sequence[int | str], guild: discord.Guild | None) -> None:
        super().__init__(
            placeholder="Select blocked roles (clear all to unblock)...",
            min_values=0,
            max_values=MAX_ROLE_SELECT_VALUES,
            default_values=_build_default_role_values(role_ids=role_ids, guild=guild),
        )

    def sync_selected(self, *, role_ids: Sequence[int | str], guild: discord.Guild | None) -> None:
        self.default_values = _build_default_role_values(role_ids=role_ids, guild=guild)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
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
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to save blocked roles for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=SERVER_CONFIG_SAVE_ERROR),
            )
            return

        note = "Updated blocked roles." if updated_config.blocked_role_ids else "Cleared blocked roles."
        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=note,
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class PartyDividerRoleSelect(discord.ui.RoleSelect["ServerConfigEditView"]):
    """Single-role picker for configuring the divider role under which party roles are placed."""

    def __init__(self, *, role_id: int | str | None, guild: discord.Guild | None) -> None:
        super().__init__(
            placeholder="Select party divider role (clear to unset)...",
            min_values=0,
            max_values=1,
            default_values=_build_default_role_values(role_ids=[role_id] if role_id else [], guild=guild),
        )

    def sync_selected(self, *, role_id: int | str | None, guild: discord.Guild | None) -> None:
        self.default_values = _build_default_role_values(role_ids=[role_id] if role_id else [], guild=guild)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        if not await defer_and_authorize_admin_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        selected_role = self.values[0] if self.values else None
        try:
            updated_config = await update_party_divider_role(
                ctx=ctx,
                role=selected_role,
            )
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to save party divider role for server %s", ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=SERVER_CONFIG_SAVE_ERROR),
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
        await edit_view_from_interaction(interaction=interaction, view=view)


class PickEmojiButton(discord.ui.Button["ServerConfigEditView"]):
    """Section accessory button that enters reaction-picker mode for fame or defame emoji."""

    def __init__(self, *, field: Literal["fame", "defame"]) -> None:
        label = "Edit Fame Emoji" if field == "fame" else "Edit Defame Emoji"
        super().__init__(label=label, style=discord.ButtonStyle.primary)
        self.field: Literal["fame", "defame"] = field

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        latest_config = await authorize_admin_server_config(
            interaction=interaction,
            author_id=view.author_id,
        )
        if latest_config is None:
            return
        if view.message is None and interaction.message is not None:
            view.message = interaction.message
        view.sync_from_config(config=latest_config, guild=interaction.guild, rebuild=False)
        await view.enter_emoji_picker(field=self.field, interaction=interaction)


class ClearPendingEmojiButton(discord.ui.Button["ServerConfigEditView"]):
    """Button shown during emoji picking to unset the currently edited emoji field."""

    def __init__(self) -> None:
        super().__init__(label="Clear Emoji", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        field = view.pending_emoji_field
        if field is None:
            return
        latest_config = await defer_and_authorize_admin_server_config(
            interaction=interaction,
            author_id=view.author_id,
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
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to clear %s fame emoji for server %s", field, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=SERVER_CONFIG_SAVE_ERROR),
            )
            return

        view.exit_emoji_picker(guild=ctx.guild, rebuild=False)
        view.sync_from_config(
            config=updated_config,
            guild=ctx.guild,
            note=f"Cleared the **{field}** reaction emoji.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class CancelPendingEmojiButton(discord.ui.Button["ServerConfigEditView"]):
    """Button shown during emoji picking to abort waiting and restore the main editor."""

    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
        ):
            return

        view.exit_emoji_picker(guild=interaction.guild, note="Cancelled emoji selection.")
        await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class ResetAllButton(discord.ui.Button["ServerConfigEditView"]):
    """Button that opens an ephemeral confirmation prompt before resetting all settings."""

    def __init__(self) -> None:
        super().__init__(label="Reset All", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        latest_config = await authorize_admin_server_config(
            interaction=interaction,
            author_id=view.author_id,
        )
        if latest_config is None:
            return

        try:
            ensure_not_self_lockout(user=interaction.user, proposed_role_ids=[])
        except ServerConfigError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_server_config_error_message(error=err),
            )
            return

        view.view_ctx = view.view_ctx.with_interaction(interaction=interaction)
        confirm_view = ServerConfigResetConfirmView(
            view_ctx=replace(
                view.view_ctx,
                embed_color=latest_config.embed_color.hex_value,
            ),
            config=latest_config,
            on_confirmed=view.handle_reset_confirmed,
        )
        await interaction.response.send_message(
            embed=build_server_config_reset_prompt_embed(config=latest_config, guild=interaction.guild),
            view=confirm_view,
            ephemeral=True,
        )
        try:
            confirm_view.message = await interaction.original_response()
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not fetch ephemeral reset confirmation response in server %s", interaction.guild.id)


class DoneEditingButton(discord.ui.Button["ServerConfigEditView"]):
    """Button that closes the editor panel and disables its controls."""

    def __init__(self) -> None:
        super().__init__(label="Done", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ServerConfigEditView | None = self.view
        if view is None:
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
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
