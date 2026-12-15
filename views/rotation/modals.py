import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Final, Literal

import discord
from pydantic import ValidationError

from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
)
from data.rotation.models import Rotation
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError, RotationErrorCode, RotationErrorContext
from services.rotation.members import add_members_to_rotation
from services.rotation.rotations import create_server_rotation, edit_server_rotation
from services.rotation.types import (
    AddRotationMembersOutcome,
    CreateRotationResult,
    EditRotationResult,
    RotationId,
    RotationRef,
)
from services.rotation.validation import map_rotation_validation_error
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import DeferredNoticeMode
from utils.user import is_bot_or_system_user
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    precheck_interaction_guild_caller,
    sanitize_db_error_message,
    send_deferred_ephemeral_notice,
)
from views.rotation.formatting.common import ROTATION_MODAL_TIMEOUT_SECONDS
from views.rotation.formatting.errors import (
    format_rotation_error_message,
    format_rotation_validation_errors,
)
from views.rotation.formatting.notices import (
    format_rotation_created_message,
    format_rotation_display_update_failed_message,
    format_rotation_edited_message,
    format_rotation_members_added_message,
)

logger = logging.getLogger(__name__)

_MAX_USER_SELECT_VALUES: Final[int] = 25

ModalResponseMode = Literal["public_message", "update_message", "ephemeral_notice"]

RotationDeletedModalCallback = Callable[[discord.Interaction], Awaitable[None]]


def _resolve_modal_rotation_ref(*, rotation: RotationRef | None, rotation_id: RotationId | str | None) -> RotationRef:
    """Builds a `RotationRef` from either `rotation` or `rotation_id`, rejecting missing or ambiguous targets."""
    if rotation is not None and rotation_id is not None:
        raise ValueError("Pass either rotation or rotation_id, not both")
    if rotation is not None:
        return rotation
    if rotation_id is not None:
        return RotationRef.by_id(rotation_id)
    raise ValueError("Either rotation or rotation_id is required")


def _resolve_modal_response_mode(
    *,
    response_mode: ModalResponseMode | None,
    has_on_success: bool,
) -> ModalResponseMode:
    if response_mode is None:
        return "public_message" if has_on_success else "ephemeral_notice"
    if response_mode not in ("public_message", "update_message", "ephemeral_notice"):
        raise ValueError(f"Unsupported modal response_mode: {response_mode!r}")
    if response_mode == "public_message" and not has_on_success:
        raise ValueError("response_mode='public_message' requires an on_success callback")
    return response_mode


@dataclass(frozen=True, slots=True)
class _ModalPostCommitAction:
    """Post-commit callback and fallback notices returned after a modal mutation succeeds."""

    fallback_message: str
    display_error_message: str
    on_success: Callable[[], Awaitable[None]] | None = None


def _selected_radio_value(*, radio: discord.ui.RadioGroup) -> str | None:
    if radio.value is not None:
        return radio.value
    return next((option.value for option in radio.options if option.default), None)


def _build_rotation_access_options(*, selected: PartyAccess = PartyAccess.PUBLIC) -> list[discord.RadioGroupOption]:
    return [
        discord.RadioGroupOption(
            label="Public",
            value=PartyAccess.PUBLIC.value,
            description="Anyone in the server can join.",
            default=(selected == PartyAccess.PUBLIC),
        ),
        discord.RadioGroupOption(
            label="Private",
            value=PartyAccess.PRIVATE.value,
            description="Only rotation leaders or admins can add members to this rotation.",
            default=(selected == PartyAccess.PRIVATE),
        ),
    ]


async def _lookup_guild_member(
    *,
    guild: discord.Guild | None,
    user_id: int,
) -> discord.Member | None:
    if guild is None:
        return None
    get_member = getattr(guild, "get_member", None)
    if callable(get_member):
        cached = get_member(user_id)
        if isinstance(cached, discord.Member):
            return cached
    fetch_member = getattr(guild, "fetch_member", None)
    if callable(fetch_member):
        try:
            fetched = await fetch_member(user_id)
        except (discord.NotFound, discord.HTTPException):
            return None
        if isinstance(fetched, discord.Member):
            return fetched
    return None


async def _resolve_modal_selected_rotation_members(
    *,
    values: Sequence[object],
    guild: discord.Guild | None,
) -> list[discord.Member]:
    """Resolves `UserSelect` values into current guild `Member` objects, rejecting bots and non-members."""
    resolved: list[discord.Member] = []
    for item in values:
        if isinstance(item, discord.Member):
            resolved.append(item)
            continue
        if isinstance(item, discord.User):
            if is_bot_or_system_user(item):
                raise RotationError.bot_target(user=item, action="member_add")
            member = await _lookup_guild_member(guild=guild, user_id=item.id)
            if member is None:
                raise RotationError.member_not_found(user_id=item.id)
            resolved.append(member)
            continue
        if isinstance(item, str) and item.isdigit():
            uid = int(item)
            member = await _lookup_guild_member(guild=guild, user_id=uid)
            if member is None:
                raise RotationError.member_not_found(user_id=uid)
            resolved.append(member)
            continue
        raise TypeError(f"Unsupported UserSelect value: {type(item).__name__}")
    return resolved


class _ModalValidationError(Exception):
    """Internal signal for synchronous modal field validation errors before executing a mutation."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _BaseRotationModal(discord.ui.Modal):
    """Shared base modal enforcing server presence, user restriction checks, and rotation error handling."""

    def __init__(
        self,
        *,
        title: str,
        author_id: int | None = None,
        response_mode: ModalResponseMode = "ephemeral_notice",
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(title=title, timeout=timeout)
        self.author_id = author_id
        self.response_mode: ModalResponseMode = response_mode
        self.on_rotation_deleted = on_rotation_deleted
        self._authorized_submission: tuple[discord.Interaction, DeferredNoticeMode] | None = None

    async def _prepare_and_authorize_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> tuple[bool, DeferredNoticeMode]:
        """Runs synchronous caller checks, defers before DB restriction lookups, and authorizes submission."""
        if self._authorized_submission is not None and self._authorized_submission[0] is interaction:
            return True, self._authorized_submission[1]

        if not await precheck_interaction_guild_caller(
            interaction=interaction,
            author_id=self.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return False, DeferredNoticeMode.NONE

        try:
            deferred_mode = await self._defer_submission(interaction=interaction)
        except discord.HTTPException:
            logger.exception(
                "Failed to defer modal %s in server %s",
                type(self).__name__,
                getattr(interaction.guild, "id", None),
            )
            return False, DeferredNoticeMode.NONE

        if self.author_id is not None:
            allowed = await authorize_caller_interaction(
                interaction=interaction,
                author_id=self.author_id,
                caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
                deferred_mode=deferred_mode,
            )
        else:
            allowed = await authorize_guild_user_interaction(
                interaction=interaction,
                deferred_mode=deferred_mode,
            )
        if allowed:
            self._authorized_submission = (interaction, deferred_mode)
        else:
            self._authorized_submission = None
        return allowed, deferred_mode

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        allowed, _ = await self._prepare_and_authorize_submission(interaction=interaction)
        return allowed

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
            display_error_message=format_rotation_display_update_failed_message(
                confirmation=confirmation,
                changed=changed,
            ),
            on_success=callback,
        )

    async def _defer_submission(self, *, interaction: discord.Interaction) -> DeferredNoticeMode:
        """Defers `interaction` per `self.response_mode` and returns the active deferred notice mode."""
        is_done = getattr(interaction.response, "is_done", None)
        if callable(is_done) and is_done() is True:
            return DeferredNoticeMode.NONE

        if self.response_mode == "update_message":
            await interaction.response.defer()
            return DeferredNoticeMode.MESSAGE_UPDATE

        if self.response_mode == "public_message":
            await interaction.response.defer(ephemeral=False, thinking=True)
            return DeferredNoticeMode.PUBLIC_THINKING

        await interaction.response.defer(ephemeral=True, thinking=True)
        return DeferredNoticeMode.EPHEMERAL_THINKING

    async def on_submit(self, interaction: discord.Interaction, /) -> None:
        # Step 1: Authorize and defer the interaction before touching the database.
        allowed, deferred_mode = await self._prepare_and_authorize_submission(interaction=interaction)
        self._authorized_submission = None
        if not allowed:
            return

        # Step 2: Execute the modal's service mutation and translate domain or validation failures.
        try:
            post_commit = await self._execute_submission(interaction=interaction)
        except _ModalValidationError as err:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=err.message,
                deferred_mode=deferred_mode,
            )
            return
        except ValidationError as err:
            mapped_errors = map_rotation_validation_error(error=err)
            if mapped_errors is not None:
                await send_deferred_ephemeral_notice(
                    interaction=interaction,
                    message=format_rotation_validation_errors(errors=mapped_errors),
                    deferred_mode=deferred_mode,
                )
                return
            logger.exception(
                "Unexpected validation error submitting modal %s in server %s",
                type(self).__name__,
                getattr(interaction.guild, "id", None),
            )
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=GENERIC_ERROR,
                deferred_mode=deferred_mode,
            )
            return
        except AdminPermissionError:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=ADMIN_PERMISSION_ERROR,
                deferred_mode=deferred_mode,
            )
            return
        except RotationError as err:
            if (
                err.code is RotationErrorCode.ROTATION_NOT_FOUND
                and isinstance(err.context, RotationErrorContext)
                and err.context.alias is None
                and self.on_rotation_deleted is not None
            ):
                if deferred_mode is DeferredNoticeMode.PUBLIC_THINKING:
                    with contextlib.suppress(discord.HTTPException):
                        await interaction.delete_original_response()
                await self.on_rotation_deleted(interaction)
                return
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
                deferred_mode=deferred_mode,
            )
            return
        except Exception as err:
            logger.exception(
                "Unhandled error submitting modal %s in server %s",
                type(self).__name__,
                getattr(interaction.guild, "id", None),
            )
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                deferred_mode=deferred_mode,
            )
            return

        if post_commit is None:
            return

        # Step 3: Send the fallback notice or run the post-commit view callback.
        if post_commit.on_success is None:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=post_commit.fallback_message,
                deferred_mode=deferred_mode,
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
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=post_commit.display_error_message,
                deferred_mode=deferred_mode,
            )


class _RotationMetadataModalBase(_BaseRotationModal):
    """4-item Label modal layout shared by Create Rotation and Edit Rotation."""

    def __init__(
        self,
        *,
        title: str,
        author_id: int | None = None,
        response_mode: ModalResponseMode = "ephemeral_notice",
        initial_rotation: Rotation | None = None,
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title=title,
            author_id=author_id,
            response_mode=response_mode,
            on_rotation_deleted=on_rotation_deleted,
            timeout=timeout,
        )
        initial_name = initial_rotation.party.name if initial_rotation is not None else None
        initial_alias = initial_rotation.party.alias if initial_rotation is not None else None
        initial_access = initial_rotation.party.access if initial_rotation is not None else PartyAccess.PUBLIC
        initial_description = initial_rotation.party.description if initial_rotation is not None else None

        self.name_input = discord.ui.TextInput(
            placeholder="e.g. Dilapidated Tomb",
            default=initial_name,
            required=True,
            max_length=PARTY_NAME_MAX_LENGTH,
        )
        self.alias_input = discord.ui.TextInput(
            placeholder="e.g. DT",
            default=initial_alias,
            required=True,
            max_length=PARTY_ALIAS_MAX_LENGTH,
        )
        self.access_radio = discord.ui.RadioGroup(
            required=True,
            options=_build_rotation_access_options(selected=initial_access),
        )
        self.description_input = discord.ui.TextInput(
            placeholder="Optional short note (max 50 characters)",
            default=initial_description,
            required=False,
            max_length=PARTY_DESCRIPTION_MAX_LENGTH,
        )

        self.name_label = discord.ui.Label(text="Name", component=self.name_input)
        self.alias_label = discord.ui.Label(
            text="Alias",
            description="1-8 chars (letters, numbers, - or _); saved in lowercase.",
            component=self.alias_input,
        )
        self.access_label = discord.ui.Label(text="Access", component=self.access_radio)
        self.description_label = discord.ui.Label(text="Description", component=self.description_input)

        self.add_item(self.name_label)
        self.add_item(self.alias_label)
        self.add_item(self.access_label)
        self.add_item(self.description_label)


class CreateRotationModal(_RotationMetadataModalBase):
    """4-item modal for creating a new channel-bound rotation."""

    def __init__(
        self,
        *,
        channel: object | None = None,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, CreateRotationResult], Awaitable[None]] | None = None,
        response_mode: ModalResponseMode | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title="Create Rotation",
            author_id=author_id,
            response_mode=_resolve_modal_response_mode(
                response_mode=response_mode,
                has_on_success=(on_success is not None),
            ),
            timeout=timeout,
        )
        self.channel = channel
        self.on_success = on_success

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        access_value = _selected_radio_value(radio=self.access_radio) or PartyAccess.PUBLIC.value
        target_channel = self.channel if self.channel is not None else interaction.channel
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await create_server_rotation(
            ctx=ctx,
            creator=interaction.user,
            channel=target_channel,
            name=self.name_input.value,
            alias=self.alias_input.value,
            access=access_value,
            description=self.description_input.value or None,
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_rotation_created_message(
                rotation=result.rotation,
                role_warnings=result.role_warnings,
            ),
        )


class EditRotationModal(_RotationMetadataModalBase):
    """Pre-populated 4-item modal for editing an existing rotation's metadata."""

    def __init__(
        self,
        *,
        rotation: Rotation,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, EditRotationResult], Awaitable[None]] | None = None,
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        response_mode: ModalResponseMode | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        if rotation.id is None:
            raise ValueError("rotation.id is required for EditRotationModal")
        super().__init__(
            title=f"[{rotation.party.alias}] Edit Rotation",
            author_id=author_id,
            response_mode=_resolve_modal_response_mode(
                response_mode=response_mode,
                has_on_success=(on_success is not None),
            ),
            initial_rotation=rotation,
            on_rotation_deleted=on_rotation_deleted,
            timeout=timeout,
        )
        self.rotation_id: RotationId = rotation.id
        self.on_success = on_success

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        access_value = _selected_radio_value(radio=self.access_radio) or PartyAccess.PUBLIC.value
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await edit_server_rotation(
            ctx=ctx,
            actor=interaction.user,
            rotation_id=self.rotation_id,
            name=self.name_input.value,
            alias=self.alias_input.value,
            access=access_value,
            description=self.description_input.value or None,
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_rotation_edited_message(result=result),
        )


class AddRotationMembersModal(_BaseRotationModal):
    """1-item modal for selecting up to 25 server members to add to a rotation roster."""

    def __init__(
        self,
        *,
        rotation: RotationRef | None = None,
        rotation_id: RotationId | str | None = None,
        rotation_alias: str | None = None,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, AddRotationMembersOutcome], Awaitable[None]] | None = None,
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        response_mode: ModalResponseMode = "ephemeral_notice",
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        rotation_ref = _resolve_modal_rotation_ref(rotation=rotation, rotation_id=rotation_id)
        title = f"[{rotation_alias}] Add Roster Members" if rotation_alias else "Add Roster Members"
        super().__init__(
            title=title,
            author_id=author_id,
            response_mode=_resolve_modal_response_mode(
                response_mode=response_mode,
                has_on_success=(on_success is not None),
            ),
            on_rotation_deleted=on_rotation_deleted,
            timeout=timeout,
        )
        self.rotation_ref: RotationRef = rotation_ref
        self.rotation_id: RotationId | None = rotation_ref.rotation_id
        self.rotation_alias = rotation_alias
        self.on_success = on_success

        self.members_select = discord.ui.UserSelect(
            placeholder="Search and select server members...",
            min_values=1,
            max_values=_MAX_USER_SELECT_VALUES,
            required=True,
        )
        self.members_label = discord.ui.Label(
            text="Members",
            description="Select up to 25 server members to add to the roster.",
            component=self.members_select,
        )
        self.add_item(self.members_label)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        if not self.members_select.values:
            raise _ModalValidationError("Please select at least one server member to add.")

        resolved_targets = await _resolve_modal_selected_rotation_members(
            values=self.members_select.values,
            guild=interaction.guild,
        )
        ctx = GuildContext.from_interaction(interaction=interaction)
        outcome = await add_members_to_rotation(
            ctx=ctx,
            actor=interaction.user,
            rotation=self.rotation_ref,
            targets=resolved_targets,
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=outcome,
            on_success=self.on_success,
            confirmation=format_rotation_members_added_message(outcome=outcome),
            changed=bool(outcome.added_user_ids),
        )
