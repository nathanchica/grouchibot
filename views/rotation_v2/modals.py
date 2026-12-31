"""Discord modals for creating, editing, and adding roster members to rotation v2 schedules."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Final, Literal, Self
from uuid import UUID

import discord

from data.rotation_v2.constants import (
    ROTATION_ALIAS_MAX_LENGTH,
    ROTATION_DESCRIPTION_MAX_LENGTH,
    ROTATION_NAME_MAX_LENGTH,
    RotationAccess,
)
from data.rotation_v2.types import RotationRecord
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.common import RotationRef
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.members import AddMembersResult, add_members
from services.rotation_v2.rotations import (
    CreateRotationResult,
    CreateRotationSpec,
    EditRotationResult,
    EditRotationSpec,
    RotationEditContext,
    create_rotation,
    edit_rotation,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import (
    DeferredNoticeMode,
    delete_deferred_public_placeholder,
    send_deferred_ephemeral_notice,
    set_interaction_deferred_mode,
)
from utils.user import is_bot_or_system_user, lookup_guild_member
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    precheck_interaction_guild_caller,
)
from views.rotation_v2.common import (
    build_server_membership_snapshot,
    extract_positive_snowflake,
    resolve_rotation_actor,
    resolve_rotation_v2_dispatcher,
    run_optional_role_sync_callback,
)
from views.rotation_v2.formatting.common import ROTATION_MODAL_TIMEOUT_SECONDS
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.formatting.notices import (
    format_rotation_created_message,
    format_rotation_display_update_failed_message,
    format_rotation_edited_message,
    format_rotation_members_added_message,
)

logger = logging.getLogger(__name__)

_MAX_USER_SELECT_VALUES: Final[int] = 25

ModalResponseMode = Literal["public_message", "update_message", "ephemeral_notice"]
ModalSubmissionGuard = Callable[[], AbstractAsyncContextManager[str | None]]
RotationDeletedModalCallback = Callable[[discord.Interaction], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _ModalPostCommitAction:
    """Post-commit callback and fallback notices returned after a modal mutation succeeds."""

    fallback_message: str
    display_error_message: str
    on_success: Callable[[], Awaitable[None]] | None = None


class _ModalValidationError(Exception):
    """Internal signal for modal input validation failures before executing a service mutation."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _resolve_modal_rotation_ref(*, rotation: RotationRef | None, rotation_id: UUID | None) -> RotationRef:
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


def _selected_radio_value(*, radio: discord.ui.RadioGroup) -> str | None:
    if radio.value is not None:
        return radio.value
    return next((option.value for option in radio.options if option.default), None)


def _build_rotation_access_options(
    *,
    selected: RotationAccess = RotationAccess.PUBLIC,
) -> list[discord.RadioGroupOption]:
    return [
        discord.RadioGroupOption(
            label="Public",
            value=RotationAccess.PUBLIC.value,
            description="Anyone in the server can join.",
            default=(selected is RotationAccess.PUBLIC),
        ),
        discord.RadioGroupOption(
            label="Private",
            value=RotationAccess.PRIVATE.value,
            description="Only rotation leaders or admins can add members.",
            default=(selected is RotationAccess.PRIVATE),
        ),
    ]


async def _resolve_modal_selected_rotation_members(
    *,
    values: Sequence[object],
    guild: discord.Guild | None,
) -> list[discord.Member]:
    """Resolves `UserSelect` values into current guild `Member` objects, rejecting bots and non-members."""
    resolved: list[discord.Member] = []
    for item in values:
        if isinstance(item, discord.Member):
            if is_bot_or_system_user(item):
                raise _ModalValidationError("Bots and system accounts cannot be added to a rotation roster.")
            resolved.append(item)
            continue
        if isinstance(item, discord.User):
            if is_bot_or_system_user(item):
                raise _ModalValidationError("Bots and system accounts cannot be added to a rotation roster.")
            member = await lookup_guild_member(guild=guild, user_id=item.id)
            if member is None:
                raise _ModalValidationError(f"<@{item.id}> is no longer a member of this server.")
            resolved.append(member)
            continue
        if isinstance(item, str) and item.isascii() and item.isdigit():
            uid = int(item)
            if uid <= 0:
                raise TypeError("UserSelect string ID must be a positive integer")
            member = await lookup_guild_member(guild=guild, user_id=uid)
            if member is None:
                raise _ModalValidationError(f"<@{uid}> is no longer a member of this server.")
            if is_bot_or_system_user(member):
                raise _ModalValidationError("Bots and system accounts cannot be added to a rotation roster.")
            resolved.append(member)
            continue
        raise TypeError(f"Unsupported UserSelect value: {type(item).__name__}")
    return resolved


class _BaseRotationModal(discord.ui.Modal):
    """Shared base modal enforcing server presence, user restriction checks, and v2 error handling."""

    def __init__(
        self,
        *,
        title: str,
        author_id: int | None = None,
        response_mode: ModalResponseMode = "ephemeral_notice",
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        submission_guard: ModalSubmissionGuard | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(title=title, timeout=timeout)
        self.author_id = author_id
        self.response_mode: ModalResponseMode = response_mode
        self.on_rotation_deleted = on_rotation_deleted
        self.submission_guard = submission_guard
        self.dispatcher = dispatcher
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

    @asynccontextmanager
    async def _enter_submission_guard(self) -> AsyncIterator[str | None]:
        """Acquires the optional caller-provided submission guard, yielding an error notice if rejected."""
        if self.submission_guard is None:
            yield None
            return
        async with self.submission_guard() as rejection_message:
            yield rejection_message

    async def on_submit(self, interaction: discord.Interaction, /) -> None:
        # Phase 1: Authorize and defer the interaction before running any DB work.
        allowed, deferred_mode = await self._prepare_and_authorize_submission(interaction=interaction)
        self._authorized_submission = None
        if not allowed:
            return

        # Hold any optional launcher guard across mutation execution and post-commit callbacks.
        async with self._enter_submission_guard() as rejection_message:
            if rejection_message is not None:
                await send_deferred_ephemeral_notice(
                    interaction=interaction,
                    message=rejection_message,
                    deferred_mode=deferred_mode,
                )
                return

            # Phase 2: Execute the modal's service mutation and translate domain/input errors.
            try:
                post_commit = await self._execute_submission(interaction=interaction)
            except _ModalValidationError as err:
                await send_deferred_ephemeral_notice(
                    interaction=interaction,
                    message=err.message,
                    deferred_mode=deferred_mode,
                )
                return
            except RotationV2ServiceError as err:
                if (
                    err.code is RotationV2ErrorCode.ROTATION_NOT_FOUND
                    and err.context.alias is None
                    and self.on_rotation_deleted is not None
                ):
                    if deferred_mode is DeferredNoticeMode.PUBLIC_THINKING:
                        deleted = await delete_deferred_public_placeholder(interaction=interaction, log=logger)
                        # Keep PUBLIC_THINKING when delete fails so downstream notice helpers
                        # do not send a followup that Discord would expose publicly.
                        set_interaction_deferred_mode(
                            interaction=interaction,
                            mode=DeferredNoticeMode.NONE if deleted else DeferredNoticeMode.PUBLIC_THINKING,
                        )
                    else:
                        set_interaction_deferred_mode(interaction=interaction, mode=deferred_mode)
                    await self.on_rotation_deleted(interaction)
                    return
                await send_deferred_ephemeral_notice(
                    interaction=interaction,
                    message=format_rotation_v2_error_message(error=err),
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

            # Phase 3: Send the fallback notice or invoke the post-commit view callback.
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
        initial_rotation: RotationRecord | None = None,
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        submission_guard: ModalSubmissionGuard | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title=title,
            author_id=author_id,
            response_mode=response_mode,
            on_rotation_deleted=on_rotation_deleted,
            submission_guard=submission_guard,
            dispatcher=dispatcher,
            timeout=timeout,
        )
        initial_name = initial_rotation.name if initial_rotation is not None else None
        initial_alias = initial_rotation.alias if initial_rotation is not None else None
        initial_access = initial_rotation.access if initial_rotation is not None else RotationAccess.PUBLIC
        initial_description = initial_rotation.description if initial_rotation is not None else None

        self.name_input = discord.ui.TextInput(
            placeholder="e.g. Dilapidated Tomb",
            default=initial_name,
            required=True,
            max_length=ROTATION_NAME_MAX_LENGTH,
        )
        self.alias_input = discord.ui.TextInput(
            placeholder="e.g. dt",
            default=initial_alias,
            required=True,
            max_length=ROTATION_ALIAS_MAX_LENGTH,
        )
        self.access_radio = discord.ui.RadioGroup(
            required=True,
            options=_build_rotation_access_options(selected=initial_access),
        )
        self.description_input = discord.ui.TextInput(
            placeholder="Optional short note (max 200 characters)",
            default=initial_description,
            required=False,
            max_length=ROTATION_DESCRIPTION_MAX_LENGTH,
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
    """4-item modal for creating a new channel-bound rotation v2 schedule."""

    def __init__(
        self,
        *,
        channel_id: int | None = None,
        author_id: int | None = None,
        on_created_role_setup: (
            Callable[[discord.Interaction, CreateRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        on_success: Callable[[discord.Interaction, CreateRotationResult], Awaitable[None]] | None = None,
        response_mode: ModalResponseMode | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title="Create Rotation",
            author_id=author_id,
            response_mode=_resolve_modal_response_mode(
                response_mode=response_mode,
                has_on_success=(on_success is not None),
            ),
            dispatcher=dispatcher,
            timeout=timeout,
        )
        self.channel_id = channel_id
        self.on_created_role_setup = on_created_role_setup
        self.on_success = on_success
        self.last_role_warnings: tuple[PartyRoleWarningCode, ...] = ()

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        guild = interaction.guild
        if guild is None:
            raise _ModalValidationError("This action can only be used inside a Discord server.")

        target_channel_id = (
            self.channel_id
            if self.channel_id is not None
            else extract_positive_snowflake(value=getattr(interaction.channel, "id", None))
        )
        if target_channel_id is None:
            raise _ModalValidationError("Couldn't tell which channel to bind this rotation to.")

        access_value = _selected_radio_value(radio=self.access_radio) or RotationAccess.PUBLIC.value
        actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
        result = await create_rotation(
            server_id=guild.id,
            actor=actor,
            spec=CreateRotationSpec(
                channel_id=target_channel_id,
                name=self.name_input.value,
                alias=self.alias_input.value,
                access=RotationAccess(access_value),
                description=self.description_input.value or None,
            ),
            dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
        )
        role_warnings = await run_optional_role_sync_callback(
            callback=self.on_created_role_setup,
            interaction=interaction,
            result=result,
            label="modal create role setup",
        )
        self.last_role_warnings = role_warnings
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_rotation_created_message(result=result, role_warnings=role_warnings),
        )


class EditRotationModal(_RotationMetadataModalBase):
    """Pre-populated 4-item modal for editing an existing rotation v2 schedule's metadata."""

    def __init__(
        self,
        *,
        rotation: RotationRecord,
        author_id: int | None = None,
        on_edited_role_sync: (
            Callable[[discord.Interaction, EditRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        on_success: Callable[[discord.Interaction, EditRotationResult], Awaitable[None]] | None = None,
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        response_mode: ModalResponseMode | None = None,
        submission_guard: ModalSubmissionGuard | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title=f"[{rotation.alias}] Edit Rotation",
            author_id=author_id,
            response_mode=_resolve_modal_response_mode(
                response_mode=response_mode,
                has_on_success=(on_success is not None),
            ),
            initial_rotation=rotation,
            on_rotation_deleted=on_rotation_deleted,
            submission_guard=submission_guard,
            dispatcher=dispatcher,
            timeout=timeout,
        )
        self.rotation_id: UUID = rotation.id
        self.on_edited_role_sync = on_edited_role_sync
        self.on_success = on_success
        self.last_role_warnings: tuple[PartyRoleWarningCode, ...] = ()

    @classmethod
    def from_context(
        cls,
        *,
        context: RotationEditContext,
        author_id: int | None = None,
        on_edited_role_sync: (
            Callable[[discord.Interaction, EditRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        on_success: Callable[[discord.Interaction, EditRotationResult], Awaitable[None]] | None = None,
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        response_mode: ModalResponseMode | None = None,
        submission_guard: ModalSubmissionGuard | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> Self:
        """Builds an `EditRotationModal` directly from `prepare_rotation_edit` output."""
        return cls(
            rotation=context.rotation,
            author_id=author_id,
            on_edited_role_sync=on_edited_role_sync,
            on_success=on_success,
            on_rotation_deleted=on_rotation_deleted,
            response_mode=response_mode,
            submission_guard=submission_guard,
            dispatcher=dispatcher,
            timeout=timeout,
        )

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        guild = interaction.guild
        if guild is None:
            raise _ModalValidationError("This action can only be used inside a Discord server.")

        access_value = _selected_radio_value(radio=self.access_radio) or RotationAccess.PUBLIC.value
        actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
        result = await edit_rotation(
            server_id=guild.id,
            actor=actor,
            rotation=RotationRef.by_id(self.rotation_id),
            spec=EditRotationSpec(
                name=self.name_input.value,
                alias=self.alias_input.value,
                access=RotationAccess(access_value),
                description=self.description_input.value or None,
            ),
            dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
        )
        role_warnings = await run_optional_role_sync_callback(
            callback=self.on_edited_role_sync,
            interaction=interaction,
            result=result,
            label="modal edit role sync",
        )
        self.last_role_warnings = role_warnings
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_rotation_edited_message(result=result, role_warnings=role_warnings),
            changed=result.changed,
        )


class AddRotationMembersModal(_BaseRotationModal):
    """1-item modal for selecting up to 25 server members to add to a rotation v2 roster."""

    def __init__(
        self,
        *,
        rotation: RotationRef | None = None,
        rotation_id: UUID | None = None,
        rotation_alias: str | None = None,
        author_id: int | None = None,
        on_members_added_role_sync: (
            Callable[[discord.Interaction, AddMembersResult], Awaitable[Sequence[PartyRoleWarningCode]]] | None
        ) = None,
        on_success: Callable[[discord.Interaction, AddMembersResult], Awaitable[None]] | None = None,
        on_rotation_deleted: RotationDeletedModalCallback | None = None,
        response_mode: ModalResponseMode = "ephemeral_notice",
        dispatcher: RotationEffectDispatcher | None = None,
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
            dispatcher=dispatcher,
            timeout=timeout,
        )
        self.rotation_ref: RotationRef = rotation_ref
        self.rotation_id: UUID | None = rotation_ref.rotation_id
        self.rotation_alias = rotation_alias
        self.on_members_added_role_sync = on_members_added_role_sync
        self.on_success = on_success
        self.last_role_warnings: tuple[PartyRoleWarningCode, ...] = ()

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
        guild = interaction.guild
        if guild is None:
            raise _ModalValidationError("This action can only be used inside a Discord server.")
        if not self.members_select.values:
            raise _ModalValidationError("Please select at least one server member to add.")

        resolved_targets = await _resolve_modal_selected_rotation_members(
            values=self.members_select.values,
            guild=guild,
        )
        actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
        membership = build_server_membership_snapshot(
            guild=guild,
            server_id=guild.id,
            extra_members=resolved_targets,
        )
        result = await add_members(
            server_id=guild.id,
            actor=actor,
            rotation=self.rotation_ref,
            user_ids=tuple(member.id for member in resolved_targets),
            membership=membership,
            dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
        )
        role_warnings = await run_optional_role_sync_callback(
            callback=self.on_members_added_role_sync,
            interaction=interaction,
            result=result,
            label="modal members added role sync",
        )
        self.last_role_warnings = role_warnings
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_rotation_members_added_message(result=result, role_warnings=role_warnings),
            changed=bool(result.added_user_ids),
        )
