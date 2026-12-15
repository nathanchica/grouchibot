import asyncio
import logging
from dataclasses import replace
from typing import Literal

import discord

from data.server_config.models import ServerConfig
from services.context import GuildContext
from services.server_config.actions import process_emoji_picker_reaction
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, SERVER_CONFIG_LOAD_ERROR
from utils.emoji import extract_reaction_emoji
from views.common import ViewContext, ViewContextMixin, format_user_restriction_notice
from views.server_config.controls import (
    AdminRolesSelect,
    BlockedRolesSelect,
    CancelPendingEmojiButton,
    ClearPendingEmojiButton,
    DoneEditingButton,
    EmbedColorSelect,
    PartyDividerRoleSelect,
    PickEmojiButton,
    ResetAllButton,
)
from views.server_config.formatting import (
    EMOJI_REACTION_TIMEOUT_SECONDS,
    SERVER_CONFIG_EDIT_TIMEOUT_SECONDS,
    SERVER_CONFIG_SAVE_ERROR,
    format_admin_roles_display,
    format_blocked_roles_display,
    format_emoji_display,
    format_party_divider_role_display,
    format_server_config_error_message,
)

logger = logging.getLogger(__name__)


class ServerConfigEditView(ViewContextMixin, discord.ui.LayoutView):
    """Components V2 vertical configuration editor with inline reaction emoji pickers."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        config: ServerConfig,
        reaction_timeout: float = EMOJI_REACTION_TIMEOUT_SECONDS,
        timeout: float = SERVER_CONFIG_EDIT_TIMEOUT_SECONDS,
    ):
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.config = config
        self.reaction_timeout = reaction_timeout
        self.message: discord.Message | None = None

        self.pending_emoji_field: Literal["fame", "defame"] | None = None
        self._reaction_session_id = 0
        self._reaction_task: asyncio.Task[None] | None = None

        self.color_select = EmbedColorSelect(selected_color=config.embed_color)
        self.roles_select = AdminRolesSelect(role_ids=config.admin_role_ids, guild=view_ctx.guild)
        self.blocked_roles_select = BlockedRolesSelect(role_ids=config.blocked_role_ids, guild=view_ctx.guild)
        self.party_divider_role_select = PartyDividerRoleSelect(
            role_id=config.party_divider_role_id,
            guild=view_ctx.guild,
        )
        self.fame_emoji_button = PickEmojiButton(field="fame")
        self.defame_emoji_button = PickEmojiButton(field="defame")
        self.reset_button = ResetAllButton()
        self.done_button = DoneEditingButton()

        self.clear_emoji_button = ClearPendingEmojiButton()
        self.cancel_emoji_button = CancelPendingEmojiButton()

        self.container: discord.ui.Container
        self.render_editor_layout(guild=view_ctx.guild)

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
        hint = (
            "Use the controls below to update embed color, admin roles, blocked roles, "
            "party divider role, or reaction emojis."
        )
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
        blocked_roles_display = format_blocked_roles_display(role_ids=self.config.blocked_role_ids, guild=guild)
        party_divider_display = format_party_divider_role_display(
            role_id=self.config.party_divider_role_id,
            guild=guild,
        )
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
            discord.ui.TextDisplay(f"**Blocked Roles**\n{blocked_roles_display}"),
            discord.ui.ActionRow(self.blocked_roles_select),
            discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**Party Divider Role**\n{party_divider_display}"),
            discord.ui.ActionRow(self.party_divider_role_select),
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

        self.view_ctx = self.view_ctx.with_interaction(interaction=interaction)
        self._cancel_reaction_task()
        self.pending_emoji_field = field
        session_id = self._reaction_session_id
        self.render_picker_layout(field=field, guild=interaction.guild)
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())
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
                if self.guild is None:
                    self.view_ctx = replace(self.view_ctx, guild=guild)

                actor = await self._resolve_reaction_member(guild=guild, payload=payload)
                ctx = GuildContext.from_guild(guild=guild, bot=self.bot)
                outcome = await process_emoji_picker_reaction(
                    ctx=ctx,
                    user_id=payload.user_id,
                    actor=actor,
                    field=field,
                    raw_emoji=extract_reaction_emoji(payload=payload),
                )
                if outcome.status == "load_error":
                    self.exit_emoji_picker(
                        guild=guild,
                        note=GENERIC_ERROR if outcome.is_db_error else SERVER_CONFIG_LOAD_ERROR,
                    )
                    await self._safe_edit_view()
                    return
                if outcome.status == "restricted" and outcome.restriction is not None:
                    self.exit_emoji_picker(
                        guild=guild,
                        note=format_user_restriction_notice(restriction=outcome.restriction),
                    )
                    await self._safe_edit_view()
                    return
                if outcome.status == "unauthorized":
                    self.exit_emoji_picker(guild=guild, note=ADMIN_PERMISSION_ERROR)
                    await self._safe_edit_view()
                    return
                if outcome.status == "retry" and outcome.config is not None and outcome.error is not None:
                    self.sync_from_config(config=outcome.config, guild=guild, rebuild=False)
                    self.render_picker_layout(
                        field=field,
                        guild=guild,
                        error_note=format_server_config_error_message(error=outcome.error),
                    )
                    await self._safe_edit_view()
                    continue
                if outcome.status == "save_error":
                    self.exit_emoji_picker(
                        guild=guild,
                        note=GENERIC_ERROR if outcome.is_db_error else SERVER_CONFIG_SAVE_ERROR,
                    )
                    await self._safe_edit_view()
                    return
                if outcome.status != "saved" or outcome.config is None:
                    self.exit_emoji_picker(guild=guild, note=GENERIC_ERROR)
                    await self._safe_edit_view()
                    return

                self.exit_emoji_picker(guild=guild, rebuild=False)
                self.sync_from_config(
                    config=outcome.config,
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
            await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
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
        self.view_ctx = replace(self.view_ctx, guild=guild, embed_color=config.embed_color.hex_value)
        self.color_select.sync_selected(selected_color=config.embed_color)
        self.roles_select.sync_selected(role_ids=config.admin_role_ids, guild=guild)
        self.blocked_roles_select.sync_selected(role_ids=config.blocked_role_ids, guild=guild)
        self.party_divider_role_select.sync_selected(role_id=config.party_divider_role_id, guild=guild)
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
            self.blocked_roles_select,
            self.party_divider_role_select,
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
