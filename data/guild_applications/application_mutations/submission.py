"""Draft lifecycle, submission, and post-submission answer-edit mutation handlers."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.errors import is_foreign_key_violation, is_unique_violation
from data.guild_applications import mutation_executors
from data.guild_applications.application_mutations.common import (
    apply_unset_fields,
    invalidate_application_indexes,
    lock_guild_and_application,
    run_application_transaction,
    sync_indexes_for_application,
)
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.errors import (
    ActiveGuildApplicationExistsError,
    GuildApplicationGuildConfigNotFoundError,
    GuildApplicationThreadAlreadyAssignedError,
)
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutation_validators import (
    AttachDraftThreadInput,
    CreateDraftApplicationInput,
    SetApplicationEditPromptInput,
    SubmitDraftApplicationInput,
    UpdateDraftProgressInput,
    UpdateSubmittedAnswersInput,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.guild_applications.constants import (
    SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    GuildApplicationDraftStep,
    GuildApplicationStatus,
)
from utils.types import UNSET, UnsetType


async def handle_create_draft_application(
    *,
    guild_config_id: int,
    server_id: int,
    normalized_guild_name: str,
    guild_name_snapshot: str,
    applicant_user_id: int,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    draft_step: GuildApplicationDraftStep | str | None = GuildApplicationDraftStep.AWAITING_PREREQS,
    req_timezone_snapshot: bool = False,
    req_character_snapshot: bool = False,
    min_character_level_snapshot: int | None = None,
    req_preferred_name_snapshot: bool = False,
    applicant_username_snapshot: str | None = None,
    applicant_display_name_snapshot: str | None = None,
) -> GuildApplication:
    """Reserves a new `draft` application row and registers it in `ActiveApplicantIndex`."""
    params = CreateDraftApplicationInput.model_validate(
        {
            "guild_config_id": guild_config_id,
            "server_id": server_id,
            "normalized_guild_name": normalized_guild_name,
            "guild_name_snapshot": guild_name_snapshot,
            "applicant_user_id": applicant_user_id,
            "curr_time": curr_time,
            "world": world,
            "draft_step": draft_step,
            "req_timezone_snapshot": req_timezone_snapshot,
            "req_character_snapshot": req_character_snapshot,
            "min_character_level_snapshot": min_character_level_snapshot,
            "req_preferred_name_snapshot": req_preferred_name_snapshot,
            "applicant_username_snapshot": applicant_username_snapshot,
            "applicant_display_name_snapshot": applicant_display_name_snapshot,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication:
        await mutation_executors.lock_guild_applications_for_update(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )
        guild_exists = await mutation_executors.select_application_guild_exists_matching(
            session=session,
            guild_config_id=params.guild_config_id,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )
        if not guild_exists:
            raise GuildApplicationGuildConfigNotFoundError(
                guild_config_id=params.guild_config_id,
                server_id=params.server_id,
                world=params.world,
                normalized_guild_name=params.normalized_guild_name,
            )
        values: dict[str, object] = {
            "guild_config_id": params.guild_config_id,
            "server_id": params.server_id,
            "world": params.world,
            "normalized_guild_name": params.normalized_guild_name,
            "guild_name_snapshot": params.guild_name_snapshot,
            "applicant_user_id": params.applicant_user_id,
            "applicant_username_snapshot": params.applicant_username_snapshot,
            "applicant_display_name_snapshot": params.applicant_display_name_snapshot,
            "status": GuildApplicationStatus.DRAFT,
            "draft_step": params.draft_step,
            "req_timezone_snapshot": params.req_timezone_snapshot,
            "req_character_snapshot": params.req_character_snapshot,
            "min_character_level_snapshot": params.min_character_level_snapshot,
            "req_preferred_name_snapshot": params.req_preferred_name_snapshot,
            "last_activity_at": params.curr_time,
            "created_at": params.curr_time,
            "updated_at": params.curr_time,
        }
        try:
            return await mutation_executors.insert_guild_application_row(session=session, values=values)
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_guild_apps_active_applicant"):
                raise ActiveGuildApplicationExistsError(
                    server_id=params.server_id,
                    world=params.world,
                    normalized_guild_name=params.normalized_guild_name,
                    applicant_user_id=params.applicant_user_id,
                ) from err
            if is_foreign_key_violation(exc=err, constraint_name="fk_guild_applications_guild_config_id"):
                raise GuildApplicationGuildConfigNotFoundError(
                    guild_config_id=params.guild_config_id,
                    server_id=params.server_id,
                    world=params.world,
                    normalized_guild_name=params.normalized_guild_name,
                ) from err
            raise

    def _on_commit(created: GuildApplication, lifecycle_state: DbLifecycleState) -> None:
        sync_indexes_for_application(
            application=created,
            previous_thread_id=None,
            lifecycle_state=lifecycle_state,
        )

    return await run_application_transaction(
        operation=_write,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: get_active_applicant_index().invalidate_server(
            server_id=params.server_id,
            lifecycle_state=lifecycle_state,
        ),
        index_lock_server_id=params.server_id,
        idempotent=False,
        operation_name="guild_applications.create_draft",
    )


async def handle_attach_draft_thread(
    *,
    server_id: int,
    application_id: int,
    thread_id: int,
    curr_time: datetime,
    promote_to_open: bool = False,
    prereqs_launcher_message_id: int | None = None,
    questions_message_id: int | None = None,
    questions_revision_snapshot: int | None = None,
    questions_snapshot: Sequence[dict[str, Any]] | None = None,
    timezone_snapshot: str | None = None,
    transcript_filename: str | None = None,
    questions_answers_snapshot: Sequence[dict[str, Any]] | None = None,
    thread_status_message_id: int | None = None,
) -> GuildApplication | None:
    """Attaches a thread to a threadless `draft`, optionally promoting it directly to `open`."""
    params = AttachDraftThreadInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "thread_id": thread_id,
            "curr_time": curr_time,
            "promote_to_open": promote_to_open,
            "prereqs_launcher_message_id": prereqs_launcher_message_id,
            "questions_message_id": questions_message_id,
            "questions_revision_snapshot": questions_revision_snapshot,
            "questions_snapshot": questions_snapshot,
            "timezone_snapshot": timezone_snapshot,
            "transcript_filename": transcript_filename,
            "questions_answers_snapshot": questions_answers_snapshot,
            "thread_status_message_id": thread_status_message_id,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status != GuildApplicationStatus.DRAFT or app.thread_id is not None:
            return None

        app.thread_id = params.thread_id
        app.last_activity_at = params.curr_time
        app.updated_at = params.curr_time
        if params.prereqs_launcher_message_id is not None:
            app.prereqs_launcher_message_id = params.prereqs_launcher_message_id
        if params.questions_message_id is not None:
            app.questions_message_id = params.questions_message_id
        if params.questions_revision_snapshot is not None:
            app.questions_revision_snapshot = params.questions_revision_snapshot
        if params.questions_snapshot is not None:
            app.questions_snapshot = params.questions_snapshot
        if params.timezone_snapshot is not None:
            app.timezone_snapshot = params.timezone_snapshot
        if params.transcript_filename is not None:
            app.transcript_filename = params.transcript_filename
        if params.questions_answers_snapshot is not None:
            app.questions_answers_snapshot = params.questions_answers_snapshot
        if params.thread_status_message_id is not None:
            app.thread_status_message_id = params.thread_status_message_id

        if params.promote_to_open:
            app.status = GuildApplicationStatus.OPEN
            app.draft_step = None
            app.submitted_at = params.curr_time
            app.last_keepalive_at = params.curr_time
            app.card_revision += 1

        try:
            await session.flush()
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_guild_apps_thread_id"):
                raise GuildApplicationThreadAlreadyAssignedError(thread_id=params.thread_id) from err
            raise
        return app

    def _on_commit(updated: GuildApplication | None, lifecycle_state: DbLifecycleState) -> None:
        if updated is not None:
            sync_indexes_for_application(
                application=updated,
                previous_thread_id=None,
                lifecycle_state=lifecycle_state,
            )

    return await run_application_transaction(
        operation=_write,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: invalidate_application_indexes(
            server_id=params.server_id,
            application_id=params.application_id,
            lifecycle_state=lifecycle_state,
            thread_ids=(params.thread_id,),
        ),
        index_lock_server_id=params.server_id,
        idempotent=False,
        operation_name="guild_applications.attach_draft_thread",
    )


async def handle_update_draft_progress(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    touch_activity: bool = True,
    draft_step: GuildApplicationDraftStep | str | UnsetType | None = UNSET,
    timezone_confirmed: bool | UnsetType = UNSET,
    character_confirmed: bool | UnsetType = UNSET,
    preferred_name_confirmed: bool | UnsetType = UNSET,
    prereqs_launcher_message_id: int | UnsetType | None = UNSET,
    questions_revision_snapshot: int | UnsetType | None = UNSET,
    questions_snapshot: Sequence[dict[str, Any]] | UnsetType | None = UNSET,
    questions_message_id: int | UnsetType | None = UNSET,
    timezone_snapshot: str | UnsetType | None = UNSET,
    character_snapshot: dict[str, Any] | UnsetType | None = UNSET,
    preferred_name_snapshot: str | UnsetType | None = UNSET,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Applies partial prerequisite or step updates while an application remains in `draft`."""
    params = UpdateDraftProgressInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "curr_time": curr_time,
            "touch_activity": touch_activity,
            "draft_step": draft_step,
            "timezone_confirmed": timezone_confirmed,
            "character_confirmed": character_confirmed,
            "preferred_name_confirmed": preferred_name_confirmed,
            "prereqs_launcher_message_id": prereqs_launcher_message_id,
            "questions_revision_snapshot": questions_revision_snapshot,
            "questions_snapshot": questions_snapshot,
            "questions_message_id": questions_message_id,
            "timezone_snapshot": timezone_snapshot,
            "character_snapshot": character_snapshot,
            "preferred_name_snapshot": preferred_name_snapshot,
            "applicant_username_snapshot": applicant_username_snapshot,
            "applicant_display_name_snapshot": applicant_display_name_snapshot,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status != GuildApplicationStatus.DRAFT:
            return None

        apply_unset_fields(
            target=app,
            source=params,
            field_names=(
                "draft_step",
                "timezone_confirmed",
                "character_confirmed",
                "preferred_name_confirmed",
                "prereqs_launcher_message_id",
                "questions_revision_snapshot",
                "questions_snapshot",
                "questions_message_id",
                "timezone_snapshot",
                "character_snapshot",
                "preferred_name_snapshot",
                "applicant_username_snapshot",
                "applicant_display_name_snapshot",
            ),
        )
        if params.touch_activity:
            app.last_activity_at = params.curr_time
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=True,
        operation_name="guild_applications.update_draft_progress",
    )


async def handle_submit_draft_application(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    questions_answers_snapshot: Sequence[dict[str, Any]] | None = None,
    transcript_filename: str | None = None,
    timezone_snapshot: str | UnsetType | None = UNSET,
    character_snapshot: dict[str, Any] | UnsetType | None = UNSET,
    preferred_name_snapshot: str | UnsetType | None = UNSET,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Transitions a `draft` application to `open`, initializing keepalive and bumping `card_revision`."""
    params = SubmitDraftApplicationInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "curr_time": curr_time,
            "questions_answers_snapshot": questions_answers_snapshot,
            "transcript_filename": transcript_filename,
            "timezone_snapshot": timezone_snapshot,
            "character_snapshot": character_snapshot,
            "preferred_name_snapshot": preferred_name_snapshot,
            "applicant_username_snapshot": applicant_username_snapshot,
            "applicant_display_name_snapshot": applicant_display_name_snapshot,
            "thread_status_message_id": thread_status_message_id,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status != GuildApplicationStatus.DRAFT:
            return None

        app.status = GuildApplicationStatus.OPEN
        app.draft_step = None
        app.submitted_at = params.curr_time
        app.last_keepalive_at = params.curr_time
        app.last_activity_at = params.curr_time
        app.card_revision += 1
        app.updated_at = params.curr_time
        if params.questions_answers_snapshot is not None:
            app.questions_answers_snapshot = params.questions_answers_snapshot
        if params.transcript_filename is not None:
            app.transcript_filename = params.transcript_filename
        apply_unset_fields(
            target=app,
            source=params,
            field_names=(
                "timezone_snapshot",
                "character_snapshot",
                "preferred_name_snapshot",
                "applicant_username_snapshot",
                "applicant_display_name_snapshot",
                "thread_status_message_id",
            ),
        )
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.submit_draft",
    )


async def handle_set_application_edit_prompt(
    *,
    server_id: int,
    application_id: int,
    edit_prompt_message_id: int | None,
    curr_time: datetime,
    expected_edit_prompt_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Sets or clears the active post-submission `Edit Answers` prompt pointer on a submitted row."""
    params = SetApplicationEditPromptInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "edit_prompt_message_id": edit_prompt_message_id,
            "curr_time": curr_time,
            "expected_edit_prompt_message_id": expected_edit_prompt_message_id,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES:
            return None
        # Refuse opening a new edit prompt on unsubmitted manual waitlist rows (clearing remains allowed).
        if params.edit_prompt_message_id is not None and app.submitted_at is None:
            return None
        if (
            not isinstance(params.expected_edit_prompt_message_id, UnsetType)
            and app.edit_prompt_message_id != params.expected_edit_prompt_message_id
        ):
            return None

        app.edit_prompt_message_id = params.edit_prompt_message_id
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        # Only unguarded writes are safely retryable across commit-phase connection drops.
        idempotent=isinstance(params.expected_edit_prompt_message_id, UnsetType),
        operation_name="guild_applications.set_edit_prompt",
    )


async def handle_update_submitted_answers(
    *,
    server_id: int,
    application_id: int,
    expected_edit_prompt_message_id: int,
    questions_answers_snapshot: Sequence[dict[str, Any]],
    curr_time: datetime,
    require_open_thread: bool = True,
    transcript_filename: str | UnsetType | None = UNSET,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Saves revised answers guarded by `edit_prompt_message_id`, clears prompt, and bumps `card_revision`."""
    params = UpdateSubmittedAnswersInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "expected_edit_prompt_message_id": expected_edit_prompt_message_id,
            "questions_answers_snapshot": questions_answers_snapshot,
            "curr_time": curr_time,
            "require_open_thread": require_open_thread,
            "transcript_filename": transcript_filename,
            "applicant_username_snapshot": applicant_username_snapshot,
            "applicant_display_name_snapshot": applicant_display_name_snapshot,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES:
            return None
        if app.submitted_at is None:
            return None
        if app.edit_prompt_message_id != params.expected_edit_prompt_message_id:
            return None
        if params.require_open_thread and app.thread_id is None:
            return None

        app.questions_answers_snapshot = params.questions_answers_snapshot
        app.edit_prompt_message_id = None
        app.answers_edited_at = params.curr_time
        app.last_activity_at = params.curr_time
        app.card_revision += 1
        app.card_resend_pending = True
        app.updated_at = params.curr_time
        apply_unset_fields(
            target=app,
            source=params,
            field_names=(
                "transcript_filename",
                "applicant_username_snapshot",
                "applicant_display_name_snapshot",
            ),
        )
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.update_submitted_answers",
    )
