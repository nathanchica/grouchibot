"""Unit tests for card delivery, thread message pointers, activity/keepalive, and removal cleanup mutations."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from data.guild_applications import executors
from data.guild_applications.constants import GuildApplicationStatus
from data.guild_applications.mutations import (
    clear_removal_card_cleanup,
    clear_removal_thread_cleanup,
    record_application_activity,
    record_application_keepalive,
    update_application_card_delivery,
    update_application_thread_messages,
)
from tests.data.guild_applications.application_mutations.helpers import NOW, make_app


async def test_delivery_thread_messages_and_tracking_helpers(monkeypatch: pytest.MonkeyPatch):
    open_app = make_app(app_id=10, status=GuildApplicationStatus.OPEN, thread_id=700, card_revision=3)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_app))

    assert (
        await update_application_card_delivery(
            server_id=100,
            application_id=10,
            expected_card_revision=2,
            card_channel_id=500,
            card_message_id=600,
            curr_time=NOW,
        )
        is None
    )
    delivered = await update_application_card_delivery(
        server_id=100,
        application_id=10,
        expected_card_revision=3,
        card_channel_id=500,
        card_message_id=600,
        curr_time=NOW,
        clear_removal_card_cleanup_pending=True,
    )
    assert delivered is not None and delivered.card_message_id == 600

    # clear_removal_card_cleanup_pending only clears the flag on GUILD_REMOVED rows.
    open_flagged = make_app(
        app_id=14,
        status=GuildApplicationStatus.OPEN,
        card_revision=1,
        removal_card_cleanup_pending=True,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_flagged))
    open_after = await update_application_card_delivery(
        server_id=100,
        application_id=14,
        expected_card_revision=1,
        card_channel_id=500,
        card_message_id=601,
        curr_time=NOW,
        clear_removal_card_cleanup_pending=True,
    )
    assert open_after is not None and open_after.removal_card_cleanup_pending is True

    removed_flagged = make_app(
        app_id=15,
        status=GuildApplicationStatus.GUILD_REMOVED,
        card_revision=1,
        removal_card_cleanup_pending=True,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=removed_flagged))
    removed_after = await update_application_card_delivery(
        server_id=100,
        application_id=15,
        expected_card_revision=1,
        card_channel_id=999,
        card_message_id=1001,
        curr_time=NOW,
        clear_removal_card_cleanup_pending=True,
    )
    assert removed_after is not None and removed_after.removal_card_cleanup_pending is False

    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=open_app))

    msg_updated = await update_application_thread_messages(
        server_id=100,
        application_id=10,
        curr_time=NOW,
        expected_status=GuildApplicationStatus.OPEN,
        expected_thread_id=700,
        thread_status_message_id=888,
    )
    assert msg_updated is not None and msg_updated.thread_status_message_id == 888

    # record_application_activity is monotonic.
    older = await record_application_activity(
        server_id=100,
        application_id=10,
        activity_at=NOW - timedelta(hours=1),
        curr_time=NOW,
    )
    assert older is not None and older.last_activity_at == NOW
    newer = await record_application_activity(
        server_id=100,
        application_id=10,
        activity_at=NOW + timedelta(hours=1),
        curr_time=NOW,
    )
    assert newer is not None and newer.last_activity_at == NOW + timedelta(hours=1)

    keepalive = await record_application_keepalive(server_id=100, application_id=10, curr_time=NOW)
    assert keepalive is not None and keepalive.last_keepalive_at == NOW

    removed_app = make_app(
        app_id=13,
        status=GuildApplicationStatus.GUILD_REMOVED,
        removal_card_cleanup_pending=True,
        removal_thread_cleanup_pending=True,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=removed_app))
    card_cleared = await clear_removal_card_cleanup(
        server_id=100,
        application_id=13,
        curr_time=NOW,
        card_channel_id=999,
        card_message_id=1000,
    )
    assert card_cleared is not None and card_cleared.removal_card_cleanup_pending is False
    thread_cleared = await clear_removal_thread_cleanup(server_id=100, application_id=13, curr_time=NOW)
    assert thread_cleared is not None and thread_cleared.removal_thread_cleanup_pending is False
