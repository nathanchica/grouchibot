"""Unit tests for draft lifecycle, submission, and post-submission answer-edit mutations."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from data import client
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.errors import (
    ActiveGuildApplicationExistsError,
    GuildApplicationGuildConfigNotFoundError,
    GuildApplicationThreadAlreadyAssignedError,
)
from data.guild_applications.mutations import (
    attach_draft_thread,
    create_draft_application,
    set_application_edit_prompt,
    submit_draft_application,
    update_draft_progress,
    update_submitted_answers,
)
from domain.guild_applications.constants import GuildApplicationStatus
from tests.data.guild_applications.application_mutations.helpers import (
    NOW,
    make_app,
    make_failing_flush_session_ctx,
)
from tests.data.helpers import FakePGError


async def test_create_draft_attach_thread_promote_and_submit(monkeypatch: pytest.MonkeyPatch):
    await get_active_applicant_index().load_all(loader=AsyncMock(return_value=[]))
    await get_tracked_thread_index().load_all(loader=AsyncMock(return_value=[]))

    created = make_app(app_id=10, status=GuildApplicationStatus.DRAFT, thread_id=None)
    monkeypatch.setattr(mutation_executors, "insert_guild_application_row", AsyncMock(return_value=created))
    draft = await create_draft_application(
        guild_config_id=1,
        server_id=100,
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=200,
        curr_time=NOW,
    )
    assert draft.id == 10
    assert get_active_applicant_index().peek_applicant_application_ids(
        server_id=100,
        applicant_user_id=200,
    ) == frozenset({10})

    # Duplicate active application constraint translates cleanly.
    monkeypatch.setattr(
        mutation_executors,
        "insert_guild_application_row",
        AsyncMock(
            side_effect=IntegrityError(
                "stmt",
                {},
                FakePGError(sqlstate="23505", constraint_name="uq_guild_apps_active_applicant"),
            )
        ),
    )
    with pytest.raises(ActiveGuildApplicationExistsError):
        await create_draft_application(
            guild_config_id=1,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            curr_time=NOW,
        )

    # attach_draft_thread with promote_to_open initializes submitted_at, last_keepalive_at, and card_revision.
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=created))
    promoted = await attach_draft_thread(
        server_id=100,
        application_id=10,
        thread_id=700,
        curr_time=NOW,
        promote_to_open=True,
    )
    assert promoted is not None
    assert promoted.status == GuildApplicationStatus.OPEN
    assert promoted.submitted_at == NOW
    assert promoted.last_keepalive_at == NOW
    assert promoted.card_revision == 1
    assert get_tracked_thread_index().peek_thread(thread_id=700) is not None

    # update_draft_progress & submit_draft_application work on DRAFT rows.
    draft2 = make_app(app_id=11, status=GuildApplicationStatus.DRAFT, thread_id=701)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=draft2))
    progressed = await update_draft_progress(
        server_id=100,
        application_id=11,
        curr_time=NOW,
        timezone_confirmed=True,
        timezone_snapshot="UTC",
    )
    assert progressed is not None and progressed.timezone_confirmed is True

    submitted = await submit_draft_application(
        server_id=100,
        application_id=11,
        curr_time=NOW,
        questions_answers_snapshot=[{"position": 1, "prompt": "Why?", "answer": "Fun"}],
        transcript_filename="lumi-hive-2026-12-31.txt",
    )
    assert submitted is not None
    assert submitted.status == GuildApplicationStatus.OPEN
    assert submitted.last_keepalive_at == NOW
    assert submitted.card_revision == 1


async def test_create_draft_missing_guild_config_and_fk_fallback(monkeypatch: pytest.MonkeyPatch):
    # Missing or mismatched guild_config_id raises GuildApplicationGuildConfigNotFoundError.
    monkeypatch.setattr(
        mutation_executors,
        "select_application_guild_exists_matching",
        AsyncMock(return_value=False),
    )
    with pytest.raises(GuildApplicationGuildConfigNotFoundError):
        await create_draft_application(
            guild_config_id=999,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            curr_time=NOW,
        )

    # FK 23503 fallback translates cleanly to GuildApplicationGuildConfigNotFoundError.
    monkeypatch.setattr(
        mutation_executors,
        "select_application_guild_exists_matching",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        mutation_executors,
        "insert_guild_application_row",
        AsyncMock(
            side_effect=IntegrityError(
                "stmt",
                {},
                FakePGError(sqlstate="23503", constraint_name="fk_guild_applications_guild_config_id"),
            )
        ),
    )
    with pytest.raises(GuildApplicationGuildConfigNotFoundError):
        await create_draft_application(
            guild_config_id=1,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            curr_time=NOW,
        )


async def test_edit_prompt_and_submitted_answers_guards(monkeypatch: pytest.MonkeyPatch):
    open_app = make_app(app_id=10, status=GuildApplicationStatus.OPEN, thread_id=700, edit_prompt_message_id=500)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_app))

    # Mismatched expected_edit_prompt_message_id returns None.
    assert (
        await set_application_edit_prompt(
            server_id=100,
            application_id=10,
            edit_prompt_message_id=501,
            expected_edit_prompt_message_id=999,
            curr_time=NOW,
        )
        is None
    )
    assert (
        await update_submitted_answers(
            server_id=100,
            application_id=10,
            expected_edit_prompt_message_id=999,
            questions_answers_snapshot=[{"position": 1, "prompt": "Why?", "answer": "New"}],
            curr_time=NOW,
        )
        is None
    )

    updated = await update_submitted_answers(
        server_id=100,
        application_id=10,
        expected_edit_prompt_message_id=500,
        questions_answers_snapshot=[{"position": 1, "prompt": "Why?", "answer": "New"}],
        curr_time=NOW,
    )
    assert updated is not None
    assert updated.edit_prompt_message_id is None
    assert updated.answers_edited_at == NOW
    assert updated.card_revision == 1
    assert updated.card_resend_pending is True

    # Manual waitlisted row with submitted_at=None must not allow answer edits or opening new edit prompts.
    manual_wl_no_submit = make_app(
        app_id=13,
        status=GuildApplicationStatus.WAITLISTED,
        submitted_at=None,
        is_manual_waitlist=True,
        waitlist_added_by_user_id=300,
        thread_id=701,
        edit_prompt_message_id=500,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=manual_wl_no_submit))
    assert (
        await set_application_edit_prompt(
            server_id=100,
            application_id=13,
            edit_prompt_message_id=501,
            curr_time=NOW,
        )
        is None
    )
    assert (
        await update_submitted_answers(
            server_id=100,
            application_id=13,
            expected_edit_prompt_message_id=500,
            questions_answers_snapshot=[{"position": 1, "prompt": "Why?", "answer": "New"}],
            curr_time=NOW,
        )
        is None
    )
    # Clearing a stale edit prompt pointer remains allowed on unsubmitted manual waitlisted rows.
    cleared_prompt = await set_application_edit_prompt(
        server_id=100,
        application_id=13,
        edit_prompt_message_id=None,
        expected_edit_prompt_message_id=500,
        curr_time=NOW,
    )
    assert cleared_prompt is not None and cleared_prompt.edit_prompt_message_id is None

    # require_open_thread=True returns None when thread_id is None.
    open_no_thread = make_app(
        app_id=12,
        status=GuildApplicationStatus.OPEN,
        thread_id=None,
        edit_prompt_message_id=500,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_no_thread))
    assert (
        await update_submitted_answers(
            server_id=100,
            application_id=12,
            expected_edit_prompt_message_id=500,
            questions_answers_snapshot=[{"position": 1, "prompt": "Why?", "answer": "New"}],
            curr_time=NOW,
            require_open_thread=True,
        )
        is None
    )


async def test_attach_draft_thread_guards_and_unique_violation(monkeypatch: pytest.MonkeyPatch):
    # Non-draft row returns None.
    open_row = make_app(app_id=10, status=GuildApplicationStatus.OPEN, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_row))
    assert await attach_draft_thread(server_id=100, application_id=10, thread_id=700, curr_time=NOW) is None

    # Draft row that already has a thread_id returns None.
    draft_with_thread = make_app(app_id=10, status=GuildApplicationStatus.DRAFT, thread_id=701)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=draft_with_thread))
    assert await attach_draft_thread(server_id=100, application_id=10, thread_id=702, curr_time=NOW) is None

    # uq_guild_apps_thread_id violation translates to GuildApplicationThreadAlreadyAssignedError.
    draft_no_thread = make_app(app_id=10, status=GuildApplicationStatus.DRAFT, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=draft_no_thread))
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
        await attach_draft_thread(server_id=100, application_id=10, thread_id=703, curr_time=NOW)
