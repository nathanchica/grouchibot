import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Final

import discord

from services.availability.actions import replace_special_availability, replace_weekly_availability
from services.availability.errors import AvailabilityError
from services.availability.parser import format_schedule_for_editor
from services.availability.special_parser import format_special_schedule_for_editor
from services.availability.types import (
    MAX_SCHEDULE_INPUT_LENGTH,
    SaveAvailabilityResult,
    UserAvailabilityState,
)
from services.context import GuildContext
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.timezone import TimezoneInfo
from views.availability.formatting import (
    AVAILABILITY_MODAL_TIMEOUT_SECONDS,
    format_availability_display_update_failed_message,
    format_availability_error_message,
    format_special_replaced_message,
    format_weekly_saved_message,
)
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    sanitize_db_error_message,
)

logger = logging.getLogger(__name__)

_MAX_LABEL_DESCRIPTION_LENGTH: Final[int] = 100
_MAX_DISCORD_TEXT_INPUT_LENGTH: Final[int] = 4000


@dataclass(frozen=True, slots=True)
class _ModalPostCommitAction:
    """Post-commit callback and fallback notices returned after a modal mutation succeeds."""

    fallback_message: str
    display_error_message: str
    on_success: Callable[[], Awaitable[None]] | None = None


def _format_modal_tz_description(*, timezone_info: TimezoneInfo | None, suffix: str) -> str:
    if timezone_info is not None:
        full = f"Times in {timezone_info.iana} ({timezone_info.utc_offset}). {suffix}"
        if len(full) <= _MAX_LABEL_DESCRIPTION_LENGTH:
            return full
        compact = f"Times in {timezone_info.utc_offset}. {suffix}"
        if len(compact) <= _MAX_LABEL_DESCRIPTION_LENGTH:
            return compact
    if len(suffix) <= _MAX_LABEL_DESCRIPTION_LENGTH:
        return suffix
    return suffix[: _MAX_LABEL_DESCRIPTION_LENGTH - 3].rstrip() + "..."


class _BaseAvailabilityModal(discord.ui.Modal):
    """Shared base modal enforcing server presence, caller ownership, restrictions, and domain errors."""

    def __init__(
        self,
        *,
        title: str,
        author_id: int | None = None,
        timeout: float = AVAILABILITY_MODAL_TIMEOUT_SECONDS,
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
            display_error_message=format_availability_display_update_failed_message(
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
        except AvailabilityError as err:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_availability_error_message(error=err),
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


class WeeklyAvailabilityModal(_BaseAvailabilityModal):
    """Paragraph modal pre-filled with a user's canonical recurring weekly schedule."""

    def __init__(
        self,
        *,
        state: UserAvailabilityState,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, SaveAvailabilityResult], Awaitable[None]] | None = None,
        timeout: float = AVAILABILITY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title="Edit Weekly Availability",
            author_id=author_id,
            timeout=timeout,
        )
        self.on_success = on_success
        initial_text = format_schedule_for_editor(windows=state.weekly_windows)
        max_len = max(MAX_SCHEDULE_INPUT_LENGTH, min(len(initial_text), _MAX_DISCORD_TEXT_INPUT_LENGTH))
        self.schedule_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=max_len,
            default=initial_text or None,
            placeholder="Mon-Fri 6-11pm\nSat 1:30pm-5pm, 9pm-2am",
        )
        self.schedule_label = discord.ui.Label(
            text="Weekly Schedule",
            description=_format_modal_tz_description(
                timezone_info=state.timezone_info,
                suffix="Leave blank to clear weekly hours.",
            ),
            component=self.schedule_input,
        )
        self.add_item(self.schedule_label)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await replace_weekly_availability(
            user=interaction.user,
            raw_text=self.schedule_input.value,
            ctx=ctx,
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_weekly_saved_message(result=result),
            changed=result.changed,
        )


class SpecialAvailabilityModal(_BaseAvailabilityModal):
    """Paragraph modal pre-filled with a user's canonical active special-date overrides."""

    def __init__(
        self,
        *,
        state: UserAvailabilityState,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, SaveAvailabilityResult], Awaitable[None]] | None = None,
        timeout: float = AVAILABILITY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title="Edit Special Hours",
            author_id=author_id,
            timeout=timeout,
        )
        self.on_success = on_success
        reference_date = state.timezone_info.local_time.date() if state.timezone_info is not None else None
        initial_text = format_special_schedule_for_editor(
            overrides=state.active_overrides,
            reference_date=reference_date,
        )
        max_len = max(MAX_SCHEDULE_INPUT_LENGTH, min(len(initial_text), _MAX_DISCORD_TEXT_INPUT_LENGTH))
        self.schedule_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=max_len,
            default=initial_text or None,
            placeholder="Dec 18 + 1-3pm\nDec 24-26 off",
        )
        self.schedule_label = discord.ui.Label(
            text="Special Hours",
            description=_format_modal_tz_description(
                timezone_info=state.timezone_info,
                suffix="Leave blank to clear special hours.",
            ),
            component=self.schedule_input,
        )
        self.add_item(self.schedule_label)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await replace_special_availability(
            user=interaction.user,
            raw_text=self.schedule_input.value,
            ctx=ctx,
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_special_replaced_message(result=result),
            changed=result.changed,
        )
