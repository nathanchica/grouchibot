"""Unit tests for thread recovery, clearing, deletion, and decision-thread binding mutations."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from data import client
from data.guild_applications import executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.errors import GuildApplicationThreadAlreadyAssignedError
from data.guild_applications.mutations import (
    attach_decision_thread,
    attach_waitlist_chat_thread,
    clear_active_application_thread,
    mark_application_thread_deleted,
    recover_application_thread,
)
from domain.guild_applications.constants import GuildApplicationStatus
from tests.data.guild_applications.application_mutations.helpers import (
    LATER,
    NOW,
    make_app,
    make_failing_flush_session_ctx,
)
from tests.data.guild_applications.cache.helpers import make_index_row, make_thread
from tests.data.helpers import FakePGError


async def test_thread_recovery_clear_delete_and_decision_reapply_race(monkeypatch: pytest.MonkeyPatch):
    await get_tracked_thread_index().load_all(
        loader=AsyncMock(return_value=[make_thread(thread_id=700, server_id=100, application_id=10)])
    )
    await get_active_applicant_index().load_all(
        loader=AsyncMock(return_value=[make_index_row(application_id=10, server_id=100, applicant_user_id=200)])
    )

    open_app = make_app(
        app_id=10,
        status=GuildApplicationStatus.OPEN,
        thread_id=700,
        edit_prompt_message_id=555,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_app))
    recovered = await recover_application_thread(
        server_id=100,
        application_id=10,
        expected_old_thread_id=700,
        new_thread_id=705,
        curr_time=NOW,
    )
    assert recovered is not None
    assert recovered.thread_id == 705 and recovered.edit_prompt_message_id is None
    assert get_tracked_thread_index().peek_thread(thread_id=700) is None
    assert get_tracked_thread_index().peek_thread(thread_id=705) is not None

    # Duplicate thread_id translates cleanly.
    open_app_dup = make_app(app_id=10, status=GuildApplicationStatus.OPEN, thread_id=705)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_app_dup))
    monkeypatch.setattr(
        client,
        "get_transaction",
        make_failing_flush_session_ctx(
            IntegrityError(
                "stmt",
                {},
                FakePGError(sqlstate="23505", constraint_name="uq_guild_apps_thread_id"),
            )
        ),
    )
    with pytest.raises(GuildApplicationThreadAlreadyAssignedError):
        await recover_application_thread(
            server_id=100,
            application_id=10,
            expected_old_thread_id=705,
            new_thread_id=706,
            curr_time=NOW,
        )

    # Restore normal transaction for remaining assertions.
    normal_session = MagicMock()
    normal_session.flush = AsyncMock()
    tx_cm = MagicMock()
    tx_cm.__aenter__ = AsyncMock(return_value=None)
    tx_cm.__aexit__ = AsyncMock(return_value=False)
    normal_session.begin = MagicMock(return_value=tx_cm)

    @asynccontextmanager
    async def _normal_ctx() -> AsyncIterator[MagicMock]:
        yield normal_session

    monkeypatch.setattr(client, "get_transaction", _normal_ctx)
    # Reset ORM mock to simulate PostgreSQL rollback after the failed flush above.
    monkeypatch.setattr(
        executors,
        "select_guild_application",
        AsyncMock(return_value=make_app(app_id=10, status=GuildApplicationStatus.OPEN, thread_id=705)),
    )

    # Clear active thread removes from TrackedThreadIndex but keeps in ActiveApplicantIndex.
    cleared = await clear_active_application_thread(
        server_id=100,
        application_id=10,
        expected_thread_id=705,
        curr_time=NOW,
        bump_card_revision=True,
    )
    assert cleared is not None and cleared.thread_id is None and cleared.card_revision == 1
    assert get_tracked_thread_index().peek_thread(thread_id=705) is None
    assert get_active_applicant_index().peek_applicant_application_ids(
        server_id=100,
        applicant_user_id=200,
    ) == frozenset({10})

    # attach_decision_thread blocks when a newer active application exists.
    resolved_no_thread = make_app(app_id=10, status=GuildApplicationStatus.ACCEPTED, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=resolved_no_thread))
    monkeypatch.setattr(
        executors,
        "select_active_guild_application",
        AsyncMock(return_value=make_app(app_id=99, status=GuildApplicationStatus.DRAFT)),
    )
    blocked = await attach_decision_thread(
        server_id=100,
        application_id=10,
        thread_id=900,
        thread_delete_after=LATER,
        curr_time=NOW,
    )
    assert blocked is not None and blocked.attached is False and blocked.blocked_by_reapply is True
    assert blocked.application.thread_deleted_at == NOW

    # When no newer active app exists, thread attaches and indexes both caches.
    resolved_no_thread2 = make_app(app_id=10, status=GuildApplicationStatus.REJECTED, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=resolved_no_thread2))
    monkeypatch.setattr(executors, "select_active_guild_application", AsyncMock(return_value=None))
    attached = await attach_decision_thread(
        server_id=100,
        application_id=10,
        thread_id=901,
        thread_delete_after=LATER,
        curr_time=NOW,
    )
    assert attached is not None and attached.attached is True
    assert get_tracked_thread_index().peek_thread(thread_id=901) is not None

    # mark_application_thread_deleted evicts from both indexes.
    deleted = await mark_application_thread_deleted(
        server_id=100,
        application_id=10,
        curr_time=NOW,
        expected_thread_id=901,
    )
    assert deleted is not None and deleted.thread_deleted_at == NOW
    assert get_tracked_thread_index().peek_thread(thread_id=901) is None
    assert (
        get_active_applicant_index().peek_applicant_application_ids(
            server_id=100,
            applicant_user_id=200,
        )
        == frozenset()
    )


async def test_attach_decision_thread_guards_and_unique_violation(monkeypatch: pytest.MonkeyPatch):
    # Already has thread_id -> returns None.
    with_thread = make_app(app_id=10, status=GuildApplicationStatus.ACCEPTED, thread_id=800)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=with_thread))
    assert (
        await attach_decision_thread(
            server_id=100,
            application_id=10,
            thread_id=801,
            thread_delete_after=LATER,
            curr_time=NOW,
        )
        is None
    )

    # Already marked thread_deleted_at -> returns None.
    already_deleted = make_app(
        app_id=10,
        status=GuildApplicationStatus.REJECTED,
        thread_id=None,
        thread_deleted_at=NOW,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=already_deleted))
    assert (
        await attach_decision_thread(
            server_id=100,
            application_id=10,
            thread_id=802,
            thread_delete_after=LATER,
            curr_time=NOW,
        )
        is None
    )

    # uq_guild_apps_thread_id violation translates to GuildApplicationThreadAlreadyAssignedError.
    resolved_ready = make_app(app_id=10, status=GuildApplicationStatus.ACCEPTED, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=resolved_ready))
    monkeypatch.setattr(executors, "select_active_guild_application", AsyncMock(return_value=None))
    monkeypatch.setattr(
        client,
        "get_transaction",
        make_failing_flush_session_ctx(
            IntegrityError(
                "stmt",
                {},
                FakePGError(sqlstate="23505", constraint_name="uq_guild_apps_thread_id"),
            )
        ),
    )
    with pytest.raises(GuildApplicationThreadAlreadyAssignedError):
        await attach_decision_thread(
            server_id=100,
            application_id=10,
            thread_id=803,
            thread_delete_after=LATER,
            curr_time=NOW,
        )


async def test_waitlist_chat_thread_attach_and_detach(monkeypatch: pytest.MonkeyPatch):
    await get_tracked_thread_index().load_all(loader=AsyncMock(return_value=[]))
    await get_active_applicant_index().load_all(
        loader=AsyncMock(
            return_value=[make_index_row(application_id=30, server_id=100, applicant_user_id=200, thread_id=None)]
        )
    )

    wl_no_thread = make_app(
        app_id=30,
        status=GuildApplicationStatus.WAITLISTED,
        thread_id=None,
        waitlist_position=1,
        card_revision=2,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=wl_no_thread))
    attached = await attach_waitlist_chat_thread(
        server_id=100,
        application_id=30,
        thread_id=777,
        thread_delete_after=LATER,
        curr_time=NOW,
    )
    assert attached is not None
    assert attached.thread_id == 777
    assert attached.thread_delete_after == LATER
    assert attached.card_revision == 3
    assert get_tracked_thread_index().peek_thread(thread_id=777) is not None

    # Detaching a waitlisted thread clears thread_id AND thread_delete_after while keeping ActiveApplicantIndex.
    detached = await clear_active_application_thread(
        server_id=100,
        application_id=30,
        expected_thread_id=777,
        curr_time=NOW,
        allowed_statuses=(GuildApplicationStatus.WAITLISTED,),
        bump_card_revision=True,
    )
    assert detached is not None
    assert detached.thread_id is None
    assert detached.thread_delete_after is None
    assert detached.card_revision == 4
    assert get_tracked_thread_index().peek_thread(thread_id=777) is None
    assert get_active_applicant_index().peek_applicant_application_ids(
        server_id=100,
        applicant_user_id=200,
    ) == frozenset({30})

    # Re-attaching after detachment succeeds and re-registers in TrackedThreadIndex.
    reattached = await attach_waitlist_chat_thread(
        server_id=100,
        application_id=30,
        thread_id=778,
        thread_delete_after=LATER,
        curr_time=NOW,
    )
    assert reattached is not None and reattached.thread_id == 778
    assert get_tracked_thread_index().peek_thread(thread_id=778) is not None

    # Already-attached WAITLISTED row returns None.
    assert (
        await attach_waitlist_chat_thread(
            server_id=100,
            application_id=30,
            thread_id=779,
            thread_delete_after=LATER,
            curr_time=NOW,
        )
        is None
    )

    # Non-WAITLISTED threadless row returns None.
    open_no_thread = make_app(app_id=31, status=GuildApplicationStatus.OPEN, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_no_thread))
    assert (
        await attach_waitlist_chat_thread(
            server_id=100,
            application_id=31,
            thread_id=780,
            thread_delete_after=LATER,
            curr_time=NOW,
        )
        is None
    )

    # uq_guild_apps_thread_id violation translates to GuildApplicationThreadAlreadyAssignedError.
    wl_ready = make_app(app_id=32, status=GuildApplicationStatus.WAITLISTED, thread_id=None, waitlist_position=1)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=wl_ready))
    monkeypatch.setattr(
        client,
        "get_transaction",
        make_failing_flush_session_ctx(
            IntegrityError(
                "stmt",
                {},
                FakePGError(sqlstate="23505", constraint_name="uq_guild_apps_thread_id"),
            )
        ),
    )
    with pytest.raises(GuildApplicationThreadAlreadyAssignedError):
        await attach_waitlist_chat_thread(
            server_id=100,
            application_id=32,
            thread_id=781,
            thread_delete_after=LATER,
            curr_time=NOW,
        )
