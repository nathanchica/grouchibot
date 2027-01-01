"""Unit tests for waitlist queue and reminder mutation handlers."""

from unittest.mock import AsyncMock

import pytest

from data.guild_applications import executors, mutation_executors
from data.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    GuildApplicationStatus,
)
from data.guild_applications.errors import (
    GuildApplicationWaitlistCapacityError,
    GuildApplicationWaitlistPositionError,
)
from data.guild_applications.mutations import (
    confirm_application_waitlist,
    offer_application_waitlist,
    record_waitlist_reminder_sent,
    reorder_guild_waitlist,
)
from data.guild_applications.types import WaitlistPositionRow
from tests.data.guild_applications.application_mutations.helpers import NOW, make_app
from tests.data.helpers import await_kwargs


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

    confirmed = await confirm_application_waitlist(server_id=100, application_id=10, curr_time=NOW)
    assert confirmed is not None and confirmed.status == GuildApplicationStatus.WAITLISTED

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
