import logging
from typing import assert_never

import discord

from data.user_characters.models import UserCharacter
from services.errors import AdminPermissionError
from services.user_characters.actions import add_user_character
from services.user_characters.errors import UserCharactersError, UserCharactersErrorCode
from services.user_characters.types import (
    FoundCharacterRegistration,
    MissingCharacterRegistration,
    PrepareAddUserCharacterResult,
    UnavailableCharacterRegistration,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from views.components import edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_CONTROL_ERROR,
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    defer_and_authorize_admin_interaction,
    defer_and_authorize_caller_interaction,
)
from views.user_characters.character_view import build_character_profile_items
from views.user_characters.formatting import (
    CHARACTER_REGISTER_CANCELLED_MESSAGE,
    CHARACTER_REGISTER_CONFIRM_TIMEOUT_SECONDS,
    CHARACTER_REGISTER_TIMEOUT_MESSAGE,
    format_character_register_prompt,
    format_character_registered_message,
    format_unverified_character_header,
    format_user_characters_error_message,
)

logger = logging.getLogger(__name__)


class _ConfirmRegisterButton(discord.ui.Button["CharacterRegisterConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if view.target_user is not None:
            authorized = await defer_and_authorize_admin_interaction(
                interaction=interaction,
                author_id=view.author_id,
            )
        else:
            authorized = await defer_and_authorize_caller_interaction(
                interaction=interaction,
                author_id=view.author_id,
                caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            )
        if not authorized:
            return

        if view._resolved or view._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        view._is_busy = True
        try:
            ctx = view.sync_guild_context(interaction=interaction)
            match view.prepared:
                case FoundCharacterRegistration(lookup_result=lookup_result):
                    classicrank_snapshot = None if lookup_result.is_stale else lookup_result.character
                case MissingCharacterRegistration() | UnavailableCharacterRegistration():
                    classicrank_snapshot = None
                case _:
                    assert_never(view.prepared)
            try:
                result = await add_user_character(
                    user=view.target_user if view.target_user is not None else interaction.user,
                    actor=interaction.user if view.target_user is not None else None,
                    raw_name=view.character_name,
                    ctx=ctx,
                    verify_target_member=view.target_user is not None,
                    classicrank_snapshot=classicrank_snapshot,
                )
            except AdminPermissionError:
                await send_ephemeral_notice(interaction=interaction, message=ADMIN_PERMISSION_ERROR)
                return
            except UserCharactersError as err:
                if err.code in (
                    UserCharactersErrorCode.ALREADY_EXISTS,
                    UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER,
                    UserCharactersErrorCode.BOT_TARGET,
                    UserCharactersErrorCode.MEMBER_NOT_FOUND,
                ):
                    view._resolved = True
                    view._timeout_pending = False
                    view.disable_all()
                    view.stop()
                    view.render_layout(
                        status_message=format_user_characters_error_message(
                            error=err, target_user_id=view.target_user_id
                        )
                    )
                    await edit_view_from_interaction(interaction=interaction, view=view)
                    return
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=format_user_characters_error_message(error=err, target_user_id=view.target_user_id),
                )
                return
            except Exception as err:
                logger.exception(
                    "Failed to register character %r for user %s in server %s",
                    view.character_name,
                    view.target_user_id if view.target_user_id is not None else interaction.user.id,
                    ctx.guild_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            view.registered_character = result.character
            view._resolved = True
            view._timeout_pending = False
            view.disable_all()
            view.stop()
            view.render_layout(status_message=format_character_registered_message(target_user_id=view.target_user_id))
            await edit_view_from_interaction(interaction=interaction, view=view)
        finally:
            view._is_busy = False
            if view._timeout_pending and not view._resolved:
                await view._apply_timeout()


class _CancelRegisterButton(discord.ui.Button["CharacterRegisterConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        caller_error = CALLER_ONLY_CONTROL_ERROR if view.target_user is not None else CALLER_ONLY_USER_CONTROL_ERROR
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=caller_error,
        ):
            return

        if view._resolved or view._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        view._resolved = True
        view._timeout_pending = False
        view.disable_all()
        view.stop()
        view.render_layout(status_message=CHARACTER_REGISTER_CANCELLED_MESSAGE)
        await edit_view_from_interaction(interaction=interaction, view=view)


class CharacterRegisterConfirmView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only Components V2 confirmation card for registering a character."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        prepared: PrepareAddUserCharacterResult,
        is_ephemeral: bool = False,
        interaction: discord.Interaction | None = None,
        timeout: float = CHARACTER_REGISTER_CONFIRM_TIMEOUT_SECONDS,
        target_user: discord.Member | discord.User | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.target_user = target_user if target_user is not None and target_user.id != view_ctx.author_id else None
        self.target_user_id: int | None = self.target_user.id if self.target_user is not None else None
        self.prepared = prepared
        self.character_name = prepared.character_name
        self.is_ephemeral = is_ephemeral
        self.interaction: discord.Interaction | None = interaction
        self.message: discord.Message | None = None
        self.registered_character: UserCharacter | None = None
        self.thumbnail: discord.ui.Thumbnail | None = None
        self.profile_section: discord.ui.Section | None = None
        self._is_busy = False
        self._resolved = False
        self._timeout_pending = False

        self.confirm_button = _ConfirmRegisterButton()
        self.cancel_button = _CancelRegisterButton()
        self.container: discord.ui.Container
        self.render_layout(
            status_message=format_character_register_prompt(
                prepared=self.prepared,
                target_user_id=self.target_user_id,
            )
        )

    def render_layout(self, *, status_message: str) -> None:
        """Builds or updates the confirmation card container with the given status text."""
        match self.prepared:
            case FoundCharacterRegistration(lookup_result=lookup_result):
                profile = build_character_profile_items(result=lookup_result)
                self.thumbnail = profile.thumbnail
                self.profile_section = profile.profile_section
                container_items: list[discord.ui.Item] = [
                    *profile.items,
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.TextDisplay(status_message),
                    discord.ui.ActionRow(self.confirm_button, self.cancel_button),
                ]
            case MissingCharacterRegistration() | UnavailableCharacterRegistration():
                self.thumbnail = None
                self.profile_section = None
                container_items = [
                    discord.ui.TextDisplay(format_unverified_character_header(character_name=self.character_name)),
                    discord.ui.TextDisplay(status_message),
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.ActionRow(self.confirm_button, self.cancel_button),
                ]
            case _:
                assert_never(self.prepared)

        self.container = discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        """Disables both confirmation buttons."""
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def _apply_timeout(self) -> None:
        """Finalizes a pending or active timeout by disabling controls and updating the card."""
        if self._resolved:
            return
        self._resolved = True
        self._timeout_pending = False
        self.disable_all()
        self.render_layout(status_message=CHARACTER_REGISTER_TIMEOUT_MESSAGE)
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="character registration confirmation",
        )

    async def on_timeout(self) -> None:
        """Disables controls and updates the confirmation card when the prompt times out."""
        if self._resolved:
            return
        if self._is_busy:
            self._timeout_pending = True
            return
        await self._apply_timeout()
