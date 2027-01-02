"""Terminal resolution mutation handlers (accept, bypass, reject, cancel) for guild applications."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.errors import is_foreign_key_violation
from data.guild_applications import executors, mutation_executors
from data.guild_applications.application_mutations.common import (
    apply_unset_fields,
    invalidate_application_indexes,
    lock_guild_and_application,
    run_application_transaction,
    sync_indexes_for_application,
)
from data.guild_applications.errors import (
    ActiveGuildApplicationExistsError,
    GuildApplicationGuildConfigNotFoundError,
)
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutation_validators import (
    AcceptGuildApplicationInput,
    CancelGuildApplicationInput,
    CreateBypassedAcceptedApplicationInput,
    RejectGuildApplicationInput,
)
from data.guild_applications.types import ResolveApplicationResult
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    WAITLIST_GUILD_APPLICATION_STATUSES,
    GuildApplicationResolutionReason,
    GuildApplicationStatus,
)
from domain.guild_applications.models import WaitlistPositionShift
from utils.types import UNSET, UnsetType


async def handle_accept_guild_application(
    *,
    server_id: int,
    application_id: int,
    resolved_by_user_id: int,
    curr_time: datetime,
    admin_note: str | None = None,
    is_bypassed: bool = False,
    resolution_reason: GuildApplicationResolutionReason | str | None = None,
    thread_delete_after: datetime | None = None,
    thread_deleted_at: datetime | None = None,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = ACTIVE_GUILD_APPLICATION_STATUSES,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
) -> ResolveApplicationResult | None:
    """Transitions an active application to `accepted`, compacting the waitlist if needed."""
    params = AcceptGuildApplicationInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "resolved_by_user_id": resolved_by_user_id,
            "curr_time": curr_time,
            "admin_note": admin_note,
            "is_bypassed": is_bypassed,
            "resolution_reason": resolution_reason,
            "thread_delete_after": thread_delete_after,
            "thread_deleted_at": thread_deleted_at,
            "allowed_statuses": allowed_statuses,
            "applicant_username_snapshot": applicant_username_snapshot,
            "applicant_display_name_snapshot": applicant_display_name_snapshot,
        }
    )

    async def _write(session: AsyncSession) -> ResolveApplicationResult | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in params.allowed_statuses:
            return None

        previous_status = app.status
        previous_position = app.waitlist_position
        app.status = GuildApplicationStatus.ACCEPTED
        app.draft_step = None
        app.waitlist_position = None
        app.edit_prompt_message_id = None
        app.card_resend_pending = False
        app.resolved_at = params.curr_time
        app.resolved_by_user_id = params.resolved_by_user_id
        app.resolution_reason = (
            params.resolution_reason
            if params.resolution_reason is not None
            else (GuildApplicationResolutionReason.BYPASSED if params.is_bypassed else None)
        )
        app.admin_note = params.admin_note
        app.is_bypassed = params.is_bypassed
        # Avoid indexing a non-null thread_delete_after when no thread exists (e.g. concurrent thread deletion).
        app.thread_delete_after = params.thread_delete_after if app.thread_id is not None else None
        app.thread_deleted_at = params.thread_deleted_at
        app.card_revision += 1
        app.updated_at = params.curr_time
        apply_unset_fields(
            target=app,
            source=params,
            field_names=("applicant_username_snapshot", "applicant_display_name_snapshot"),
        )
        # Flush the full terminal state BEFORE compacting so ck_guild_applications_waitlist_position_status holds.
        await session.flush()

        shifts: tuple[WaitlistPositionShift, ...] = ()
        if previous_status in WAITLIST_GUILD_APPLICATION_STATUSES and previous_position is not None:
            shifts = await mutation_executors.compact_waitlist_after_removal(
                session=session,
                server_id=app.server_id,
                world=app.world,
                normalized_guild_name=app.normalized_guild_name,
                removed_position=previous_position,
                curr_time=params.curr_time,
            )
        return ResolveApplicationResult(
            application=app,
            previous_status=previous_status,
            previous_waitlist_position=previous_position,
            compacted_waitlist_shifts=shifts,
        )

    def _on_commit(result: ResolveApplicationResult | None, lifecycle_state: DbLifecycleState) -> None:
        if result is not None:
            sync_indexes_for_application(
                application=result.application,
                previous_thread_id=result.application.thread_id,
                lifecycle_state=lifecycle_state,
            )

    return await run_application_transaction(
        operation=_write,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: invalidate_application_indexes(
            server_id=params.server_id,
            application_id=params.application_id,
            lifecycle_state=lifecycle_state,
        ),
        index_lock_server_id=params.server_id,
        idempotent=False,
        operation_name="guild_applications.accept",
    )


async def handle_create_bypassed_accepted_application(
    *,
    guild_config_id: int,
    server_id: int,
    normalized_guild_name: str,
    guild_name_snapshot: str,
    applicant_user_id: int,
    resolved_by_user_id: int,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    admin_note: str | None = None,
    timezone_snapshot: str | None = None,
    applicant_username_snapshot: str | None = None,
    applicant_display_name_snapshot: str | None = None,
) -> GuildApplication:
    """Inserts a terminal bypassed `accepted` record when no active application exists."""
    params = CreateBypassedAcceptedApplicationInput.model_validate(
        {
            "guild_config_id": guild_config_id,
            "server_id": server_id,
            "normalized_guild_name": normalized_guild_name,
            "guild_name_snapshot": guild_name_snapshot,
            "applicant_user_id": applicant_user_id,
            "resolved_by_user_id": resolved_by_user_id,
            "curr_time": curr_time,
            "world": world,
            "admin_note": admin_note,
            "timezone_snapshot": timezone_snapshot,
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
        existing_active = await executors.select_active_guild_application(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
            applicant_user_id=params.applicant_user_id,
        )
        if existing_active is not None:
            raise ActiveGuildApplicationExistsError(
                server_id=params.server_id,
                world=params.world,
                normalized_guild_name=params.normalized_guild_name,
                applicant_user_id=params.applicant_user_id,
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
            "status": GuildApplicationStatus.ACCEPTED,
            "draft_step": None,
            "timezone_snapshot": params.timezone_snapshot,
            "resolved_at": params.curr_time,
            "resolved_by_user_id": params.resolved_by_user_id,
            "resolution_reason": GuildApplicationResolutionReason.BYPASSED,
            "admin_note": params.admin_note,
            "is_bypassed": True,
            "thread_id": None,
            "thread_delete_after": None,
            "thread_deleted_at": params.curr_time,
            "card_revision": 1,
            "last_activity_at": params.curr_time,
            "created_at": params.curr_time,
            "updated_at": params.curr_time,
        }
        try:
            return await mutation_executors.insert_guild_application_row(session=session, values=values)
        except IntegrityError as err:
            if is_foreign_key_violation(exc=err, constraint_name="fk_guild_applications_guild_config_id"):
                raise GuildApplicationGuildConfigNotFoundError(
                    guild_config_id=params.guild_config_id,
                    server_id=params.server_id,
                    world=params.world,
                    normalized_guild_name=params.normalized_guild_name,
                ) from err
            raise

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.create_bypassed_accepted",
    )


async def handle_reject_guild_application(
    *,
    server_id: int,
    application_id: int,
    resolved_by_user_id: int,
    admin_note: str,
    curr_time: datetime,
    rejection_message_override: str | None = None,
    thread_delete_after: datetime | None = None,
    thread_deleted_at: datetime | None = None,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
) -> ResolveApplicationResult | None:
    """Transitions an active application to `rejected` with required internal `admin_note`."""
    params = RejectGuildApplicationInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "resolved_by_user_id": resolved_by_user_id,
            "admin_note": admin_note,
            "curr_time": curr_time,
            "rejection_message_override": rejection_message_override,
            "thread_delete_after": thread_delete_after,
            "thread_deleted_at": thread_deleted_at,
            "allowed_statuses": allowed_statuses,
        }
    )

    async def _write(session: AsyncSession) -> ResolveApplicationResult | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in params.allowed_statuses:
            return None

        previous_status = app.status
        previous_position = app.waitlist_position
        app.status = GuildApplicationStatus.REJECTED
        app.draft_step = None
        app.waitlist_position = None
        app.edit_prompt_message_id = None
        app.card_resend_pending = False
        app.resolved_at = params.curr_time
        app.resolved_by_user_id = params.resolved_by_user_id
        app.admin_note = params.admin_note
        app.rejection_message_override = params.rejection_message_override
        # Avoid indexing a non-null thread_delete_after when no thread exists (e.g. concurrent thread deletion).
        app.thread_delete_after = params.thread_delete_after if app.thread_id is not None else None
        app.thread_deleted_at = params.thread_deleted_at
        app.card_revision += 1
        app.updated_at = params.curr_time
        # Flush the full terminal state BEFORE compacting so ck_guild_applications_waitlist_position_status holds.
        await session.flush()

        shifts: tuple[WaitlistPositionShift, ...] = ()
        if previous_status in WAITLIST_GUILD_APPLICATION_STATUSES and previous_position is not None:
            shifts = await mutation_executors.compact_waitlist_after_removal(
                session=session,
                server_id=app.server_id,
                world=app.world,
                normalized_guild_name=app.normalized_guild_name,
                removed_position=previous_position,
                curr_time=params.curr_time,
            )
        return ResolveApplicationResult(
            application=app,
            previous_status=previous_status,
            previous_waitlist_position=previous_position,
            compacted_waitlist_shifts=shifts,
        )

    def _on_commit(result: ResolveApplicationResult | None, lifecycle_state: DbLifecycleState) -> None:
        if result is not None:
            sync_indexes_for_application(
                application=result.application,
                previous_thread_id=result.application.thread_id,
                lifecycle_state=lifecycle_state,
            )

    return await run_application_transaction(
        operation=_write,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: invalidate_application_indexes(
            server_id=params.server_id,
            application_id=params.application_id,
            lifecycle_state=lifecycle_state,
        ),
        index_lock_server_id=params.server_id,
        idempotent=False,
        operation_name="guild_applications.reject",
    )


async def handle_cancel_guild_application(
    *,
    server_id: int,
    application_id: int,
    resolution_reason: GuildApplicationResolutionReason | str,
    curr_time: datetime,
    resolved_by_user_id: int | None = None,
    thread_deleted_at: datetime | None = None,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = ACTIVE_GUILD_APPLICATION_STATUSES,
) -> ResolveApplicationResult | None:
    """Transitions an active application to `user_cancelled`, compacting waitlist and evicting indexes."""
    params = CancelGuildApplicationInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "resolution_reason": resolution_reason,
            "curr_time": curr_time,
            "resolved_by_user_id": resolved_by_user_id,
            "thread_deleted_at": thread_deleted_at,
            "allowed_statuses": allowed_statuses,
        }
    )

    async def _write(session: AsyncSession) -> ResolveApplicationResult | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in params.allowed_statuses:
            return None

        previous_status = app.status
        previous_position = app.waitlist_position
        app.status = GuildApplicationStatus.USER_CANCELLED
        app.draft_step = None
        app.waitlist_position = None
        app.edit_prompt_message_id = None
        app.card_resend_pending = False
        app.resolved_at = params.curr_time
        app.resolved_by_user_id = params.resolved_by_user_id
        app.resolution_reason = params.resolution_reason
        app.thread_delete_after = None
        app.thread_deleted_at = params.thread_deleted_at
        app.card_revision += 1
        app.updated_at = params.curr_time
        # Flush the full terminal state BEFORE compacting so ck_guild_applications_waitlist_position_status holds.
        await session.flush()

        shifts: tuple[WaitlistPositionShift, ...] = ()
        if previous_status in WAITLIST_GUILD_APPLICATION_STATUSES and previous_position is not None:
            shifts = await mutation_executors.compact_waitlist_after_removal(
                session=session,
                server_id=app.server_id,
                world=app.world,
                normalized_guild_name=app.normalized_guild_name,
                removed_position=previous_position,
                curr_time=params.curr_time,
            )
        return ResolveApplicationResult(
            application=app,
            previous_status=previous_status,
            previous_waitlist_position=previous_position,
            compacted_waitlist_shifts=shifts,
        )

    def _on_commit(result: ResolveApplicationResult | None, lifecycle_state: DbLifecycleState) -> None:
        if result is not None:
            sync_indexes_for_application(
                application=result.application,
                previous_thread_id=result.application.thread_id,
                lifecycle_state=lifecycle_state,
            )

    return await run_application_transaction(
        operation=_write,
        on_commit=_on_commit,
        on_ambiguous_error=lambda lifecycle_state: invalidate_application_indexes(
            server_id=params.server_id,
            application_id=params.application_id,
            lifecycle_state=lifecycle_state,
        ),
        index_lock_server_id=params.server_id,
        idempotent=False,
        operation_name="guild_applications.cancel",
    )
