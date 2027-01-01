"""Unit tests for shared transaction, invalidation, and idempotency behavior."""

from unittest.mock import AsyncMock

import pytest

from data import client
from data.common.errors import CommitAmbiguousError
from data.guild_applications import executors
from data.guild_applications.application_mutations import common as application_mutations_common
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.constants import (
    GuildApplicationResolutionReason,
    GuildApplicationStatus,
)
from data.guild_applications.mutations import (
    attach_decision_thread,
    attach_draft_thread,
    cancel_guild_application,
    clear_active_application_thread,
    clear_removal_card_cleanup,
    clear_removal_thread_cleanup,
    mark_application_thread_deleted,
    record_waitlist_reminder_sent,
    recover_application_thread,
    set_application_edit_prompt,
    update_application_card_delivery,
    update_application_thread_messages,
)
from tests.data.guild_applications.application_mutations.helpers import (
    LATER,
    NOW,
    make_app,
    make_failing_flush_session_ctx,
)
from tests.data.guild_applications.cache.helpers import make_index_row, make_thread


async def test_ambiguous_commit_invalidates_application_lookup_indexes(monkeypatch: pytest.MonkeyPatch):
    await get_tracked_thread_index().load_all(
        loader=AsyncMock(return_value=[make_thread(thread_id=700, server_id=100, application_id=10)])
    )
    await get_active_applicant_index().load_all(
        loader=AsyncMock(return_value=[make_index_row(application_id=10, server_id=100, applicant_user_id=200)])
    )
    open_app = make_app(app_id=10, status=GuildApplicationStatus.OPEN, thread_id=700)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_app))
    monkeypatch.setattr(
        client,
        "get_transaction",
        make_failing_flush_session_ctx(CommitAmbiguousError("lost during commit")),
    )

    with pytest.raises(CommitAmbiguousError, match="lost during commit"):
        await cancel_guild_application(
            server_id=100,
            application_id=10,
            resolution_reason=GuildApplicationResolutionReason.APPLICANT_CANCELLED,
            curr_time=NOW,
        )

    assert get_tracked_thread_index().lookup_thread(thread_id=700) == (False, None)
    assert get_active_applicant_index().lookup_applicant(server_id=100, applicant_user_id=200) == (False, None)


async def test_thread_binding_ambiguous_commit_invalidates_explicit_thread_ids(monkeypatch: pytest.MonkeyPatch):
    await get_tracked_thread_index().load_all(loader=AsyncMock(return_value=[]))
    await get_active_applicant_index().load_all(loader=AsyncMock(return_value=[]))
    monkeypatch.setattr(
        client,
        "get_transaction",
        make_failing_flush_session_ctx(CommitAmbiguousError("lost during commit")),
    )

    # Fresh draft thread (801) is not in reverse map; ambiguous commit must still mark it dirty.
    draft_row = make_app(app_id=10, status=GuildApplicationStatus.DRAFT, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=draft_row))
    with pytest.raises(CommitAmbiguousError):
        await attach_draft_thread(server_id=100, application_id=10, thread_id=801, curr_time=NOW)
    assert get_tracked_thread_index().lookup_thread(thread_id=801) == (False, None)

    # Replacement thread (803) and old thread (802) must both be marked dirty.
    open_row = make_app(app_id=10, status=GuildApplicationStatus.OPEN, thread_id=802)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_row))
    with pytest.raises(CommitAmbiguousError):
        await recover_application_thread(
            server_id=100,
            application_id=10,
            expected_old_thread_id=802,
            new_thread_id=803,
            curr_time=NOW,
        )
    assert get_tracked_thread_index().lookup_thread(thread_id=802) == (False, None)
    assert get_tracked_thread_index().lookup_thread(thread_id=803) == (False, None)

    # Fresh decision thread (804) must be marked dirty.
    resolved_row = make_app(app_id=10, status=GuildApplicationStatus.ACCEPTED, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=resolved_row))
    monkeypatch.setattr(executors, "select_active_guild_application", AsyncMock(return_value=None))
    with pytest.raises(CommitAmbiguousError):
        await attach_decision_thread(
            server_id=100,
            application_id=10,
            thread_id=804,
            thread_delete_after=LATER,
            curr_time=NOW,
        )
    assert get_tracked_thread_index().lookup_thread(thread_id=804) == (False, None)


async def test_cas_and_one_shot_handlers_use_non_idempotent_transactions(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[str | None, bool]] = []
    orig_run_tx = application_mutations_common.run_transaction

    async def _spy_run_tx(operation, *, idempotent: bool = False, operation_name: str | None = None):
        seen.append((operation_name, idempotent))
        return await orig_run_tx(operation, idempotent=idempotent, operation_name=operation_name)

    monkeypatch.setattr(application_mutations_common, "run_transaction", _spy_run_tx)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=None))

    await set_application_edit_prompt(
        server_id=100,
        application_id=10,
        edit_prompt_message_id=500,
        expected_edit_prompt_message_id=400,
        curr_time=NOW,
    )
    await set_application_edit_prompt(
        server_id=100,
        application_id=10,
        edit_prompt_message_id=500,
        curr_time=NOW,
    )
    await clear_active_application_thread(
        server_id=100,
        application_id=10,
        expected_thread_id=700,
        curr_time=NOW,
    )
    await mark_application_thread_deleted(server_id=100, application_id=10, curr_time=NOW)
    await record_waitlist_reminder_sent(server_id=100, application_id=10, curr_time=NOW)
    await clear_removal_card_cleanup(server_id=100, application_id=10, curr_time=NOW)
    await clear_removal_thread_cleanup(server_id=100, application_id=10, curr_time=NOW)
    await update_application_card_delivery(
        server_id=100,
        application_id=10,
        expected_card_revision=1,
        card_channel_id=500,
        card_message_id=600,
        curr_time=NOW,
    )
    await update_application_thread_messages(
        server_id=100,
        application_id=10,
        curr_time=NOW,
        expected_status=GuildApplicationStatus.OPEN,
        thread_status_message_id=888,
    )
    await update_application_thread_messages(
        server_id=100,
        application_id=10,
        curr_time=NOW,
        expected_thread_id=700,
        thread_status_message_id=888,
    )
    await update_application_thread_messages(
        server_id=100,
        application_id=10,
        curr_time=NOW,
        thread_status_message_id=888,
    )

    assert seen == [
        ("guild_applications.set_edit_prompt", False),
        ("guild_applications.set_edit_prompt", True),
        ("guild_applications.clear_active_thread", False),
        ("guild_applications.mark_thread_deleted", False),
        ("guild_applications.record_waitlist_reminder", False),
        ("guild_applications.clear_removal_card_cleanup", False),
        ("guild_applications.clear_removal_thread_cleanup", False),
        ("guild_applications.update_card_delivery", False),
        ("guild_applications.update_thread_messages", False),
        ("guild_applications.update_thread_messages", False),
        ("guild_applications.update_thread_messages", True),
    ]


async def test_on_commit_error_triggers_ambiguous_error_handler(monkeypatch: pytest.MonkeyPatch):
    ambiguous_called: list[object] = []

    def _on_commit(_result: str, _state: object) -> None:
        raise RuntimeError("cache sync boom")

    with pytest.raises(RuntimeError, match="cache sync boom"):
        await application_mutations_common.run_application_transaction(
            operation=AsyncMock(return_value="ok"),
            on_commit=_on_commit,
            on_ambiguous_error=ambiguous_called.append,
            operation_name="test.on_commit_failure",
        )
    assert len(ambiguous_called) == 1


async def test_definite_rollback_error_skips_on_commit_and_ambiguous_handler():
    on_commit_called = False
    ambiguous_called = False

    def _on_commit(_result: str, _state: object) -> None:
        nonlocal on_commit_called
        on_commit_called = True

    def _on_ambiguous(_state: object) -> None:
        nonlocal ambiguous_called
        ambiguous_called = True

    with pytest.raises(ValueError, match="invalid state"):
        await application_mutations_common.run_application_transaction(
            operation=AsyncMock(side_effect=ValueError("invalid state")),
            on_commit=_on_commit,
            on_ambiguous_error=_on_ambiguous,
            operation_name="test.definite_rollback",
        )
    assert on_commit_called is False
    assert ambiguous_called is False
