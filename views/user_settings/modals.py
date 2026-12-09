import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Final

import discord

from services.context import GuildContext
from services.user_settings.actions import update_user_timezone_from_input
from services.user_settings.errors import UserSettingsError
from services.user_settings.types import UpdateTimezoneResult
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.timezone import MAX_TIMEZONE_INPUT_LENGTH
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    sanitize_db_error_message,
)
from views.user_settings.formatting import (
    USER_SETTINGS_MODAL_TIMEOUT_SECONDS,
    format_settings_display_update_failed_message,
    format_timezone_updated_message,
    format_user_settings_error_message,
)

logger = logging.getLogger(__name__)

_TIMEZONE_PLACEHOLDER: Final[str] = "e.g. America/Los_Angeles, PST, Tokyo (leave blank to clear)"
_TIMEZONE_DESCRIPTION: Final[str] = "Enter an IANA timezone, city, country, or abbreviation. Leave blank to clear."


@dataclass(frozen=True, slots=True)
class _ModalPostCommitAction:
    """Post-commit callback and fallback notices returned after a modal mutation succeeds."""

    fallback_message: str
    display_error_message: str
    on_success: Callable[[], Awaitable[None]] | None = None


class _BaseUserSettingsModal(discord.ui.Modal):
    """Shared base modal enforcing server presence, caller/restriction checks, and domain error handling."""

    def __init__(
        self,
        *,
        title: str,
        author_id: int | None = None,
        timeout: float = USER_SETTINGS_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(title=title, timeout=timeout)
        self.author_id = author_id
        self._authorized_interaction_id: int | None = None

    async def _authorize_submission(self, *, interaction: discord.Interaction) -> bool:
        if self._authorized_interaction_id == id(interaction):
            return True

        if self.author_id is not None:
            allowed = await authorize_caller_interaction(
                interaction=interaction,
                author_id=self.author_id,
                caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            )
        else:
            allowed = await authorize_guild_user_interaction(interaction=interaction)
        if allowed:
            self._authorized_interaction_id = id(interaction)
        return allowed

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return await self._authorize_submission(interaction=interaction)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction | None:
        raise NotImplementedError

    def _build_post_commit_action[ResultT](
        self,
        *,
        interaction: discord.Interaction,
        result: ResultT,
        on_success: Callable[[discord.Interaction, ResultT], Awaitable[None]] | None,
        confirmation: str,
        changed: bool = True,
    ) -> _ModalPostCommitAction:
        callback = partial(on_success, interaction, result) if on_success is not None else None
        return _ModalPostCommitAction(
            fallback_message=confirmation,
            display_error_message=format_settings_display_update_failed_message(
                confirmation=confirmation,
                changed=changed,
            ),
            on_success=callback,
        )

    async def on_submit(self, interaction: discord.Interaction, /) -> None:
        if not await self._authorize_submission(interaction=interaction):
            return

        try:
            post_commit = await self._execute_submission(interaction=interaction)
        except UserSettingsError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_user_settings_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Unhandled error submitting modal %s in server %s",
                type(self).__name__,
                getattr(interaction.guild, "id", None),
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        if post_commit is None:
            return

        if post_commit.on_success is None:
            await send_ephemeral_notice(
                interaction=interaction,
                message=post_commit.fallback_message,
            )
            return

        try:
            await post_commit.on_success()
        except Exception:
            logger.exception(
                "Post-commit callback failed for modal %s in server %s",
                type(self).__name__,
                getattr(interaction.guild, "id", None),
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=post_commit.display_error_message,
            )


class SetTimezoneModal(_BaseUserSettingsModal):
    """Modal for setting or clearing a user's personal timezone."""

    def __init__(
        self,
        *,
        current_timezone: str | None = None,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, UpdateTimezoneResult], Awaitable[None]] | None = None,
        timeout: float = USER_SETTINGS_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title="Set Timezone",
            author_id=author_id,
            timeout=timeout,
        )
        self.on_success = on_success

        self.timezone_input = discord.ui.TextInput(
            placeholder=_TIMEZONE_PLACEHOLDER,
            default=current_timezone,
            required=False,
            max_length=MAX_TIMEZONE_INPUT_LENGTH,
        )
        self.timezone_label = discord.ui.Label(
            text="Timezone",
            description=_TIMEZONE_DESCRIPTION,
            component=self.timezone_input,
        )
        self.add_item(self.timezone_label)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await update_user_timezone_from_input(
            user=interaction.user,
            raw_timezone=self.timezone_input.value,
            ctx=ctx,
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_timezone_updated_message(result=result),
            changed=result.changed,
        )
