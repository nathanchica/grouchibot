"""Card delivery, thread message pointer, activity/keepalive, and removal-cleanup mutation handlers."""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from data.guild_applications.application_mutations.common import (
    apply_unset_fields,
    lock_guild_and_application,
    run_application_transaction,
)
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutation_validators import (
    ClearRemovalCardCleanupInput,
    ClearRemovalThreadCleanupInput,
    ClearRemovalWaitlistRoleCleanupInput,
    ExtendWaitlistThreadDeleteAfterInput,
    RecordApplicationActivityInput,
    RecordApplicationKeepaliveInput,
    UpdateApplicationCardDeliveryInput,
    UpdateApplicationThreadMessagesInput,
)
from domain.guild_applications.constants import GuildApplicationStatus
from utils.types import UNSET, UnsetType


async def handle_update_application_card_delivery(
    *,
    server_id: int,
    application_id: int,
    expected_card_revision: int,
    card_channel_id: int | None,
    card_message_id: int | None,
    curr_time: datetime,
    clear_removal_card_cleanup_pending: bool = False,
    clear_card_resend_pending: bool = False,
) -> GuildApplication | None:
    """Persists delivered card pointers only when `card_revision` still matches `expected_card_revision`."""
    params = UpdateApplicationCardDeliveryInput(
        server_id=server_id,
        application_id=application_id,
        expected_card_revision=expected_card_revision,
        card_channel_id=card_channel_id,
        card_message_id=card_message_id,
        curr_time=curr_time,
        clear_removal_card_cleanup_pending=clear_removal_card_cleanup_pending,
        clear_card_resend_pending=clear_card_resend_pending,
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.card_revision != params.expected_card_revision:
            return None

        app.card_channel_id = params.card_channel_id
        app.card_message_id = params.card_message_id
        if params.clear_removal_card_cleanup_pending and app.status == GuildApplicationStatus.GUILD_REMOVED:
            app.removal_card_cleanup_pending = False
        if params.clear_card_resend_pending:
            app.card_resend_pending = False
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        # CAS mutation: a commit-phase drop followed by a concurrent revision bump must not return None.
        idempotent=False,
        operation_name="guild_applications.update_card_delivery",
    )


async def handle_update_application_thread_messages(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    expected_status: GuildApplicationStatus | str | None = None,
    expected_thread_id: int | UnsetType | None = UNSET,
    prereqs_launcher_message_id: int | UnsetType | None = UNSET,
    questions_message_id: int | UnsetType | None = UNSET,
    edit_prompt_message_id: int | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
    waitlist_prompt_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Updates tracked Discord message pointers inside an application's thread with optional guards."""
    params = UpdateApplicationThreadMessagesInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "curr_time": curr_time,
            "expected_status": expected_status,
            "expected_thread_id": expected_thread_id,
            "prereqs_launcher_message_id": prereqs_launcher_message_id,
            "questions_message_id": questions_message_id,
            "edit_prompt_message_id": edit_prompt_message_id,
            "thread_status_message_id": thread_status_message_id,
            "waitlist_prompt_message_id": waitlist_prompt_message_id,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None:
            return None
        if params.expected_status is not None and app.status != params.expected_status:
            return None
        if not isinstance(params.expected_thread_id, UnsetType) and app.thread_id != params.expected_thread_id:
            return None

        apply_unset_fields(
            target=app,
            source=params,
            field_names=(
                "prereqs_launcher_message_id",
                "questions_message_id",
                "edit_prompt_message_id",
                "thread_status_message_id",
                "waitlist_prompt_message_id",
            ),
        )
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        # Only unguarded writes are safely retryable across commit-phase connection drops.
        idempotent=(params.expected_status is None and isinstance(params.expected_thread_id, UnsetType)),
        operation_name="guild_applications.update_thread_messages",
    )


async def handle_record_application_activity(
    *,
    server_id: int,
    application_id: int,
    activity_at: datetime,
    curr_time: datetime,
) -> GuildApplication | None:
    """Monotonically advances `last_activity_at` to `max(existing, activity_at)`."""
    params = RecordApplicationActivityInput(
        server_id=server_id,
        application_id=application_id,
        activity_at=activity_at,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None:
            return None
        if params.activity_at > app.last_activity_at:
            app.last_activity_at = params.activity_at
            app.updated_at = params.curr_time
            await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=True,
        operation_name="guild_applications.record_activity",
    )


async def handle_extend_waitlist_thread_delete_after(
    *,
    server_id: int,
    application_id: int,
    expected_thread_id: int,
    last_activity_at: datetime,
    thread_delete_after: datetime,
    curr_time: datetime,
) -> GuildApplication | None:
    """Monotonically extends `last_activity_at` and `thread_delete_after` on a `waitlisted` thread."""
    params = ExtendWaitlistThreadDeleteAfterInput(
        server_id=server_id,
        application_id=application_id,
        expected_thread_id=expected_thread_id,
        last_activity_at=last_activity_at,
        thread_delete_after=thread_delete_after,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status != GuildApplicationStatus.WAITLISTED or app.thread_id != params.expected_thread_id:
            return None

        changed = False
        if params.last_activity_at > app.last_activity_at:
            app.last_activity_at = params.last_activity_at
            changed = True
        if app.thread_delete_after is None or params.thread_delete_after > app.thread_delete_after:
            app.thread_delete_after = params.thread_delete_after
            changed = True
        if changed:
            app.updated_at = params.curr_time
            await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=True,
        operation_name="guild_applications.extend_waitlist_thread_delete_after",
    )


async def handle_record_application_keepalive(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Updates `last_keepalive_at` on an `open` application after a keepalive ping is delivered."""
    params = RecordApplicationKeepaliveInput(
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
        if app is None or app.status != GuildApplicationStatus.OPEN:
            return None
        app.last_keepalive_at = params.curr_time
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=True,
        operation_name="guild_applications.record_keepalive",
    )


async def handle_clear_removal_card_cleanup(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    card_channel_id: int | UnsetType | None = UNSET,
    card_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Clears `removal_card_cleanup_pending` on a `guild_removed` row and optionally updates card pointers."""
    params = ClearRemovalCardCleanupInput.model_validate(
        {
            "server_id": server_id,
            "application_id": application_id,
            "curr_time": curr_time,
            "card_channel_id": card_channel_id,
            "card_message_id": card_message_id,
        }
    )

    async def _write(session: AsyncSession) -> GuildApplication | None:
        app = await lock_guild_and_application(
            session=session,
            server_id=params.server_id,
            application_id=params.application_id,
        )
        if app is None or app.status != GuildApplicationStatus.GUILD_REMOVED or not app.removal_card_cleanup_pending:
            return None
        app.removal_card_cleanup_pending = False
        apply_unset_fields(
            target=app,
            source=params,
            field_names=("card_channel_id", "card_message_id"),
        )
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.clear_removal_card_cleanup",
    )


async def handle_clear_removal_thread_cleanup(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Clears `removal_thread_cleanup_pending` on a `guild_removed` row after notice delivery or terminal error."""
    params = ClearRemovalThreadCleanupInput(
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
        if app is None or app.status != GuildApplicationStatus.GUILD_REMOVED or not app.removal_thread_cleanup_pending:
            return None
        app.removal_thread_cleanup_pending = False
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.clear_removal_thread_cleanup",
    )


async def handle_clear_removal_waitlist_role_cleanup(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Clears `removal_waitlist_role_cleanup_pending` on a `guild_removed` row after role reconciliation."""
    params = ClearRemovalWaitlistRoleCleanupInput(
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
            or app.status != GuildApplicationStatus.GUILD_REMOVED
            or not app.removal_waitlist_role_cleanup_pending
        ):
            return None
        app.removal_waitlist_role_cleanup_pending = False
        app.updated_at = params.curr_time
        await session.flush()
        return app

    return await run_application_transaction(
        operation=_write,
        on_commit=lambda _result, _state: None,
        idempotent=False,
        operation_name="guild_applications.clear_removal_waitlist_role_cleanup",
    )
