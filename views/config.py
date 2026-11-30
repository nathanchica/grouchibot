import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Final, Literal

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db import (
    EmbedColor,
    ServerConfig,
    get_server_config,
    set_admin_roles,
    set_embed_color,
    set_fame_emojis,
    upsert_server_config,
)
from db.models import validate_fame_emoji_ids
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    CONFIG_LOAD_ERROR,
    DB_UNAVAILABLE_ERROR,
    GUILD_ONLY_ERROR,
)
from utils.emoji import extract_reaction_emoji, normalize_emoji
from utils.perms import is_server_admin

logger = logging.getLogger(__name__)

CONFIG_EDIT_TIMEOUT_SECONDS: Final[int] = 300
CONFIG_RESET_TIMEOUT_SECONDS: Final[int] = 60
EMOJI_REACTION_TIMEOUT_SECONDS: Final[int] = 60
MAX_ROLE_SELECT_VALUES: Final[int] = 25

SELF_LOCKOUT_ERROR: Final[str] = (
    "Cannot apply this change because it would remove your own admin access "
    "(you would no longer hold a configured admin role or have Moderate Members / Administrator permission)."
)
CALLER_ONLY_CONTROL_ERROR: Final[str] = "Only the admin who ran this command can use these controls."
CONFIG_SAVE_ERROR: Final[str] = "Failed to save server configuration. Please try again later."


def would_lock_out_admin(
    *,
    user: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> bool:
    """Returns True if applying `proposed_role_ids` would revoke the caller's own admin access."""
    return not is_server_admin(user=user, admin_role_ids=proposed_role_ids)


def format_emoji_display(*, emoji_value: str | None, guild: discord.Guild | None) -> str:
    """Formats a stored Unicode emoji or custom emoji ID for display in config embeds."""
    if emoji_value is None:
        return "Not set"
    if emoji_value.isdigit():
        emoji = guild.get_emoji(int(emoji_value)) if guild is not None else None
        if emoji is not None:
            return f"{emoji} (`:{emoji.name}:`)"
        return f"Custom emoji (`{emoji_value}`) — unavailable in this server"
    return emoji_value


def format_admin_roles_display(*, role_ids: Sequence[str], guild: discord.Guild | None) -> str:
    """Formats configured admin role IDs for display in config embeds."""
    if not role_ids:
        return "None *(defaults to Moderate Members / Administrator)*"
    formatted: list[str] = []
    for role_id in role_ids:
        if guild is not None and role_id.isdigit() and guild.get_role(int(role_id)) is None:
            formatted.append(f"Deleted role (`{role_id}`)")
        else:
            formatted.append(f"<@&{role_id}>")
    return ", ".join(formatted)


def validate_emoji_input(
    *,
    raw: str | None,
    guild: discord.Guild | None,
    field_name: str,
) -> str | None:
    """Validates an optional emoji input and ensures custom emojis belong to `guild`."""
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    try:
        parsed = normalize_emoji(stripped, field_name=field_name)
    except ValueError as err:
        hint = (
            " Shortcodes like `:star:` are not supported — use the emoji picker or paste the emoji itself."
            if stripped.startswith(":") and stripped.endswith(":") and len(stripped) > 2
            else ""
        )
        raise ValueError(
            f"Invalid emoji `{stripped}`. Enter a standard Unicode emoji (e.g. ⭐), "
            f"a custom server emoji, or its numeric ID.{hint}"
        ) from err

    if parsed.isdigit() and guild is not None and guild.get_emoji(int(parsed)) is None:
        raise ValueError(
            f"Custom emoji `{parsed}` is not from this server. "
            "Please use a standard Unicode emoji or a custom emoji from this server."
        )
    return parsed


def build_config_embed(
    *,
    config: ServerConfig,
    guild: discord.Guild | None,
    title: str = "Server Configuration",
    description: str | None = None,
) -> discord.Embed:
    """Builds a summary embed displaying a server's configured settings."""
    embed = discord.Embed(
        title=title,
        description=description,
        color=config.embed_color.hex_value,
    )
    embed.add_field(
        name="Embed Color",
        value=f"`{config.embed_color.value}` (`#{config.embed_color.hex_value:06X}`)",
        inline=False,
    )
    embed.add_field(
        name="Admin Roles",
        value=format_admin_roles_display(role_ids=config.admin_role_ids, guild=guild),
        inline=False,
    )
    embed.add_field(
        name="Fame Emoji (+1)",
        value=format_emoji_display(emoji_value=config.fame_emoji_id, guild=guild),
        inline=False,
    )
    embed.add_field(
        name="Defame Emoji (-1)",
        value=format_emoji_display(emoji_value=config.defame_emoji_id, guild=guild),
        inline=False,
    )
    return embed


def build_reset_prompt_embed(
    *,
    config: ServerConfig,
    guild: discord.Guild | None,
) -> discord.Embed:
    """Builds the confirmation prompt embed for resetting all server configuration settings."""
    default_config = ServerConfig(server_id=config.server_id)
    embed = discord.Embed(
        title="Reset Server Configuration?",
        description=(
            "This will reset all server settings back to their defaults.\n\n"
            f"- **Embed Color:** `{config.embed_color.value}` → `{default_config.embed_color.value}`\n"
            f"- **Admin Roles:** {format_admin_roles_display(role_ids=config.admin_role_ids, guild=guild)} "
            "→ `None`\n"
            f"- **Fame Emoji (+1):** {format_emoji_display(emoji_value=config.fame_emoji_id, guild=guild)} "
            "→ `Not set`\n"
            f"- **Defame Emoji (-1):** {format_emoji_display(emoji_value=config.defame_emoji_id, guild=guild)} "
            "→ `Not set`"
        ),
        color=config.embed_color.hex_value,
    )
    return embed


async def _authorize_component_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    db: AsyncIOMotorDatabase | None,
) -> tuple[AsyncIOMotorDatabase, ServerConfig] | None:
    """Verifies guild, caller identity, DB availability, and current admin permission for UI interactions."""
    if interaction.guild is None:
        await interaction.response.send_message(GUILD_ONLY_ERROR, ephemeral=True)
        return None

    if interaction.user.id != author_id:
        await interaction.response.send_message(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)
        return None

    resolved_db = db if db is not None else getattr(interaction.client, "db", None)
    if resolved_db is None:
        await interaction.response.send_message(DB_UNAVAILABLE_ERROR, ephemeral=True)
        return None

    try:
        latest_config = await get_server_config(db=resolved_db, server_id=str(interaction.guild.id))
    except Exception:
        logger.exception("Failed to load server config for server %s", interaction.guild.id)
        await interaction.response.send_message(CONFIG_LOAD_ERROR, ephemeral=True)
        return None

    if not is_server_admin(user=interaction.user, admin_role_ids=latest_config.admin_role_ids):
        await interaction.response.send_message(ADMIN_PERMISSION_ERROR, ephemeral=True)
        return None

    return resolved_db, latest_config


class _ConfirmResetButton(discord.ui.Button["ConfigResetConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Reset", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        auth = await _authorize_component_interaction(
            interaction=interaction,
            author_id=view.author_id,
            db=view.db,
        )
        if auth is None:
            return
        resolved_db, _ = auth

        if would_lock_out_admin(user=interaction.user, proposed_role_ids=[]):
            await interaction.response.send_message(SELF_LOCKOUT_ERROR, ephemeral=True)
            return

        try:
            updated_config = await upsert_server_config(
                db=resolved_db,
                server_id=str(interaction.guild.id),
            )
        except Exception:
            logger.exception("Failed to reset server config for server %s", interaction.guild.id)
            await interaction.response.send_message(CONFIG_SAVE_ERROR, ephemeral=True)
            return

        view.disable_all()
        view.stop()
        confirmed_embed = build_config_embed(
            config=updated_config,
            guild=interaction.guild,
            title="Server Configuration Reset",
            description="All server settings have been reset to defaults.",
        )
        await interaction.response.edit_message(embed=confirmed_embed, view=view)
        if view.on_confirmed is not None:
            await view.on_confirmed(updated_config)


class _CancelResetButton(discord.ui.Button["ConfigResetConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if interaction.guild is None:
            await interaction.response.send_message(GUILD_ONLY_ERROR, ephemeral=True)
            return
        if interaction.user.id != view.author_id:
            await interaction.response.send_message(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)
            return

        view.disable_all()
        view.stop()
        cancelled_embed = discord.Embed(
            title="Reset Cancelled",
            description="No changes were made to the server configuration.",
            color=view.config.embed_color.hex_value,
        )
        await interaction.response.edit_message(embed=cancelled_embed, view=view)


class ConfigResetConfirmView(discord.ui.View):
    """Confirmation view with Confirm Reset and Cancel buttons for wiping server configuration."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase | None,
        author_id: int,
        config: ServerConfig,
        guild: discord.Guild | None = None,
        on_confirmed: Callable[[ServerConfig], Awaitable[None]] | None = None,
        timeout: float = CONFIG_RESET_TIMEOUT_SECONDS,
    ):
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.config = config
        self.guild = guild
        self.on_confirmed = on_confirmed
        self.message: discord.Message | None = None
        self.confirm_button = _ConfirmResetButton()
        self.cancel_button = _CancelResetButton()
        self.add_item(self.confirm_button)
        self.add_item(self.cancel_button)

    def disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button | discord.ui.Select | discord.ui.RoleSelect):
                child.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message is None:
            return
        timeout_embed = discord.Embed(
            title="Reset Timed Out",
            description="Reset confirmation timed out. No changes were made.",
            color=self.config.embed_color.hex_value,
        )
        try:
            await self.message.edit(embed=timeout_embed, view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit timed-out reset confirmation message %s", getattr(self.message, "id", None))


class _EmbedColorSelect(discord.ui.Select["ConfigEditView"]):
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
        view = self.view
        if view is None:
            return
        auth = await _authorize_component_interaction(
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
        except Exception:
            logger.exception("Failed to save embed color for server %s", interaction.guild.id)
            await interaction.response.send_message(CONFIG_SAVE_ERROR, ephemeral=True)
            return

        view.sync_from_config(
            config=updated_config,
            guild=interaction.guild,
            note=f"Updated embed color to `{updated_config.embed_color.value}`.",
        )
        await interaction.response.edit_message(view=view)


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


class _AdminRolesSelect(discord.ui.RoleSelect["ConfigEditView"]):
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
        view = self.view
        if view is None:
            return
        auth = await _authorize_component_interaction(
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
        except Exception:
            logger.exception("Failed to save admin roles for server %s", interaction.guild.id)
            await interaction.response.send_message(CONFIG_SAVE_ERROR, ephemeral=True)
            return

        view.sync_from_config(
            config=updated_config,
            guild=interaction.guild,
            note="Updated admin roles.",
        )
        await interaction.response.edit_message(view=view)


class _PickEmojiButton(discord.ui.Button["ConfigEditView"]):
    def __init__(self, *, field: Literal["fame", "defame"]) -> None:
        label = "Edit Fame Emoji" if field == "fame" else "Edit Defame Emoji"
        super().__init__(label=label, style=discord.ButtonStyle.primary)
        self.field: Literal["fame", "defame"] = field

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        auth = await _authorize_component_interaction(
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


class _ClearPendingEmojiButton(discord.ui.Button["ConfigEditView"]):
    def __init__(self) -> None:
        super().__init__(label="Clear Emoji", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        field = view.pending_emoji_field
        if field is None:
            return
        auth = await _authorize_component_interaction(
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
        except Exception:
            logger.exception("Failed to clear %s emoji for server %s", field, interaction.guild.id)
            await interaction.response.send_message(CONFIG_SAVE_ERROR, ephemeral=True)
            return

        view.exit_emoji_picker(guild=interaction.guild, rebuild=False)
        view.sync_from_config(
            config=updated_config,
            guild=interaction.guild,
            note=f"Cleared the **{field}** reaction emoji.",
        )
        await interaction.response.edit_message(view=view)


class _CancelPendingEmojiButton(discord.ui.Button["ConfigEditView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if interaction.guild is None:
            await interaction.response.send_message(GUILD_ONLY_ERROR, ephemeral=True)
            return
        if interaction.user.id != view.author_id:
            await interaction.response.send_message(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)
            return

        view.exit_emoji_picker(guild=interaction.guild, note="Cancelled emoji selection.")
        await interaction.response.edit_message(view=view)


class _ResetAllButton(discord.ui.Button["ConfigEditView"]):
    def __init__(self) -> None:
        super().__init__(label="Reset All", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        auth = await _authorize_component_interaction(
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


class _DoneEditingButton(discord.ui.Button["ConfigEditView"]):
    def __init__(self) -> None:
        super().__init__(label="Done", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if interaction.guild is None:
            await interaction.response.send_message(GUILD_ONLY_ERROR, ephemeral=True)
            return
        if interaction.user.id != view.author_id:
            await interaction.response.send_message(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)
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


class ConfigEditView(discord.ui.LayoutView):
    """Components V2 vertical configuration editor with inline emoji picker buttons."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase | None,
        author_id: int,
        config: ServerConfig,
        guild: discord.Guild | None = None,
        bot: discord.Client | None = None,
        reaction_timeout: float = EMOJI_REACTION_TIMEOUT_SECONDS,
        timeout: float = CONFIG_EDIT_TIMEOUT_SECONDS,
    ):
        super().__init__(timeout=timeout)
        self.db = db
        self.author_id = author_id
        self.config = config
        self.guild = guild
        self.bot = bot
        self.reaction_timeout = reaction_timeout
        self.message: discord.Message | None = None

        self.pending_emoji_field: Literal["fame", "defame"] | None = None
        self._reaction_session_id = 0
        self._reaction_task: asyncio.Task[None] | None = None

        self.color_select = _EmbedColorSelect(selected_color=config.embed_color)
        self.roles_select = _AdminRolesSelect(role_ids=config.admin_role_ids, guild=guild)
        self.fame_emoji_button = _PickEmojiButton(field="fame")
        self.defame_emoji_button = _PickEmojiButton(field="defame")
        self.reset_button = _ResetAllButton()
        self.done_button = _DoneEditingButton()

        self.clear_emoji_button = _ClearPendingEmojiButton()
        self.cancel_emoji_button = _CancelPendingEmojiButton()

        self.container: discord.ui.Container
        self.render_editor_layout(guild=guild)

    @property
    def is_picking_emoji(self) -> bool:
        return self.pending_emoji_field is not None

    def render_editor_layout(
        self,
        *,
        guild: discord.Guild | None,
        title: str = "Server Configuration Editor",
        note: str | None = None,
        include_hint: bool = True,
    ) -> None:
        """Builds the vertical Components V2 editor container and mounts it on this LayoutView."""
        heading = f"## {title}"
        hint = "Use the controls below to update embed color, admin roles, or reaction emojis."
        if note and include_hint:
            header_text = f"{heading}\n{note}\n\n{hint}"
        elif note:
            header_text = f"{heading}\n{note}"
        elif include_hint:
            header_text = f"{heading}\n{hint}"
        else:
            header_text = heading

        color_display = f"`{self.config.embed_color.value}` (`#{self.config.embed_color.hex_value:06X}`)"
        roles_display = format_admin_roles_display(role_ids=self.config.admin_role_ids, guild=guild)
        fame_display = format_emoji_display(emoji_value=self.config.fame_emoji_id, guild=guild)
        defame_display = format_emoji_display(emoji_value=self.config.defame_emoji_id, guild=guild)

        self.container = discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**Embed Color**\n{color_display}"),
            discord.ui.ActionRow(self.color_select),
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**Admin Roles**\n{roles_display}"),
            discord.ui.ActionRow(self.roles_select),
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            discord.ui.Section(
                discord.ui.TextDisplay(f"**Fame Emoji (+1)**\n{fame_display}"),
                accessory=self.fame_emoji_button,
            ),
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            discord.ui.Section(
                discord.ui.TextDisplay(f"**Defame Emoji (-1)**\n{defame_display}"),
                accessory=self.defame_emoji_button,
            ),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.reset_button, self.done_button),
            accent_color=self.config.embed_color.hex_value,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_picker_layout(
        self,
        *,
        field: Literal["fame", "defame"],
        guild: discord.Guild | None,
        error_note: str | None = None,
    ) -> None:
        """Builds the vertical reaction-picker container and mounts it on this LayoutView."""
        label = "Fame Emoji (+1)" if field == "fame" else "Defame Emoji (-1)"
        current_value = self.config.fame_emoji_id if field == "fame" else self.config.defame_emoji_id
        self.clear_emoji_button.disabled = current_value is None
        self.cancel_emoji_button.disabled = False

        prompt = (
            f"React to **this message** with any Unicode or custom server emoji to set **{label}** "
            f"(within {int(self.reaction_timeout)}s).\n\n"
            "Use Discord's **Add Reaction** button on this message to open the full emoji picker, "
            "or choose **Clear Emoji** / **Cancel** below."
        )
        header_text = (
            f"## Pick {label}\n**Warning:** {error_note}\n\n{prompt}" if error_note else f"## Pick {label}\n{prompt}"
        )

        current_display = format_emoji_display(emoji_value=current_value, guild=guild)
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**{label}**\n{current_display}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(
                self.clear_emoji_button,
                self.cancel_emoji_button,
            ),
            accent_color=self.config.embed_color.hex_value,
        )
        self.clear_items()
        self.add_item(self.container)

    def _cancel_reaction_task(self) -> None:
        self._reaction_session_id += 1
        current_task = asyncio.current_task()
        if (
            self._reaction_task is not None
            and not self._reaction_task.done()
            and self._reaction_task is not current_task
        ):
            self._reaction_task.cancel()
        self._reaction_task = None

    def exit_emoji_picker(
        self,
        *,
        guild: discord.Guild | None = None,
        note: str | None = None,
        rebuild: bool = True,
    ) -> None:
        """Cancels any pending reaction wait and optionally restores the standard editor layout."""
        self._cancel_reaction_task()
        self.pending_emoji_field = None
        if rebuild:
            resolved_guild = guild if guild is not None else self.guild
            self.render_editor_layout(guild=resolved_guild, note=note)

    async def enter_emoji_picker(
        self,
        *,
        field: Literal["fame", "defame"],
        interaction: discord.Interaction,
    ) -> None:
        """Switches the card into reaction-listening mode."""
        bot = self.bot if self.bot is not None else getattr(interaction, "client", None)
        if self.message is None or bot is None or not hasattr(bot, "wait_for"):
            await interaction.response.send_message(
                "Unable to start the reaction picker here. Please run `config edit` again in a server text channel.",
                ephemeral=True,
            )
            return

        self._cancel_reaction_task()
        self.pending_emoji_field = field
        session_id = self._reaction_session_id
        self.render_picker_layout(field=field, guild=interaction.guild)
        await interaction.response.edit_message(view=self)
        self._reaction_task = asyncio.create_task(
            self._wait_for_emoji_reaction(
                bot=bot,
                field=field,
                session_id=session_id,
            )
        )

    @staticmethod
    async def _resolve_reaction_member(
        *,
        guild: discord.Guild,
        payload: discord.RawReactionActionEvent,
    ) -> discord.Member | None:
        if payload.member is not None:
            return payload.member
        member = guild.get_member(payload.user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(payload.user_id)
        except (discord.NotFound, discord.HTTPException):
            return None

    @staticmethod
    async def _remove_reaction_best_effort(
        *,
        message: discord.Message,
        emoji: discord.PartialEmoji | str,
        user_id: int,
    ) -> None:
        try:
            await message.remove_reaction(emoji, discord.Object(id=user_id))
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            logger.debug("Could not remove picker reaction on message %s", getattr(message, "id", None))

    async def _wait_for_emoji_reaction(
        self,
        *,
        bot: discord.Client,
        field: Literal["fame", "defame"],
        session_id: int,
    ) -> None:
        message = self.message
        if message is None:
            return

        message_id = message.id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.reaction_timeout

        def _check(payload: discord.RawReactionActionEvent) -> bool:
            return payload.message_id == message_id and payload.user_id == self.author_id

        try:
            while session_id == self._reaction_session_id and not self.is_finished():
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError

                payload = await bot.wait_for("raw_reaction_add", check=_check, timeout=remaining)
                if session_id != self._reaction_session_id or self.is_finished():
                    return

                await self._remove_reaction_best_effort(
                    message=message,
                    emoji=payload.emoji,
                    user_id=payload.user_id,
                )

                guild = self.guild if self.guild is not None else getattr(message, "guild", None)
                if guild is None:
                    return

                resolved_db = self.db if self.db is not None else getattr(bot, "db", None)
                if resolved_db is None:
                    self.exit_emoji_picker(guild=guild, note=DB_UNAVAILABLE_ERROR)
                    await self._safe_edit_view()
                    return

                try:
                    latest_config = await get_server_config(db=resolved_db, server_id=str(guild.id))
                except Exception:
                    logger.exception("Failed to reload config during emoji reaction in server %s", guild.id)
                    self.exit_emoji_picker(guild=guild, note=CONFIG_LOAD_ERROR)
                    await self._safe_edit_view()
                    return

                actor = await self._resolve_reaction_member(guild=guild, payload=payload)
                if actor is None or not is_server_admin(user=actor, admin_role_ids=latest_config.admin_role_ids):
                    self.exit_emoji_picker(guild=guild, note=ADMIN_PERMISSION_ERROR)
                    await self._safe_edit_view()
                    return

                raw_emoji = extract_reaction_emoji(payload=payload)
                field_name = "fame_emoji_id" if field == "fame" else "defame_emoji_id"
                try:
                    parsed_emoji = validate_emoji_input(
                        raw=raw_emoji,
                        guild=guild,
                        field_name=field_name,
                    )
                    if parsed_emoji is None:
                        raise ValueError("Could not read that reaction emoji. Please try another.")
                    new_fame = parsed_emoji if field == "fame" else latest_config.fame_emoji_id
                    new_defame = parsed_emoji if field == "defame" else latest_config.defame_emoji_id
                    validate_fame_emoji_ids(fame_emoji_id=new_fame, defame_emoji_id=new_defame)
                except ValueError as err:
                    self.sync_from_config(config=latest_config, guild=guild, rebuild=False)
                    self.render_picker_layout(field=field, guild=guild, error_note=str(err))
                    await self._safe_edit_view()
                    continue

                try:
                    updated_config = await set_fame_emojis(
                        db=resolved_db,
                        server_id=str(guild.id),
                        fame_emoji_id=new_fame,
                        defame_emoji_id=new_defame,
                    )
                except Exception:
                    logger.exception("Failed to save %s emoji from reaction in server %s", field, guild.id)
                    self.exit_emoji_picker(guild=guild, note=CONFIG_SAVE_ERROR)
                    await self._safe_edit_view()
                    return

                self.exit_emoji_picker(guild=guild, rebuild=False)
                self.sync_from_config(
                    config=updated_config,
                    guild=guild,
                    note=f"Updated the **{field}** reaction emoji.",
                )
                await self._safe_edit_view()
                return
        except TimeoutError:
            if session_id != self._reaction_session_id or self.is_finished():
                return
            self.exit_emoji_picker(
                guild=self.guild,
                note="Timed out waiting for a reaction. No emoji changes were made.",
            )
            await self._safe_edit_view()
        except asyncio.CancelledError:
            return

    async def _safe_edit_view(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit config editor message %s", getattr(self.message, "id", None))

    def sync_from_config(
        self,
        *,
        config: ServerConfig,
        guild: discord.Guild | None,
        note: str | None = None,
        rebuild: bool = True,
    ) -> None:
        self.config = config
        self.guild = guild
        self.color_select.sync_selected(selected_color=config.embed_color)
        self.roles_select.sync_selected(role_ids=config.admin_role_ids, guild=guild)
        if rebuild and not self.is_picking_emoji:
            self.render_editor_layout(guild=guild, note=note)

    async def handle_reset_confirmed(self, updated_config: ServerConfig) -> None:
        """Refreshes the main editor panel after an ephemeral Reset All confirmation succeeds."""
        self.sync_from_config(
            config=updated_config,
            guild=self.guild,
            note="All settings reset to defaults.",
        )
        await self._safe_edit_view()

    def disable_all(self) -> None:
        for item in (
            self.color_select,
            self.roles_select,
            self.fame_emoji_button,
            self.defame_emoji_button,
            self.reset_button,
            self.done_button,
            self.clear_emoji_button,
            self.cancel_emoji_button,
        ):
            item.disabled = True

    async def on_timeout(self) -> None:
        if self.is_picking_emoji:
            self.exit_emoji_picker(guild=self.guild, rebuild=False)
        else:
            self._cancel_reaction_task()
        self.disable_all()
        if self.message is None:
            return
        self.render_editor_layout(
            guild=self.guild,
            title="Server Configuration Editor (Timed Out)",
            note="This configuration editor timed out. Run `config edit` again to open a new one.",
            include_hint=False,
        )
        await self._safe_edit_view()
