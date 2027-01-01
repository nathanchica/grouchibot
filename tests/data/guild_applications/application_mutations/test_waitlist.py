"""Unit tests for waitlist queue and reminder mutation handlers."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    GuildApplicationStatus,
)
from data.guild_applications.errors import (
    ActiveGuildApplicationExistsError,
    GuildApplicationGuildConfigNotFoundError,
    GuildApplicationWaitlistCapacityError,
    GuildApplicationWaitlistPositionError,
)
from data.guild_applications.mutations import (
    confirm_application_waitlist,
    create_manual_waitlist_application,
    offer_application_waitlist,
    record_waitlist_reminder_sent,
    reorder_guild_waitlist,
    transition_application_to_manual_waitlist,
)
from data.guild_applications.types import WaitlistPositionRow
from tests.data.guild_applications.application_mutations.helpers import (
    LATER,
    NOW,
    make_app,
)
from tests.data.helpers import FakePGError, await_kwargs


async def test_waitlist_offer_confirm_cap_and_reorder(monkeypatch: pytest.MonkeyPatch):
    open_app = make_app(app_id=10, status=GuildApplicationStatus.OPEN, thread_id=700)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_app))
    monkeypatch.setattr(
        mutation_executors,
        "count_guild_waitlist_rows",
        AsyncMock(return_value=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE),
    )
    with pytest.raises(GuildApplicationWaitlistCapacityError):
        await offer_application_waitlist(server_id=100, application_id=10, curr_time=NOW)

    monkeypatch.setattr(
        mutation_executors,
        "count_guild_waitlist_rows",
        AsyncMock(return_value=1),
    )
    offered = await offer_application_waitlist(server_id=100, application_id=10, curr_time=NOW)
    assert offered is not None
    assert offered.waitlist_total == 2
    assert offered.application.status == GuildApplicationStatus.WAITLIST_PENDING
    assert offered.application.waitlist_position == 2

    confirmed = await confirm_application_waitlist(
        server_id=100,
        application_id=10,
        curr_time=NOW,
        thread_delete_after=LATER,
        assigned_waitlist_role_id=888,
    )
    assert confirmed is not None and confirmed.status == GuildApplicationStatus.WAITLISTED
    assert confirmed.thread_delete_after == LATER
    assert confirmed.assigned_waitlist_role_id == 888

    # Confirming a threadless waitlist_pending row keeps thread_delete_after=None.
    threadless_pending = make_app(app_id=15, status=GuildApplicationStatus.WAITLIST_PENDING, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=threadless_pending))
    confirmed_no_thread = await confirm_application_waitlist(
        server_id=100,
        application_id=15,
        curr_time=NOW,
        thread_delete_after=LATER,
        assigned_waitlist_role_id=888,
    )
    assert confirmed_no_thread is not None and confirmed_no_thread.thread_delete_after is None

    r1 = WaitlistPositionRow(application_id=1, status=GuildApplicationStatus.WAITLISTED, waitlist_position=1)
    r2 = WaitlistPositionRow(application_id=2, status=GuildApplicationStatus.WAITLIST_PENDING, waitlist_position=2)
    r3 = WaitlistPositionRow(application_id=3, status=GuildApplicationStatus.WAITLISTED, waitlist_position=3)
    monkeypatch.setattr(
        mutation_executors,
        "select_guild_waitlist_positions_for_update",
        AsyncMock(return_value=[r1, r2, r3]),
    )
    apply_pos = AsyncMock()
    monkeypatch.setattr(mutation_executors, "apply_waitlist_positions_update", apply_pos)

    # Missing application_id returns None without updating positions.
    assert (
        await reorder_guild_waitlist(
            server_id=100,
            normalized_guild_name="hive",
            application_id=999,
            new_position=1,
            curr_time=NOW,
        )
        is None
    )
    apply_pos.assert_not_awaited()

    # Out-of-range position rejects.
    with pytest.raises(GuildApplicationWaitlistPositionError):
        await reorder_guild_waitlist(
            server_id=100,
            normalized_guild_name="hive",
            application_id=3,
            new_position=4,
            curr_time=NOW,
        )

    # No-op move does not issue UPDATE and loads only the target row.
    noop_row = make_app(app_id=2, status=GuildApplicationStatus.WAITLIST_PENDING, waitlist_position=2)
    select_app_mock = AsyncMock(return_value=noop_row)
    monkeypatch.setattr(executors, "select_guild_application", select_app_mock)
    noop = await reorder_guild_waitlist(
        server_id=100,
        normalized_guild_name="hive",
        application_id=2,
        new_position=2,
        curr_time=NOW,
    )
    assert noop is not None and noop.is_noop is True and noop.shifted_entries == ()
    apply_pos.assert_not_awaited()
    assert await_kwargs(select_app_mock)["for_update"] is False

    # Moving #3 -> #1 shifts #1 -> #2, #2 -> #3, and #3 -> #1.
    moved_up_row = make_app(app_id=3, status=GuildApplicationStatus.WAITLISTED, waitlist_position=1)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=moved_up_row))
    moved = await reorder_guild_waitlist(
        server_id=100,
        normalized_guild_name="hive",
        application_id=3,
        new_position=1,
        curr_time=NOW,
    )
    assert moved is not None and moved.is_noop is False
    assert moved.application.waitlist_position == 1
    assert [(s.application_id, s.old_position, s.new_position) for s in moved.shifted_entries] == [
        (3, 3, 1),
        (1, 1, 2),
        (2, 2, 3),
    ]
    assert await_kwargs(apply_pos)["positions_by_app_id"] == {3: 1, 1: 2, 2: 3}

    # Moving #1 -> #3 shifts #2 -> #1, #3 -> #2, and #1 -> #3.
    moved_down_row = make_app(app_id=1, status=GuildApplicationStatus.WAITLISTED, waitlist_position=3)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=moved_down_row))
    moved_down = await reorder_guild_waitlist(
        server_id=100,
        normalized_guild_name="hive",
        application_id=1,
        new_position=3,
        curr_time=NOW,
    )
    assert moved_down is not None and moved_down.is_noop is False
    assert moved_down.application.waitlist_position == 3
    assert [(s.application_id, s.old_position, s.new_position) for s in moved_down.shifted_entries] == [
        (2, 2, 1),
        (3, 3, 2),
        (1, 1, 3),
    ]
    assert await_kwargs(apply_pos)["positions_by_app_id"] == {2: 1, 3: 2, 1: 3}


async def test_record_waitlist_reminder_sent_is_one_shot(monkeypatch: pytest.MonkeyPatch):
    pending_app = make_app(app_id=12, status=GuildApplicationStatus.WAITLIST_PENDING, waitlist_position=1)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=pending_app))
    reminded = await record_waitlist_reminder_sent(server_id=100, application_id=12, curr_time=NOW)
    assert reminded is not None and reminded.waitlist_reminder_sent_at == NOW and reminded.last_keepalive_at == NOW
    assert await record_waitlist_reminder_sent(server_id=100, application_id=12, curr_time=NOW) is None


async def test_manual_waitlist_create_and_transition(monkeypatch: pytest.MonkeyPatch):
    await get_active_applicant_index().load_all(loader=AsyncMock(return_value=[]))
    manual_created = make_app(
        app_id=20,
        status=GuildApplicationStatus.WAITLISTED,
        submitted_at=None,
        thread_id=None,
        waitlist_position=2,
        is_manual_waitlist=True,
        waitlist_added_by_user_id=300,
        assigned_waitlist_role_id=888,
    )
    monkeypatch.setattr(executors, "select_active_guild_application", AsyncMock(return_value=None))
    monkeypatch.setattr(mutation_executors, "count_guild_waitlist_rows", AsyncMock(return_value=1))
    insert_mock = AsyncMock(return_value=manual_created)
    monkeypatch.setattr(mutation_executors, "insert_guild_application_row", insert_mock)

    created_result = await create_manual_waitlist_application(
        guild_config_id=1,
        server_id=100,
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=200,
        waitlist_added_by_user_id=300,
        curr_time=NOW,
        waitlist_note="Imported",
        assigned_waitlist_role_id=888,
        timezone_snapshot="UTC",
        character_snapshot={"name": "Lumi", "is_verified": False},
        preferred_name_snapshot="Lu",
        applicant_username_snapshot="lumi_user",
        applicant_display_name_snapshot="Lumi",
    )
    assert created_result.previous_status is None
    assert created_result.waitlist_total == 2
    inserted_values = await_kwargs(insert_mock)["values"]
    assert inserted_values["status"] == GuildApplicationStatus.WAITLISTED
    assert inserted_values["is_manual_waitlist"] is True
    assert inserted_values["waitlist_added_by_user_id"] == 300
    assert inserted_values["waitlist_note"] == "Imported"
    assert inserted_values["assigned_waitlist_role_id"] == 888
    assert inserted_values["waitlist_position"] == 2
    assert inserted_values["waitlist_offered_at"] == NOW
    assert inserted_values["submitted_at"] is None
    assert inserted_values["thread_id"] is None
    assert inserted_values["thread_delete_after"] is None
    assert inserted_values["card_revision"] == 1
    assert inserted_values["character_snapshot"] == {"name": "Lumi", "is_verified": False}
    assert inserted_values["preferred_name_snapshot"] == "Lu"
    assert inserted_values["applicant_username_snapshot"] == "lumi_user"
    assert inserted_values["applicant_display_name_snapshot"] == "Lumi"
    assert get_active_applicant_index().peek_applicant_application_ids(
        server_id=100,
        applicant_user_id=200,
    ) == frozenset({20})

    # Duplicate active application is reported BEFORE waitlist capacity on a full (100/100) waitlist.
    monkeypatch.setattr(
        executors,
        "select_active_guild_application",
        AsyncMock(return_value=make_app(app_id=99, status=GuildApplicationStatus.WAITLISTED, waitlist_position=100)),
    )
    monkeypatch.setattr(
        mutation_executors,
        "count_guild_waitlist_rows",
        AsyncMock(return_value=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE),
    )
    with pytest.raises(ActiveGuildApplicationExistsError):
        await create_manual_waitlist_application(
            guild_config_id=1,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            waitlist_added_by_user_id=300,
            curr_time=NOW,
        )

    # Capacity error when applicant has no active row.
    monkeypatch.setattr(executors, "select_active_guild_application", AsyncMock(return_value=None))
    with pytest.raises(GuildApplicationWaitlistCapacityError):
        await create_manual_waitlist_application(
            guild_config_id=1,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=201,
            waitlist_added_by_user_id=300,
            curr_time=NOW,
        )

    # Missing guild config error and FK 23503 translation on create.
    monkeypatch.setattr(mutation_executors, "select_application_guild_exists_matching", AsyncMock(return_value=False))
    with pytest.raises(GuildApplicationGuildConfigNotFoundError):
        await create_manual_waitlist_application(
            guild_config_id=999,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=202,
            waitlist_added_by_user_id=300,
            curr_time=NOW,
        )

    monkeypatch.setattr(mutation_executors, "select_application_guild_exists_matching", AsyncMock(return_value=True))
    monkeypatch.setattr(
        mutation_executors,
        "count_guild_waitlist_rows",
        AsyncMock(return_value=1),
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
        await create_manual_waitlist_application(
            guild_config_id=1,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=203,
            waitlist_added_by_user_id=300,
            curr_time=NOW,
        )

    # Duplicate active application IntegrityError race fallback translates cleanly on create.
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
        await create_manual_waitlist_application(
            guild_config_id=1,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            waitlist_added_by_user_id=300,
            curr_time=NOW,
        )

    # Transition OPEN -> manual WAITLISTED preserves UNSET snapshots and sets thread_delete_after when thread exists.
    monkeypatch.setattr(mutation_executors, "count_guild_waitlist_rows", AsyncMock(return_value=2))
    open_app = make_app(
        app_id=21,
        status=GuildApplicationStatus.OPEN,
        thread_id=710,
        edit_prompt_message_id=500,
    )
    open_app.timezone_snapshot = "America/Los_Angeles"
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_app))
    transitioned = await transition_application_to_manual_waitlist(
        server_id=100,
        application_id=21,
        waitlist_added_by_user_id=300,
        curr_time=NOW,
        waitlist_note="Moved to WL",
        assigned_waitlist_role_id=888,
        thread_delete_after=LATER,
        preferred_name_snapshot="NewNick",
    )
    assert transitioned is not None
    assert transitioned.previous_status == GuildApplicationStatus.OPEN
    assert transitioned.waitlist_total == 3
    assert transitioned.application.is_manual_waitlist is True
    assert transitioned.application.edit_prompt_message_id is None
    assert transitioned.application.thread_delete_after == LATER
    assert transitioned.application.assigned_waitlist_role_id == 888
    assert transitioned.application.timezone_snapshot == "America/Los_Angeles"
    assert transitioned.application.preferred_name_snapshot == "NewNick"

    # Transition DRAFT (no thread) leaves submitted_at=None and thread_delete_after=None.
    draft_no_thread = make_app(app_id=22, status=GuildApplicationStatus.DRAFT, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=draft_no_thread))
    from_draft_no_thread = await transition_application_to_manual_waitlist(
        server_id=100,
        application_id=22,
        waitlist_added_by_user_id=300,
        curr_time=NOW,
        thread_delete_after=LATER,
    )
    assert from_draft_no_thread is not None
    assert from_draft_no_thread.previous_status == GuildApplicationStatus.DRAFT
    assert from_draft_no_thread.application.submitted_at is None
    assert from_draft_no_thread.application.thread_delete_after is None
    assert from_draft_no_thread.application.draft_step is None

    # Transition DRAFT (with thread) arms thread_delete_after.
    draft_with_thread = make_app(app_id=23, status=GuildApplicationStatus.DRAFT, thread_id=712)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=draft_with_thread))
    from_draft_thread = await transition_application_to_manual_waitlist(
        server_id=100,
        application_id=23,
        waitlist_added_by_user_id=300,
        curr_time=NOW,
        thread_delete_after=LATER,
    )
    assert from_draft_thread is not None
    assert from_draft_thread.application.thread_delete_after == LATER

    # Non-DRAFT/OPEN rows return None cleanly.
    already_wl = make_app(app_id=24, status=GuildApplicationStatus.WAITLISTED, waitlist_position=1)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=already_wl))
    assert (
        await transition_application_to_manual_waitlist(
            server_id=100,
            application_id=24,
            waitlist_added_by_user_id=300,
            curr_time=NOW,
        )
        is None
    )

    # Capacity error on transition raises GuildApplicationWaitlistCapacityError.
    monkeypatch.setattr(
        executors,
        "select_guild_application",
        AsyncMock(return_value=make_app(app_id=25, status=GuildApplicationStatus.OPEN)),
    )
    monkeypatch.setattr(
        mutation_executors,
        "count_guild_waitlist_rows",
        AsyncMock(return_value=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE),
    )
    with pytest.raises(GuildApplicationWaitlistCapacityError):
        await transition_application_to_manual_waitlist(
            server_id=100,
            application_id=25,
            waitlist_added_by_user_id=300,
            curr_time=NOW,
        )
