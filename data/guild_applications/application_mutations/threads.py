"""Thread recovery, clearing, deletion, and decision-thread binding mutation handlers."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.errors import is_unique_violation
from data.guild_applications import executors
from data.guild_applications.application_mutations.common import (
    apply_unset_fields,
    invalidate_application_indexes,
    lock_guild_and_application,
    run_application_transaction,
    sync_indexes_for_application,
)
from data.guild_applications.errors import GuildApplicationThreadAlreadyAssignedError
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutation_validators import (
    AttachDecisionThreadInput,
    AttachWaitlistChatThreadInput,
    ClearActiveApplicationThreadInput,
    MarkApplicationThreadDeletedInput,
    RecoverApplicationThreadInput,
)
from data.guild_applications.types import AttachDecisionThreadResult
from domain.guild_applications.constants import (
    RESOLVED_DECISION_GUILD_APPLICATION_STATUSES,
    SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    TERMINAL_GUILD_APPLICATION_STATUSES,
    GuildApplicationStatus,
)
from utils.types import UNSET, UnsetType


async def handle_recover_application_thread(
    *,
    server_id: int,
    application_id: int,
    expected_old_thread_id: int | None,
    new_thread_id: int,
    curr_time: datetime,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = (
        GuildApplicationStatus.OPEN,
        GuildApplicationStatus.WAITLIST_PENDING,
    ),
    questions_message_id: int | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
    waitlist_prompt_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Attaches a replacement private thread to an `open` or `waitlist_pending` app and updates `TrackedThreadIndex`."""
    params = RecoverApplicationThreadInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "expected_old_thread_id": expected_old_thread_id,
            "new_thread_id": new_thread_id,
            "curr_time": curr_time,
            "allowed_statuses": allowed_statuses,
            "questions_message_id": questions_message_id,
            "thread_status_message_id": thread_status_message_id,
            "waitlist_prompt_message_id": waitlist_prompt_message_id,
        }
    )

    async def _write(session: AsyncSession) -> tuple[GuildApplication, int | None] | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in params.allowed_statuses:
            return None
        if app.thread_id != params.expected_old_thread_id:
            return None

        previous_thread_id = app.thread_id
        app.thread_id = params.new_thread_id
        # Clear all message pointers from the deleted thread before applying any new IDs.
        app.prereqs_launcher_message_id = None
        app.questions_message_id = None
        app.edit_prompt_message_id = None
        app.thread_status_message_id = None
        app.waitlist_prompt_message_id = None
        app.last_keepalive_at = params.curr_time
        app.last_activity_at = params.curr_time
        app.card_revision += 1
        app.updated_at = params.curr_time
        apply_unset_fields(
            target=app,
            source=params,
            field_names=(
                "questions_message_id",
                "thread_status_message_id",
                "waitlist_prompt_message_id",
            ),
        )
        try:
            await session.flush()
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_guild_apps_thread_id"):
                raise GuildApplicationThreadAlreadyAssignedError(thread_id=params.new_thread_id) from err
            raise
        return app, previous_thread_id

    def _on_commit(
        result: tuple[GuildApplication, int | None] | None,
        lifecycle_state: DbLifecycleState,
    ) -> None:
        if result is not None:
            sync_indexes_for_application(
                application=result[0],
                previous_thread_id=result[1],
                lifecycle_state=lifecycle_state,
            )

    outcome = await run_application_transaction(
        operation=_write,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: invalidate_application_indexes(
            server_id=params.server_id,
            application_id=params.application_id,
            lifecycle_state=lifecycle_state,
            thread_ids=(params.expected_old_thread_id, params.new_thread_id),
        ),
        index_lock_server_id=params.server_id,
        idempotent=False,
        operation_name="guild_applications.recover_thread",
    )
    return None if outcome is None else outcome[0]


async def handle_clear_active_application_thread(
    *,
    server_id: int,
    application_id: int,
    expected_thread_id: int,
    curr_time: datetime,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    bump_card_revision: bool = False,
) -> GuildApplication | None:
    """Clears a deleted `thread_id` from an active submitted application while keeping it applicant-indexed."""
    params = ClearActiveApplicationThreadInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "expected_thread_id": expected_thread_id,
            "curr_time": curr_time,
            "allowed_statuses": allowed_statuses,
            "bump_card_revision": bump_card_revision,
        }
    )

    async def _write(session: AsyncSession) -> tuple[GuildApplication, int | None] | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in params.allowed_statuses or app.thread_id != params.expected_thread_id:
            return None

        previous_thread_id = app.thread_id
        app.thread_id = None
        # Clear thread_delete_after too so detaching a waitlisted thread satisfies thread_delete_after_status.
        app.thread_delete_after = None
        app.prereqs_launcher_message_id = None
        app.questions_message_id = None
        app.edit_prompt_message_id = None
        app.thread_status_message_id = None
        app.waitlist_prompt_message_id = None
        if params.bump_card_revision:
            app.card_revision += 1
        app.updated_at = params.curr_time
        await session.flush()
        return app, previous_thread_id

    def _on_commit(
        result: tuple[GuildApplication, int | None] | None,
        lifecycle_state: DbLifecycleState,
    ) -> None:
        if result is not None:
            sync_indexes_for_application(
                application=result[0],
                previous_thread_id=result[1],
                lifecycle_state=lifecycle_state,
            )

    outcome = await run_application_transaction(
        operation=_write,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: invalidate_application_indexes(
            server_id=params.server_id,
            application_id=params.application_id,
            lifecycle_state=lifecycle_state,
            thread_ids=(params.expected_thread_id,),
        ),
        index_lock_server_id=params.server_id,
        idempotent=False,
        operation_name="guild_applications.clear_active_thread",
    )
    return None if outcome is None else outcome[0]


async def handle_mark_application_thread_deleted(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    expected_thread_id: int | UnsetType | None = UNSET,
    bump_card_revision: bool = True,
) -> GuildApplication | None:
    """Marks a terminal application's thread deleted and evicts it from both lookup indexes."""
    params = MarkApplicationThreadDeletedInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "curr_time": curr_time,
            "expected_thread_id": expected_thread_id,
            "bump_card_revision": bump_card_revision,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in TERMINAL_GUILD_APPLICATION_STATUSES or app.thread_deleted_at is not None:
            return None
        if not isinstance(params.expected_thread_id, UnsetType) and app.thread_id != params.expected_thread_id:
            return None

        app.thread_deleted_at = params.curr_time
        app.thread_delete_after = None
        if params.bump_card_revision:
            app.card_revision += 1
        app.updated_at = params.curr_time
        await session.flush()
        return app

    def _on_commit(updated: GuildApplication | None, lifecycle_state: DbLifecycleState) -> None:
        if updated is not None:
            sync_indexes_for_application(
                application=updated,
                previous_thread_id=updated.thread_id,
                lifecycle_state=lifecycle_state,
            )

    invalidated_thread_ids: tuple[int | None, ...] = (
        () if isinstance(params.expected_thread_id, UnsetType) else (params.expected_thread_id,)
    )
    return await run_application_transaction(
        operation=_write,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: invalidate_application_indexes(
            server_id=params.server_id,
            application_id=params.application_id,
            lifecycle_state=lifecycle_state,
            thread_ids=invalidated_thread_ids,
        ),
        index_lock_server_id=params.server_id,
        idempotent=False,
        operation_name="guild_applications.mark_thread_deleted",
    )


async def handle_attach_decision_thread(
    *,
    server_id: int,
    application_id: int,
    thread_id: int,
    thread_delete_after: datetime,
    curr_time: datetime,
) -> AttachDecisionThreadResult | None:
    """Attaches a decision thread to a resolved row unless the applicant already re-applied."""
    params = AttachDecisionThreadInput(
        server_id=server_id,
        application_id=application_id,
        thread_id=thread_id,
        thread_delete_after=thread_delete_after,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> AttachDecisionThreadResult | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if (
            app is None
            or app.status not in RESOLVED_DECISION_GUILD_APPLICATION_STATUSES
            or app.thread_id is not None
            or app.thread_deleted_at is not None
        ):
            return None

        # Guard against a mid-flight re-apply: never attach a stale decision thread over an active application.
        newer_active = await executors.select_active_guild_application(
            session=session,
            server_id=app.server_id,
            world=app.world,
            normalized_guild_name=app.normalized_guild_name,
            applicant_user_id=app.applicant_user_id,
        )
        if newer_active is not None:
            app.thread_delete_after = None
            app.thread_deleted_at = params.curr_time
            app.updated_at = params.curr_time
            await session.flush()
            return AttachDecisionThreadResult(
                application=app,
                attached=False,
                blocked_by_reapply=True,
            )

        app.thread_id = params.thread_id
        app.thread_delete_after = params.thread_delete_after
        app.card_revision += 1
        app.updated_at = params.curr_time
        try:
            await session.flush()
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_guild_apps_thread_id"):
                raise GuildApplicationThreadAlreadyAssignedError(thread_id=params.thread_id) from err
            raise
        return AttachDecisionThreadResult(
            application=app,
            attached=True,
            blocked_by_reapply=False,
        )

    def _on_commit(result: AttachDecisionThreadResult | None, lifecycle_state: DbLifecycleState) -> None:
        if result is not None:
            sync_indexes_for_application(
                application=result.application,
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
        operation_name="guild_applications.attach_decision_thread",
    )


async def handle_attach_waitlist_chat_thread(
    *,
    server_id: int,
    application_id: int,
    thread_id: int,
    thread_delete_after: datetime,
    curr_time: datetime,
) -> GuildApplication | None:
    """Attaches an on-demand `Chat` thread to a threadless `waitlisted` row and registers it in lookup indexes."""
    params = AttachWaitlistChatThreadInput(
        server_id=server_id,
        application_id=application_id,
        thread_id=thread_id,
        thread_delete_after=thread_delete_after,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status != GuildApplicationStatus.WAITLISTED or app.thread_id is not None:
            return None

        app.thread_id = params.thread_id
        app.thread_delete_after = params.thread_delete_after
        app.last_activity_at = params.curr_time
        app.card_revision += 1
        app.updated_at = params.curr_time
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
        operation_name="guild_applications.attach_waitlist_chat_thread",
    )
