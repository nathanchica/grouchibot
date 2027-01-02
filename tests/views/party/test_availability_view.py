from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest

from data.party.constants import PartyAccess, PartyCategory
from data.party.types import PartySummary
from domain.classicrank.models import ClassicRankCharacter
from services.common import BlockedRoleRestriction, TimeoutRestriction
from services.party.types import AvailablePartyMemberEntry, PartyAvailabilityResult
from utils.constants import BOT_ACCESS_DENIED_ERROR
from views import interaction_auth
from views.classicrank.formatting import CLASSICRANK_LIST_SOURCE_FOOTER
from views.context import ViewContext
from views.formatting import format_timeout_notice
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR
from views.party.availability_view import PartyAvailabilityView


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _collect_action_buttons(container: discord.ui.Container) -> list[discord.ui.Button]:
    buttons: list[discord.ui.Button] = []
    for child in container.children:
        if isinstance(child, discord.ui.ActionRow):
            for btn in child.children:
                if isinstance(btn, discord.ui.Button):
                    buttons.append(btn)
    return buttons


def _make_interaction(
    *,
    guild_id: int = 1,
    user_id: int = 100,
    message: object | None = None,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, get_member=MagicMock(return_value=None))
    user = SimpleNamespace(id=user_id, display_name="Alice")
    response = SimpleNamespace(
        is_done=MagicMock(return_value=False),
        defer=AsyncMock(),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        user=user,
        client=SimpleNamespace(get_user=MagicMock(return_value=None)),
        message=message,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


def _make_summary(*, member_count: int = 23) -> PartySummary:
    return PartySummary(
        party_id=uuid4(),
        server_id=1,
        name="Zakum Squad",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(100,),
        member_count=member_count,
    )


def _make_entries(*, count: int, base_time: datetime) -> tuple[AvailablePartyMemberEntry, ...]:
    return tuple(
        AvailablePartyMemberEntry(
            user_id=1000 + i,
            display_name=f"Member{i}",
            available_until_utc=base_time + timedelta(hours=2),
            remaining=timedelta(hours=2),
            character_name=f"Char{i}",
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name=f"Char{i}",
                display_name=f"Char{i}",
                level=200 - i,
                job="Night Lord",
                fame=10,
                profile_url=f"https://classicrank.com/chars/Char{i}",
            ),
        )
        for i in range(1, count + 1)
    )


async def test_party_availability_view_empty_single_page_and_worst_case_limits() -> None:
    view_ctx = ViewContext(author_id=100, embed_color=0x336699)
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="positive"):
        PartyAvailabilityView(
            view_ctx=view_ctx,
            result=PartyAvailabilityResult(summary=_make_summary(member_count=0), target_utc=curr_time, is_now=True),
            page_size=0,
        )
    with pytest.raises(ValueError, match="integer"):
        PartyAvailabilityView(
            view_ctx=view_ctx,
            result=PartyAvailabilityResult(summary=_make_summary(member_count=0), target_utc=curr_time, is_now=True),
            page_size=True,
        )

    # Empty state: no footer, no pagination row, stopped immediately
    empty_view = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=PartyAvailabilityResult(summary=_make_summary(member_count=0), target_utc=curr_time, is_now=True),
    )
    assert empty_view.total_pages == 1
    assert empty_view.is_finished() is True
    assert empty_view.container.accent_color == 0x336699
    assert _collect_action_buttons(empty_view.container) == []
    empty_text = _collect_text(empty_view.container)
    assert "No active members in this party." in empty_text
    assert "available member" not in empty_text

    # Single-page state (<= 10 entries): shows footer, no pagination ActionRow, stopped immediately
    entries_10 = _make_entries(count=10, base_time=curr_time)
    single_view = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=PartyAvailabilityResult(
            summary=_make_summary(member_count=10),
            target_utc=curr_time,
            is_now=True,
            entries=entries_10,
        ),
    )
    assert single_view.total_pages == 1
    assert single_view.is_finished() is True
    assert _collect_action_buttons(single_view.container) == []
    single_text = _collect_text(single_view.container)
    assert "10 available members" in single_text
    assert "**1.**" in single_text and "**10.**" in single_text
    assert single_view.content_length() < 4000

    # Worst-case 10 entries with max-length escaped names/jobs & 2,048-char ClassicRank URLs stay under 4000 chars
    worst_entries = tuple(
        AvailablePartyMemberEntry(
            user_id=100_000_000_000_000_000 + i,
            display_name="*" * 32,
            available_until_utc=curr_time + timedelta(days=2, hours=3, minutes=15),
            remaining=timedelta(days=2, hours=3, minutes=15),
            character_name="W" * 12,
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="W" * 12,
                display_name="W" * 12,
                level=200,
                job="*" * 64,
                fame=999,
                profile_url="https://classicrank.com/" + ("a" * 2024),
            ),
        )
        for i in range(10)
    )
    worst_summary = PartySummary(
        party_id=uuid4(),
        server_id=1,
        name="*" * 50,
        alias="_" * 8,
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(100,),
        member_count=10,
    )
    worst_view = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=PartyAvailabilityResult(
            summary=worst_summary,
            target_utc=curr_time + timedelta(hours=2),
            is_now=False,
            entries=worst_entries,
        ),
    )
    assert worst_view.content_length() < 4000
    worst_text = _collect_text(worst_view.container)
    assert ("https://classicrank.com/" + ("a" * 2024)) not in worst_text
    assert CLASSICRANK_LIST_SOURCE_FOOTER in worst_text
    assert CLASSICRANK_LIST_SOURCE_FOOTER not in empty_text


async def test_party_availability_view_pagination_caller_guards_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    view_ctx = ViewContext(author_id=100, embed_color=0xABCDEF)
    result = PartyAvailabilityResult(
        summary=_make_summary(member_count=23),
        target_utc=curr_time + timedelta(hours=1),
        is_now=False,
        entries=_make_entries(count=23, base_time=curr_time),
    )
    view = PartyAvailabilityView(view_ctx=view_ctx, result=result, page_size=10)
    try:
        assert view.total_pages == 3
        assert view.page == 0
        assert view.is_finished() is False
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is False
        buttons = _collect_action_buttons(view.container)
        assert buttons == [view.prev_button, view.next_button]

        page0_text = _collect_text(view.container)
        assert "Page 1 of 3 • 23 available members" in page0_text
        assert "**1.**" in page0_text and "**10.**" in page0_text and "**11.**" not in page0_text

        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))

        # Non-caller rejected
        other_inter = _make_interaction(user_id=999)
        await view.next_button.callback(other_inter)  # type: ignore[arg-type]
        other_inter.response.send_message.assert_awaited_once_with(CALLER_ONLY_USER_CONTROL_ERROR, ephemeral=True)
        assert view.page == 0

        # Blocked role & timeout restrictions rejected
        monkeypatch.setattr(
            interaction_auth,
            "check_user_restriction",
            AsyncMock(return_value=BlockedRoleRestriction()),
        )
        blocked_inter = _make_interaction(user_id=100)
        await view.next_button.callback(blocked_inter)  # type: ignore[arg-type]
        blocked_inter.response.send_message.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)
        assert view.page == 0

        expires_at = curr_time + timedelta(hours=2)
        monkeypatch.setattr(
            interaction_auth,
            "check_user_restriction",
            AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
        )
        timeout_inter = _make_interaction(user_id=100)
        await view.next_button.callback(timeout_inter)  # type: ignore[arg-type]
        timeout_inter.response.send_message.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )
        assert view.page == 0

        # Allowed caller interactions
        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))

        # Boundary no-op click while already on page 0 defers without editing
        noop_inter = _make_interaction(user_id=100)
        await view.prev_button.callback(noop_inter)  # type: ignore[arg-type]
        noop_inter.response.defer.assert_awaited_once()
        noop_inter.response.edit_message.assert_not_awaited()
        assert view.page == 0

        # Next -> page 1
        msg_obj = SimpleNamespace(id=555, edit=AsyncMock())
        next_inter_1 = _make_interaction(user_id=100, message=msg_obj)
        await view.next_button.callback(next_inter_1)  # type: ignore[arg-type]
        assert view.message is msg_obj
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is False
        assert next_inter_1.response.edit_message.await_args.kwargs["view"] is view
        assert (
            next_inter_1.response.edit_message.await_args.kwargs["allowed_mentions"].to_dict()
            == discord.AllowedMentions.none().to_dict()
        )
        page1_text = _collect_text(view.container)
        assert "Page 2 of 3 • 23 available members" in page1_text
        assert "**11.**" in page1_text and "**20.**" in page1_text and "**21.**" not in page1_text

        # Next -> page 2
        next_inter_2 = _make_interaction(user_id=100)
        await view.next_button.callback(next_inter_2)  # type: ignore[arg-type]
        assert view.page == 2
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        page2_text = _collect_text(view.container)
        assert "Page 3 of 3 • 23 available members" in page2_text
        assert "**21.**" in page2_text and "**23.**" in page2_text and "**20.**" not in page2_text

        # Previous -> page 1
        prev_inter = _make_interaction(user_id=100)
        await view.prev_button.callback(prev_inter)  # type: ignore[arg-type]
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is False

        # Timeout disables buttons and edits published message cleanly
        await view.on_timeout()
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is True
        msg_obj.edit.assert_awaited_once()
        assert msg_obj.edit.await_args.kwargs["view"] is view
        assert msg_obj.edit.await_args.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

        # Swallows NotFound / HTTPException on timeout, and handles view.message is None
        msg_obj.edit.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="x"), "missing")  # type: ignore[arg-type]
        await view.on_timeout()
        msg_obj.edit.side_effect = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "err")  # type: ignore[arg-type]
        await view.on_timeout()
        view.message = None
        await view.on_timeout()
    finally:
        view.stop()


async def test_party_availability_view_rotation_entity_label_and_ephemeral_timeout() -> None:
    view_ctx = ViewContext(author_id=100, embed_color=0x336699)
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)

    empty_now = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=PartyAvailabilityResult(summary=_make_summary(member_count=0), target_utc=curr_time, is_now=True),
        entity_label="rotation",
    )
    assert "No active members in this rotation." in _collect_text(empty_now.container)

    none_now = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=PartyAvailabilityResult(summary=_make_summary(member_count=2), target_utc=curr_time, is_now=True),
        entity_label="rotation",
    )
    assert "No members of this rotation are available right now." in _collect_text(none_now.container)

    none_later = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=PartyAvailabilityResult(summary=_make_summary(member_count=2), target_utc=curr_time, is_now=False),
        entity_label="rotation",
    )
    assert "No members of this rotation are available at that time." in _collect_text(none_later.container)

    ephemeral_inter = _make_interaction(user_id=100, message=SimpleNamespace(id=999, edit=AsyncMock()))
    entries = _make_entries(count=15, base_time=curr_time)
    eph_view = PartyAvailabilityView(
        view_ctx=view_ctx,
        result=PartyAvailabilityResult(
            summary=_make_summary(member_count=15),
            target_utc=curr_time,
            is_now=True,
            entries=entries,
        ),
        entity_label="rotation",
        is_ephemeral=True,
        interaction=ephemeral_inter,  # type: ignore[arg-type]
    )
    try:
        await eph_view.on_timeout()
        ephemeral_inter.edit_original_response.assert_awaited_once()
        assert ephemeral_inter.edit_original_response.await_args.kwargs["view"] is eph_view
    finally:
        eph_view.stop()
