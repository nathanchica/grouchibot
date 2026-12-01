from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Literal

import discord

from db import EmbedColor, set_admin_roles, set_embed_color, set_fame_emojis
from utils.interactions import send_ephemeral_notice
from views.common import authorize_caller_interaction, authorize_component_interaction, sanitize_db_error_message
from views.config.common import (
    CONFIG_SAVE_ERROR,
    MAX_ROLE_SELECT_VALUES,
    SELF_LOCKOUT_ERROR,
    build_reset_prompt_embed,
    would_lock_out_admin,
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
        auth = await authorize_component_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if auth is None:
            return
        resolved_db, _ = auth

        selected_value = self.values[0]
        try:
            updated_config = await set_embed_color(
                db=resolved_db,
                server_id=str(interaction.guild.id),
                embed_color=selected_value,
            )
        except Exception as err:
            logger.exception("Failed to save embed color for server %s", interaction.guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        view.sync_from_config(
            config=updated_config,
            guild=interaction.guild,
            note=f"Updated embed color to `{updated_config.embed_color.value}`.",
        )
        await interaction.response.edit_message(view=view)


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
        auth = await authorize_component_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if auth is None:
            return
        resolved_db, _ = auth

        proposed_role_ids = [
            str(role.id) for role in self.values if not role.is_default() and str(role.id) != str(interaction.guild.id)
        ]
        if would_lock_out_admin(user=interaction.user, proposed_role_ids=proposed_role_ids):
            await interaction.response.send_message(SELF_LOCKOUT_ERROR, ephemeral=True)
            return

        try:
            updated_config = await set_admin_roles(
                db=resolved_db,
                server_id=str(interaction.guild.id),
                role_ids=proposed_role_ids,
            )
        except Exception as err:
            logger.exception("Failed to save admin roles for server %s", interaction.guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        view.sync_from_config(
            config=updated_config,
            guild=interaction.guild,
            note="Updated admin roles.",
        )
        await interaction.response.edit_message(view=view)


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
        auth = await authorize_component_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if auth is None:
            return
        _, latest_config = auth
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
        auth = await authorize_component_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if auth is None:
            return
        resolved_db, latest_config = auth

        new_fame = None if field == "fame" else latest_config.fame_emoji_id
        new_defame = None if field == "defame" else latest_config.defame_emoji_id
        try:
            updated_config = await set_fame_emojis(
                db=resolved_db,
                server_id=str(interaction.guild.id),
                fame_emoji_id=new_fame,
                defame_emoji_id=new_defame,
            )
        except Exception as err:
            logger.exception("Failed to clear %s emoji for server %s", field, interaction.guild.id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=CONFIG_SAVE_ERROR),
            )
            return

        view.exit_emoji_picker(guild=interaction.guild, rebuild=False)
        view.sync_from_config(
            config=updated_config,
            guild=interaction.guild,
            note=f"Cleared the **{field}** reaction emoji.",
        )
        await interaction.response.edit_message(view=view)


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
        await interaction.response.edit_message(view=view)


class ResetAllButton(discord.ui.Button["ConfigEditView"]):
    """Button that opens an ephemeral confirmation prompt before resetting all settings."""

    def __init__(self) -> None:
        super().__init__(label="Reset All", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ConfigEditView | None = self.view
        if view is None:
            return
        auth = await authorize_component_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if auth is None:
            return
        resolved_db, latest_config = auth

        if would_lock_out_admin(user=interaction.user, proposed_role_ids=[]):
            await interaction.response.send_message(SELF_LOCKOUT_ERROR, ephemeral=True)
            return

        confirm_view = ConfigResetConfirmView(
            db=resolved_db,
            author_id=view.author_id,
            config=latest_config,
            guild=interaction.guild,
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
        await interaction.response.edit_message(view=view)
