"""Shared constants and builders for guild application lifecycle mutation tests."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

from data.guild_applications.models import GuildApplication
from domain.guild_applications.constants import GuildApplicationStatus

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=7)


def make_app(
    *,
    app_id: int = 10,
    server_id: int = 100,
    applicant_user_id: int = 200,
    status: GuildApplicationStatus = GuildApplicationStatus.DRAFT,
    submitted_at: datetime | None = None,
    thread_id: int | None = None,
    waitlist_position: int | None = None,
    card_revision: int = 0,
    card_resend_pending: bool = False,
    edit_prompt_message_id: int | None = None,
    is_manual_waitlist: bool = False,
    waitlist_added_by_user_id: int | None = None,
    assigned_waitlist_role_id: int | None = None,
    thread_delete_after: datetime | None = None,
    thread_deleted_at: datetime | None = None,
    removal_card_cleanup_pending: bool = False,
    removal_thread_cleanup_pending: bool = False,
    removal_waitlist_role_cleanup_pending: bool = False,
    removal_waitlist_role_id: int | None = None,
) -> GuildApplication:
    effective_submitted_at = (
        submitted_at
        if submitted_at is not None
        else (NOW if status != GuildApplicationStatus.DRAFT and not is_manual_waitlist else None)
    )
    return GuildApplication(
        id=app_id,
        guild_config_id=None if status == GuildApplicationStatus.GUILD_REMOVED else 1,
        server_id=server_id,
        world="windia",
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=applicant_user_id,
        status=status,
        submitted_at=effective_submitted_at,
        thread_id=thread_id,
        waitlist_position=waitlist_position,
        card_revision=card_revision,
        card_resend_pending=card_resend_pending,
        edit_prompt_message_id=edit_prompt_message_id,
        is_manual_waitlist=is_manual_waitlist,
        waitlist_added_by_user_id=waitlist_added_by_user_id,
        assigned_waitlist_role_id=assigned_waitlist_role_id,
        thread_delete_after=thread_delete_after,
        thread_deleted_at=thread_deleted_at,
        removal_card_cleanup_pending=removal_card_cleanup_pending,
        removal_thread_cleanup_pending=removal_thread_cleanup_pending,
        removal_waitlist_role_cleanup_pending=removal_waitlist_role_cleanup_pending,
        removal_waitlist_role_id=removal_waitlist_role_id,
        last_activity_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


def make_failing_flush_session_ctx(exc: Exception):
    session = MagicMock()
    session.flush = AsyncMock(side_effect=exc)
    tx_cm = MagicMock()
    tx_cm.__aenter__ = AsyncMock(return_value=None)
    tx_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=tx_cm)

    @asynccontextmanager
    async def _ctx() -> AsyncIterator[MagicMock]:
        yield session

    return _ctx
