"""Unit tests for `views.rotation_v2.availability_view`."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord

from data.rotation_v2.constants import RotationAccess, RotationStatus
from data.rotation_v2.types import RotationRecord
from services.classicrank.constants import CLASSICRANK_LIST_SOURCE_FOOTER
from services.rotation_v2.queries import RotationAvailabilityResult, RotationAvailableMemberEntry
from views.context import ViewContext
from views.rotation_v2 import availability_view as availability_view_mod
from views.rotation_v2.availability_view import RotationAvailabilityView

NOW = datetime(2026, 12, 29, 6, 0, 0, tzinfo=UTC)


def _rotation() -> RotationRecord:
    return RotationRecord(
        id=uuid4(),
        server_id=100,
        channel_id=200,
        name="Main Rot",
        alias="main",
        access=RotationAccess.PUBLIC,
        description=None,
        role_id=None,
        status=RotationStatus.RUNNING,
        horizon_end_utc=NOW + timedelta(hours=24),
        sticky_message_id=None,
        started_at=NOW,
        created_by=1,
        created_at=NOW,
        updated_at=NOW,
    )


def _entry(user_id: int, *, level: int | None = None, name: str | None = None) -> RotationAvailableMemberEntry:
    return RotationAvailableMemberEntry(
        user_id=user_id,
        available_until_utc=NOW + timedelta(hours=2),
        remaining=timedelta(hours=2),
        extends_beyond_lookahead=False,
        character_name=name,
        character_level=level,
    )


def _view_ctx(*, author_id: int = 10) -> ViewContext:
    return ViewContext(author_id=author_id, embed_color=0x336699, bot=None, guild=None)


def _collect_text(view: discord.ui.LayoutView) -> str:
    parts: list[str] = []
    for child in view.walk_children():
        content = getattr(child, "content", None)
        if isinstance(content, str):
            parts.append(content)
    return "\n".join(parts)


async def test_single_page_stops_and_shows_classicrank_footer_only_when_level_present() -> None:
    result_without_level = RotationAvailabilityResult(
        rotation=_rotation(),
        target_utc=NOW,
        is_now=True,
        requester_timezone="UTC",
        lookahead_days=7,
        total_member_count=1,
        entries=(_entry(1, name="Hero", level=None),),
    )
    view_no_level = RotationAvailabilityView(
        view_ctx=_view_ctx(),
        result=result_without_level,
        display_names={"1": "Alice"},
        page_size=10,
        is_ephemeral=True,
    )
    assert view_no_level.is_finished() is True
    assert CLASSICRANK_LIST_SOURCE_FOOTER not in _collect_text(view_no_level)
    assert "Alice" in _collect_text(view_no_level)

    result_with_level = RotationAvailabilityResult(
        rotation=_rotation(),
        target_utc=NOW,
        is_now=True,
        requester_timezone="UTC",
        lookahead_days=7,
        total_member_count=1,
        entries=(_entry(1, name="Hero", level=150),),
    )
    view_with_level = RotationAvailabilityView(
        view_ctx=_view_ctx(),
        result=result_with_level,
        display_names={"1": "Alice"},
        page_size=10,
        is_ephemeral=True,
    )
    assert CLASSICRANK_LIST_SOURCE_FOOTER in _collect_text(view_with_level)


async def test_pagination_is_caller_only_and_updates_footer_per_page() -> None:
    entries = (
        _entry(1, name="HeroOne", level=120),
        _entry(2, name="HeroTwo", level=None),
    )
    result = RotationAvailabilityResult(
        rotation=_rotation(),
        target_utc=NOW,
        is_now=False,
        requester_timezone="UTC",
        lookahead_days=7,
        total_member_count=2,
        entries=entries,
    )
    view = RotationAvailabilityView(
        view_ctx=_view_ctx(author_id=42),
        result=result,
        display_names={"1": "Alice", "2": "Bob"},
        page_size=1,
        is_ephemeral=False,
    )
    assert view.total_pages == 2
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False
    assert CLASSICRANK_LIST_SOURCE_FOOTER in _collect_text(view)

    # Non-caller is rejected.
    other_interaction = MagicMock(spec=discord.Interaction)
    other_interaction.guild = MagicMock(id=100)
    other_interaction.user = MagicMock(id=999)
    other_interaction.message = None
    other_interaction.response = MagicMock(
        defer=AsyncMock(),
        send_message=AsyncMock(),
        is_done=MagicMock(return_value=False),
    )
    other_interaction.followup = MagicMock(send=AsyncMock())
    await view.next_button.callback(other_interaction)
    # Non-caller is rejected synchronously before deferring.
    other_interaction.response.send_message.assert_awaited_once()
    other_interaction.response.defer.assert_not_awaited()
    assert view.page == 0

    # Caller advances to page 2.
    caller_interaction = MagicMock(spec=discord.Interaction)
    caller_interaction.guild = MagicMock(id=100)
    caller_interaction.user = MagicMock(id=42)
    caller_interaction.message = MagicMock()
    caller_interaction.response = MagicMock(
        defer=AsyncMock(),
        edit_message=AsyncMock(),
        is_done=MagicMock(return_value=False),
    )
    caller_interaction.edit_original_response = AsyncMock()
    with patch("views.interaction_auth.check_user_restriction", new=AsyncMock(return_value=None)):
        await view.next_button.callback(caller_interaction)
    caller_interaction.response.defer.assert_awaited_once()
    caller_interaction.response.edit_message.assert_awaited_once()
    assert view.page == 1
    assert view.prev_button.disabled is False
    assert view.next_button.disabled is True
    assert "Bob" in _collect_text(view)
    assert CLASSICRANK_LIST_SOURCE_FOOTER not in _collect_text(view)

    # Timeout disables buttons and edits message.
    view.message = MagicMock(edit=AsyncMock())
    await view.on_timeout()
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True
    view.message.edit.assert_awaited_once()


async def test_pagination_racing_with_timeout_keeps_controls_disabled() -> None:
    entries = (
        _entry(1, name="HeroOne", level=120),
        _entry(2, name="HeroTwo", level=None),
    )
    result = RotationAvailabilityResult(
        rotation=_rotation(),
        target_utc=NOW,
        is_now=False,
        requester_timezone="UTC",
        lookahead_days=7,
        total_member_count=2,
        entries=entries,
    )
    view = RotationAvailabilityView(
        view_ctx=_view_ctx(author_id=42),
        result=result,
        display_names={"1": "Alice", "2": "Bob"},
        page_size=1,
        is_ephemeral=False,
    )
    view.message = MagicMock(edit=AsyncMock())

    gate = asyncio.Event()
    entered_auth = asyncio.Event()

    async def _slow_auth(**_kwargs):
        entered_auth.set()
        await gate.wait()
        return True

    caller_interaction = MagicMock(spec=discord.Interaction)
    caller_interaction.guild = MagicMock(id=100)
    caller_interaction.user = MagicMock(id=42)
    caller_interaction.message = view.message
    caller_interaction.response = MagicMock(defer=AsyncMock(), is_done=MagicMock(return_value=False))
    caller_interaction.edit_original_response = AsyncMock()

    with patch.object(availability_view_mod, "defer_and_authorize_caller_interaction", side_effect=_slow_auth):
        click_task = asyncio.create_task(view.next_button.callback(caller_interaction))
        await entered_auth.wait()
        await view.on_timeout()
        gate.set()
        await click_task

    assert view.page == 0
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True
    view.message.edit.assert_awaited_once()
    caller_interaction.edit_original_response.assert_not_awaited()
