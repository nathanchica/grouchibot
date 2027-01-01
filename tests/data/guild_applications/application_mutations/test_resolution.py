"""Unit tests for terminal resolution mutation handlers (accept, bypass, reject, cancel)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from data import client
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.constants import (
    GuildApplicationResolutionReason,
    GuildApplicationStatus,
)
from data.guild_applications.errors import (
    ActiveGuildApplicationExistsError,
    GuildApplicationGuildConfigNotFoundError,
)
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutations import (
    accept_guild_application,
    cancel_guild_application,
    create_bypassed_accepted_application,
    reject_guild_application,
)
from data.guild_applications.types import WaitlistPositionShift
from tests.data.guild_applications.application_mutations.helpers import LATER, NOW, make_app
from tests.data.guild_applications.cache.helpers import make_index_row, make_thread
from tests.data.helpers import FakePGError


async def test_accept_reject_cancel_compact_waitlist_and_sync_indexes(monkeypatch: pytest.MonkeyPatch):
    await get_tracked_thread_index().load_all(
        loader=AsyncMock(return_value=[make_thread(thread_id=700, server_id=100, application_id=10)])
    )
    await get_active_applicant_index().load_all(
        loader=AsyncMock(return_value=[make_index_row(application_id=10, server_id=100, applicant_user_id=200)])
    )

    wl_app = make_app(
        app_id=10,
        status=GuildApplicationStatus.WAITLISTED,
        thread_id=700,
        waitlist_position=2,
        card_resend_pending=True,
    )
    shift = WaitlistPositionShift(
        application_id=11,
        status=GuildApplicationStatus.WAITLISTED,
        old_position=3,
        new_position=2,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=wl_app))
    monkeypatch.setattr(mutation_executors, "compact_waitlist_after_removal", AsyncMock(return_value=(shift,)))

    accepted = await accept_guild_application(
        server_id=100,
        application_id=10,
        resolved_by_user_id=300,
        curr_time=NOW,
        is_bypassed=True,
        thread_delete_after=LATER,
    )
    assert accepted is not None
    assert accepted.application.status == GuildApplicationStatus.ACCEPTED
    assert accepted.application.card_resend_pending is False
    assert accepted.application.resolution_reason == GuildApplicationResolutionReason.BYPASSED
    assert accepted.compacted_waitlist_shifts == (shift,)
    # 7-day open decision thread stays indexed.
    assert get_tracked_thread_index().peek_thread(thread_id=700) is not None
    assert get_active_applicant_index().peek_applicant_application_ids(
        server_id=100,
        applicant_user_id=200,
    ) == frozenset({10})

    # Rejected with immediate thread_deleted_at evicts both indexes.
    wl_app2 = make_app(
        app_id=10,
        status=GuildApplicationStatus.WAITLISTED,
        thread_id=700,
        waitlist_position=2,
        card_resend_pending=True,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=wl_app2))
    rejected = await reject_guild_application(
        server_id=100,
        application_id=10,
        resolved_by_user_id=300,
        admin_note="No fit",
        curr_time=NOW,
        thread_deleted_at=NOW,
    )
    assert rejected is not None and rejected.application.status == GuildApplicationStatus.REJECTED
    assert rejected.application.card_resend_pending is False
    assert get_tracked_thread_index().peek_thread(thread_id=700) is None
    assert (
        get_active_applicant_index().peek_applicant_application_ids(
            server_id=100,
            applicant_user_id=200,
        )
        == frozenset()
    )

    # Cancel also evicts both indexes and clears thread_delete_after.
    wl_app3 = make_app(
        app_id=10,
        status=GuildApplicationStatus.WAITLISTED,
        thread_id=700,
        waitlist_position=1,
        card_resend_pending=True,
    )
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=wl_app3))
    cancelled = await cancel_guild_application(
        server_id=100,
        application_id=10,
        resolution_reason=GuildApplicationResolutionReason.APPLICANT_CANCELLED,
        curr_time=NOW,
    )
    assert cancelled is not None and cancelled.application.status == GuildApplicationStatus.USER_CANCELLED
    assert cancelled.application.card_resend_pending is False

    bypassed_row = make_app(app_id=50, status=GuildApplicationStatus.ACCEPTED, thread_deleted_at=NOW)
    monkeypatch.setattr(executors, "select_active_guild_application", AsyncMock(return_value=None))
    monkeypatch.setattr(mutation_executors, "insert_guild_application_row", AsyncMock(return_value=bypassed_row))
    inserted_bypass = await create_bypassed_accepted_application(
        guild_config_id=1,
        server_id=100,
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=200,
        resolved_by_user_id=300,
        curr_time=NOW,
    )
    assert inserted_bypass.status == GuildApplicationStatus.ACCEPTED

    # Bypass rejects when a concurrent active application exists.
    monkeypatch.setattr(
        executors,
        "select_active_guild_application",
        AsyncMock(return_value=make_app(app_id=77, status=GuildApplicationStatus.DRAFT)),
    )
    with pytest.raises(ActiveGuildApplicationExistsError):
        await create_bypassed_accepted_application(
            guild_config_id=1,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            resolved_by_user_id=300,
            curr_time=NOW,
        )

    # Missing or mismatched guild_config_id raises GuildApplicationGuildConfigNotFoundError.
    monkeypatch.setattr(
        mutation_executors,
        "select_application_guild_exists_matching",
        AsyncMock(return_value=False),
    )
    with pytest.raises(GuildApplicationGuildConfigNotFoundError):
        await create_bypassed_accepted_application(
            guild_config_id=999,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            resolved_by_user_id=300,
            curr_time=NOW,
        )

    # FK 23503 fallback translates cleanly to GuildApplicationGuildConfigNotFoundError.
    monkeypatch.setattr(
        mutation_executors,
        "select_application_guild_exists_matching",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(executors, "select_active_guild_application", AsyncMock(return_value=None))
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
        await create_bypassed_accepted_application(
            guild_config_id=1,
            server_id=100,
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            resolved_by_user_id=300,
            curr_time=NOW,
        )

    # Resolving a threadless application clears thread_delete_after so it is not orphaned in the cleanup index.
    threadless_open = make_app(app_id=88, status=GuildApplicationStatus.OPEN, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=threadless_open))
    threadless_accepted = await accept_guild_application(
        server_id=100,
        application_id=88,
        resolved_by_user_id=300,
        curr_time=NOW,
        thread_delete_after=LATER,
    )
    assert threadless_accepted is not None and threadless_accepted.application.thread_delete_after is None

    threadless_open2 = make_app(app_id=89, status=GuildApplicationStatus.OPEN, thread_id=None)
    monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=threadless_open2))
    threadless_rejected = await reject_guild_application(
        server_id=100,
        application_id=89,
        resolved_by_user_id=300,
        admin_note="No fit",
        curr_time=NOW,
        thread_delete_after=LATER,
    )
    assert threadless_rejected is not None and threadless_rejected.application.thread_delete_after is None


async def test_waitlisted_resolution_flushes_terminal_state_before_compaction(monkeypatch: pytest.MonkeyPatch):
    # Guard against ck_guild_applications_waitlist_position_status: every flush must see a valid status/position pair.
    events: list[str] = []
    active_app: dict[str, GuildApplication] = {}

    async def _checked_flush() -> None:
        app = active_app["row"]
        if app.status in (GuildApplicationStatus.WAITLIST_PENDING, GuildApplicationStatus.WAITLISTED):
            assert app.waitlist_position is not None
        else:
            assert app.waitlist_position is None
        events.append(f"flush:{app.status.value}")

    async def _record_compact(**_kwargs: object) -> tuple[WaitlistPositionShift, ...]:
        events.append("compact")
        return ()

    session = MagicMock()
    session.flush = AsyncMock(side_effect=_checked_flush)
    tx_cm = MagicMock()
    tx_cm.__aenter__ = AsyncMock(return_value=None)
    tx_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=tx_cm)

    @asynccontextmanager
    async def _checked_tx() -> AsyncIterator[MagicMock]:
        yield session

    monkeypatch.setattr(client, "get_transaction", _checked_tx)
    monkeypatch.setattr(mutation_executors, "compact_waitlist_after_removal", _record_compact)

    for action_name, expected_status in (
        ("accept", GuildApplicationStatus.ACCEPTED),
        ("reject", GuildApplicationStatus.REJECTED),
        ("cancel", GuildApplicationStatus.USER_CANCELLED),
    ):
        events.clear()
        wl_row = make_app(app_id=10, status=GuildApplicationStatus.WAITLISTED, waitlist_position=1)
        active_app["row"] = wl_row
        monkeypatch.setattr(executors, "select_guild_application", AsyncMock(return_value=wl_row))
        if action_name == "accept":
            await accept_guild_application(server_id=100, application_id=10, resolved_by_user_id=300, curr_time=NOW)
        elif action_name == "reject":
            await reject_guild_application(
                server_id=100,
                application_id=10,
                resolved_by_user_id=300,
                admin_note="No fit",
                curr_time=NOW,
            )
        else:
            await cancel_guild_application(
                server_id=100,
                application_id=10,
                resolution_reason=GuildApplicationResolutionReason.APPLICANT_CANCELLED,
                curr_time=NOW,
            )
        assert events == [f"flush:{expected_status.value}", "compact"]
