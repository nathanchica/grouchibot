"""Waitlist queue and reminder mutation handlers for guild applications."""

from datetime import datetime
from typing import Any

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.client import DbLifecycleState
from data.common.errors import is_foreign_key_violation, is_unique_violation
from data.guild_applications import executors, mutation_executors
from data.guild_applications.application_mutations.common import (
    apply_unset_fields,
    lock_guild_and_application,
    run_application_transaction,
    sync_indexes_for_application,
)
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.errors import (
    ActiveGuildApplicationExistsError,
    GuildApplicationGuildConfigNotFoundError,
    GuildApplicationWaitlistCapacityError,
    GuildApplicationWaitlistPositionError,
)
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutation_validators import (
    ConfirmApplicationWaitlistInput,
    CreateManualWaitlistApplicationInput,
    OfferApplicationWaitlistInput,
    RecordWaitlistReminderSentInput,
    ReorderGuildWaitlistInput,
    TransitionApplicationToManualWaitlistInput,
)
from data.guild_applications.types import ManualWaitlistResult, OfferWaitlistResult, ReorderWaitlistResult
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.guild_applications.constants import GUILD_APPLICATIONS_MAX_WAITLIST_SIZE, GuildApplicationStatus
from domain.guild_applications.models import WaitlistPositionShift
from utils.types import UNSET, UnsetType


async def handle_offer_application_waitlist(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    waitlist_prompt_message_id: int | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
) -> OfferWaitlistResult | None:
    """Moves an `open` application to `waitlist_pending` at the end of the guild waitlist."""
    params = OfferApplicationWaitlistInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "curr_time": curr_time,
            "waitlist_prompt_message_id": waitlist_prompt_message_id,
            "thread_status_message_id": thread_status_message_id,
        }
    )

    async def _write(session: AsyncSession) -> OfferWaitlistResult | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status != GuildApplicationStatus.OPEN:
            return None

        # Advisory lock is already held by lock_guild_and_application, so a scalar COUNT suffices.
        waitlist_count = await mutation_executors.count_guild_waitlist_rows(
            session=session,
            server_id=app.server_id,
            world=app.world,
            normalized_guild_name=app.normalized_guild_name,
        )
        if waitlist_count >= GUILD_APPLICATIONS_MAX_WAITLIST_SIZE:
            raise GuildApplicationWaitlistCapacityError(
                max_waitlist_size=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
                current_count=waitlist_count,
                requested_count=1,
            )

        new_total = waitlist_count + 1
        app.status = GuildApplicationStatus.WAITLIST_PENDING
        app.waitlist_position = new_total
        app.waitlist_offered_at = params.curr_time
        app.waitlist_reminder_sent_at = None
        app.last_keepalive_at = params.curr_time
        app.last_activity_at = params.curr_time
        app.card_revision += 1
        app.updated_at = params.curr_time
        apply_unset_fields(
            target=app,
            source=params,
            field_names=("waitlist_prompt_message_id", "thread_status_message_id"),
        )
        await session.flush()
        return OfferWaitlistResult(application=app, waitlist_total=new_total)

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.offer_waitlist",
    )


async def handle_confirm_application_waitlist(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    waitlist_prompt_message_id: int | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
    thread_delete_after: datetime | None = None,
    assigned_waitlist_role_id: int | None = None,
) -> GuildApplication | None:
    """Confirms a `waitlist_pending` application into `waitlisted` status."""
    params = ConfirmApplicationWaitlistInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "curr_time": curr_time,
            "waitlist_prompt_message_id": waitlist_prompt_message_id,
            "thread_status_message_id": thread_status_message_id,
            "thread_delete_after": thread_delete_after,
            "assigned_waitlist_role_id": assigned_waitlist_role_id,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status != GuildApplicationStatus.WAITLIST_PENDING:
            return None

        app.status = GuildApplicationStatus.WAITLISTED
        # Only arm the 7-day auto-delete timer when a thread is currently attached.
        app.thread_delete_after = params.thread_delete_after if app.thread_id is not None else None
        app.assigned_waitlist_role_id = params.assigned_waitlist_role_id
        app.last_activity_at = params.curr_time
        app.card_revision += 1
        app.updated_at = params.curr_time
        apply_unset_fields(
            target=app,
            source=params,
            field_names=("waitlist_prompt_message_id", "thread_status_message_id"),
        )
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.confirm_waitlist",
    )


async def handle_create_manual_waitlist_application(
    *,
    guild_config_id: int,
    server_id: int,
    normalized_guild_name: str,
    guild_name_snapshot: str,
    applicant_user_id: int,
    waitlist_added_by_user_id: int,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    waitlist_note: str | None = None,
    assigned_waitlist_role_id: int | None = None,
    timezone_snapshot: str | None = None,
    character_snapshot: dict[str, Any] | None = None,
    preferred_name_snapshot: str | None = None,
    applicant_username_snapshot: str | None = None,
    applicant_display_name_snapshot: str | None = None,
) -> ManualWaitlistResult:
    """Creates a threadless manual `waitlisted` application at the end of the guild waitlist."""
    params = CreateManualWaitlistApplicationInput.model_validate(
        {
            "guild_config_id": guild_config_id,
            "server_id": server_id,
            "normalized_guild_name": normalized_guild_name,
            "guild_name_snapshot": guild_name_snapshot,
            "applicant_user_id": applicant_user_id,
            "waitlist_added_by_user_id": waitlist_added_by_user_id,
            "curr_time": curr_time,
            "world": world,
            "waitlist_note": waitlist_note,
            "assigned_waitlist_role_id": assigned_waitlist_role_id,
            "timezone_snapshot": timezone_snapshot,
            "character_snapshot": character_snapshot,
            "preferred_name_snapshot": preferred_name_snapshot,
            "applicant_username_snapshot": applicant_username_snapshot,
            "applicant_display_name_snapshot": applicant_display_name_snapshot,
        }
    )

    async def _write(session: AsyncSession) -> ManualWaitlistResult:
        # Phase 1: Lock the guild scope and verify the parent guild config exists.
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

        # Phase 2: Check duplicate active membership before waitlist capacity so full queues report duplicates.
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

        # Phase 3: Enforce the per-guild waitlist cap before inserting at position N + 1.
        waitlist_count = await mutation_executors.count_guild_waitlist_rows(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )
        if waitlist_count >= GUILD_APPLICATIONS_MAX_WAITLIST_SIZE:
            raise GuildApplicationWaitlistCapacityError(
                max_waitlist_size=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
                current_count=waitlist_count,
                requested_count=1,
            )

        # Phase 4: Insert the threadless manual waitlisted record and translate unique/FK races.
        new_total = waitlist_count + 1
        values: dict[str, object] = {
            "guild_config_id": params.guild_config_id,
            "server_id": params.server_id,
            "world": params.world,
            "normalized_guild_name": params.normalized_guild_name,
            "guild_name_snapshot": params.guild_name_snapshot,
            "applicant_user_id": params.applicant_user_id,
            "applicant_username_snapshot": params.applicant_username_snapshot,
            "applicant_display_name_snapshot": params.applicant_display_name_snapshot,
            "status": GuildApplicationStatus.WAITLISTED,
            "draft_step": None,
            "waitlist_position": new_total,
            "waitlist_offered_at": params.curr_time,
            "is_manual_waitlist": True,
            "waitlist_added_by_user_id": params.waitlist_added_by_user_id,
            "waitlist_note": params.waitlist_note,
            "assigned_waitlist_role_id": params.assigned_waitlist_role_id,
            "timezone_snapshot": params.timezone_snapshot,
            "character_snapshot": params.character_snapshot,
            "preferred_name_snapshot": params.preferred_name_snapshot,
            "submitted_at": None,
            "thread_id": None,
            "thread_delete_after": None,
            "card_revision": 1,
            "last_activity_at": params.curr_time,
            "created_at": params.curr_time,
            "updated_at": params.curr_time,
        }
        try:
            created = await mutation_executors.insert_guild_application_row(session=session, values=values)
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
        return ManualWaitlistResult(application=created, waitlist_total=new_total, previous_status=None)

    def _on_commit(result: ManualWaitlistResult, lifecycle_state: DbLifecycleState) -> None:
        sync_indexes_for_application(
            application=result.application,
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
        operation_name="guild_applications.create_manual_waitlist",
    )


async def handle_transition_application_to_manual_waitlist(
    *,
    server_id: int,
    application_id: int,
    waitlist_added_by_user_id: int,
    curr_time: datetime,
    waitlist_note: str | None = None,
    assigned_waitlist_role_id: int | None = None,
    thread_delete_after: datetime | None = None,
    timezone_snapshot: str | UnsetType | None = UNSET,
    character_snapshot: dict[str, Any] | UnsetType | None = UNSET,
    preferred_name_snapshot: str | UnsetType | None = UNSET,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
) -> ManualWaitlistResult | None:
    """Moves an existing `draft` or `open` application directly into confirmed `waitlisted` status."""
    params = TransitionApplicationToManualWaitlistInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "waitlist_added_by_user_id": waitlist_added_by_user_id,
            "curr_time": curr_time,
            "waitlist_note": waitlist_note,
            "assigned_waitlist_role_id": assigned_waitlist_role_id,
            "thread_delete_after": thread_delete_after,
            "timezone_snapshot": timezone_snapshot,
            "character_snapshot": character_snapshot,
            "preferred_name_snapshot": preferred_name_snapshot,
            "applicant_username_snapshot": applicant_username_snapshot,
            "applicant_display_name_snapshot": applicant_display_name_snapshot,
        }
    )

    async def _write(session: AsyncSession) -> ManualWaitlistResult | None:
        # Phase 1: Lock the guild scope and row, accepting only draft or open applications.
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status not in (GuildApplicationStatus.DRAFT, GuildApplicationStatus.OPEN):
            return None

        # Phase 2: Enforce the per-guild waitlist cap before appending at position N + 1.
        waitlist_count = await mutation_executors.count_guild_waitlist_rows(
            session=session,
            server_id=app.server_id,
            world=app.world,
            normalized_guild_name=app.normalized_guild_name,
        )
        if waitlist_count >= GUILD_APPLICATIONS_MAX_WAITLIST_SIZE:
            raise GuildApplicationWaitlistCapacityError(
                max_waitlist_size=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
                current_count=waitlist_count,
                requested_count=1,
            )

        # Phase 3: Transition directly into confirmed waitlisted state and apply snapshot overrides.
        previous_status = app.status
        new_total = waitlist_count + 1
        app.status = GuildApplicationStatus.WAITLISTED
        app.draft_step = None
        app.edit_prompt_message_id = None
        app.waitlist_position = new_total
        app.waitlist_offered_at = params.curr_time
        app.waitlist_reminder_sent_at = None
        app.is_manual_waitlist = True
        app.waitlist_added_by_user_id = params.waitlist_added_by_user_id
        app.waitlist_note = params.waitlist_note
        app.assigned_waitlist_role_id = params.assigned_waitlist_role_id
        app.thread_delete_after = params.thread_delete_after if app.thread_id is not None else None
        app.last_activity_at = params.curr_time
        app.card_revision += 1
        app.updated_at = params.curr_time
        apply_unset_fields(
            target=app,
            source=params,
            field_names=(
                "timezone_snapshot",
                "character_snapshot",
                "preferred_name_snapshot",
                "applicant_username_snapshot",
                "applicant_display_name_snapshot",
            ),
        )
        await session.flush()
        return ManualWaitlistResult(
            application=app,
            waitlist_total=new_total,
            previous_status=previous_status,
        )

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.transition_manual_waitlist",
    )


async def handle_reorder_guild_waitlist(
    *,
    server_id: int,
    normalized_guild_name: str,
    application_id: int,
    new_position: int,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> ReorderWaitlistResult | None:
    """Moves a waitlisted application to `new_position` and shifts intermediate ranks in one SQL UPDATE."""
    params = ReorderGuildWaitlistInput(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        application_id=application_id,
        new_position=new_position,
        curr_time=curr_time,
        world=world,
    )

    async def _write(session: AsyncSession) -> ReorderWaitlistResult | None:
        await mutation_executors.lock_guild_applications_for_update(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )
        rows = await mutation_executors.select_guild_waitlist_positions_for_update(
            session=session,
            server_id=params.server_id,
            world=params.world,
            normalized_guild_name=params.normalized_guild_name,
        )
        total = len(rows)
        target_index = next((idx for idx, row in enumerate(rows) if row.application_id == params.application_id), None)
        if target_index is None:
            return None

        old_position = rows[target_index].waitlist_position
        if params.new_position > total:
            raise GuildApplicationWaitlistPositionError(
                requested_position=params.new_position,
                current_total=total,
            )

        if old_position == params.new_position:
            target_row = await executors.select_guild_application(
                session=session,
                application_id=params.application_id,
                server_id=params.server_id,
                for_update=False,
            )
            if target_row is None:
                # Raise so the transaction rolls back if the locked row unexpectedly disappears.
                raise NoResultFound(f"GuildApplication '{params.application_id}' missing after waitlist lock")
            return ReorderWaitlistResult(
                application=target_row,
                old_position=old_position,
                new_position=params.new_position,
                total=total,
                shifted_entries=(),
            )

        ordered_rows = list(rows)
        moved = ordered_rows.pop(target_index)
        ordered_rows.insert(params.new_position - 1, moved)

        positions_by_app_id: dict[int, int] = {}
        shifts: list[WaitlistPositionShift] = []
        for position, row in enumerate(ordered_rows, start=1):
            if row.waitlist_position == position:
                continue
            positions_by_app_id[row.application_id] = position
            # Include every row whose rank changed (matching domain.guild_applications.waitlist.reorder_waitlist).
            shifts.append(
                WaitlistPositionShift(
                    application_id=row.application_id,
                    status=row.status,
                    old_position=row.waitlist_position,
                    new_position=position,
                    thread_id=row.thread_id,
                    thread_status_message_id=row.thread_status_message_id,
                    waitlist_prompt_message_id=row.waitlist_prompt_message_id,
                )
            )

        await mutation_executors.apply_waitlist_positions_update(
            session=session,
            positions_by_app_id=positions_by_app_id,
            curr_time=params.curr_time,
        )
        # Load only the single moved ORM row after the bulk UPDATE so we avoid fetching JSONB for other rows.
        target_row = await executors.select_guild_application(
            session=session,
            application_id=params.application_id,
            server_id=params.server_id,
            for_update=False,
        )
        if target_row is None:
            # Raise so the transaction rolls back instead of committing a partial reorder state.
            raise NoResultFound(f"GuildApplication '{params.application_id}' missing after waitlist reorder")
        return ReorderWaitlistResult(
            application=target_row,
            old_position=old_position,
            new_position=params.new_position,
            total=total,
            shifted_entries=tuple(shifts),
        )

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.reorder_waitlist",
    )


async def handle_record_waitlist_reminder_sent(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Records Day-5 reminder delivery on a `waitlist_pending` application once."""
    params = RecordWaitlistReminderSentInput(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if (
            app is None
            or app.status != GuildApplicationStatus.WAITLIST_PENDING
            or app.waitlist_reminder_sent_at is not None
        ):
            return None
        app.waitlist_reminder_sent_at = params.curr_time
        app.last_keepalive_at = params.curr_time
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.record_waitlist_reminder",
    )
