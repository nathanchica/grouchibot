from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest

from data.party.constants import PartyAccess
from data.rotation.constants import RotationStatus
from data.rotation.types import RotationMembersPage, RotationSummary, RotationTeamSummary
from services.rotation.errors import RotationError
from services.rotation.types import (
    JoinRotationResult,
    LeaveRotationResult,
    RotationInfoCardData,
    RotationMembersViewData,
    RotationPrerequisiteFailure,
    RotationRosterMemberEntry,
)
from tests.factories import make_party_member, make_rotation
from utils.interactions import DeferredNoticeMode
from views import common as common_views
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, ViewContext
from views.rotation import info_view as info_module
from views.rotation.formatting.common import ROTATION_NO_LONGER_EXISTS_ERROR
from views.rotation.info_view import RotationInfoView


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _make_interaction(
    *,
    guild_id: int = 1,
    user_id: int = 100,
    message: object | None = None,
) -> SimpleNamespace:
    guild = SimpleNamespace(
        id=guild_id,
        get_member=MagicMock(return_value=None),
        get_role=MagicMock(return_value=object()),
    )
    user = SimpleNamespace(id=user_id, display_name="Alice")
    is_done = MagicMock(return_value=False)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    response = SimpleNamespace(
        is_done=is_done,
        defer=AsyncMock(side_effect=_defer),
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


async def _defer_auth_ok(
    *,
    interaction: object,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
    **_kwargs: object,
) -> bool:
    if deferred_mode is DeferredNoticeMode.MESSAGE_UPDATE:
        await interaction.response.defer()  # type: ignore[attr-defined]
    return True


def _make_summary(*, member_count: int = 1) -> RotationSummary:
    rot_id = uuid4()
    return RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description="24/7 map",
        role_id=888,
        channel_id=555,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=member_count,
        teams=(RotationTeamSummary(team_id=uuid4(), name="Team 1", sort_order=1, slot_count=2),),
    )


async def test_rotation_info_view_init_validation_and_from_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(info_module, "resolve_display_names", AsyncMock(return_value={"100": "Alice"}))
    rot = make_rotation(
        id=uuid4(),
        server_id=1,
        name="Henesys Map",
        alias="hene",
        role_id=888,
        channel_id=555,
        leader_ids=(100,),
    )
    view_ctx = ViewContext(author_id=100, embed_color=0x336699)
    view = await RotationInfoView.from_rotation(view_ctx=view_ctx, rotation=rot)
    try:
        text = _collect_text(view.container)
        assert "## [hene] Henesys Map `Stopped`" in text
        assert "### Channel\n<#555>" in text
        assert text.index("### Channel\n<#555>") < text.index("### Leaders")
        assert "<@&888>" in text
        assert "[Alice](https://discord.com/users/100)" in text
        assert "**Team 1** (0 slots)" in text
    finally:
        view.stop()

    summary = _make_summary()
    with pytest.raises(ValueError, match="positive integer"):
        RotationInfoView(view_ctx=view_ctx, summary=summary, page_size=0)
    with pytest.raises(ValueError, match="positive integer"):
        RotationInfoView(view_ctx=view_ctx, summary=summary, page_size=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="members_page is required"):
        RotationInfoView(view_ctx=view_ctx, summary=summary, mode="roster")


async def test_rotation_info_view_join_and_leave_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(info_module, "defer_and_authorize_guild_user_interaction", _defer_auth_ok)
    rot = make_rotation(id=uuid4(), server_id=1, name="Henesys Map", alias="hene", channel_id=555, leader_ids=(100,))
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    summary = _make_summary(member_count=0)
    updated_summary = replace(summary, rotation_id=rot.id, member_count=1)

    monkeypatch.setattr(
        info_module,
        "join_server_rotation",
        AsyncMock(
            return_value=JoinRotationResult(
                rotation=rot,
                member=make_party_member(party_id=rot.id, user_id=200, joined_at=now),
                active_character_name="HeroMain",
                role_warnings=("role_assign_failed",),
            )
        ),
    )
    monkeypatch.setattr(
        info_module,
        "load_rotation_info_card",
        AsyncMock(return_value=RotationInfoCardData(summary=updated_summary, display_names={"100": "Alice"})),
    )

    msg_obj = SimpleNamespace(id=777, edit=AsyncMock())
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=100),
        summary=replace(summary, rotation_id=rot.id),
        display_names={"100": "Alice"},
    )
    try:
        join_inter = _make_interaction(user_id=200, message=msg_obj)
        await view.join_button.callback(join_inter)  # type: ignore[arg-type]
        assert view.message is msg_obj
        assert view.summary.member_count == 1
        join_inter.edit_original_response.assert_awaited_once()
        join_inter.followup.send.assert_awaited_once()
        join_msg = join_inter.followup.send.await_args.args[0]
        assert "HeroMain" in join_msg
        assert "Could not assign the rotation role" in join_msg
        assert join_inter.followup.send.await_args.kwargs["ephemeral"] is True

        # Leave button refreshes card and sends ephemeral confirmation.
        monkeypatch.setattr(
            info_module,
            "leave_server_rotation",
            AsyncMock(return_value=LeaveRotationResult(rotation=rot)),
        )
        leave_inter = _make_interaction(user_id=200)
        await view.leave_button.callback(leave_inter)  # type: ignore[arg-type]
        leave_inter.edit_original_response.assert_awaited_once()
        leave_inter.followup.send.assert_awaited_once()
        assert "You left rotation **Henesys Map**" in leave_inter.followup.send.await_args.args[0]

        # Prerequisite failure sends ephemeral notice without refreshing.
        monkeypatch.setattr(
            info_module,
            "join_server_rotation",
            AsyncMock(
                side_effect=RotationError.prerequisites_not_met(
                    alias="hene",
                    user_id=200,
                    missing_prerequisites=(RotationPrerequisiteFailure.MISSING_TIMEZONE,),
                )
            ),
        )
        fail_inter = _make_interaction(user_id=200)
        await view.join_button.callback(fail_inter)  # type: ignore[arg-type]
        assert "/settings timezone" in fail_inter.followup.send.await_args.args[0]

        # Missing rotation stops view and renders deleted layout.
        monkeypatch.setattr(
            info_module,
            "leave_server_rotation",
            AsyncMock(side_effect=RotationError.not_found(rotation_id=str(rot.id))),
        )
        missing_inter = _make_interaction(user_id=200)
        await view.leave_button.callback(missing_inter)  # type: ignore[arg-type]
        assert view.join_button.disabled is True
        assert ROTATION_NO_LONGER_EXISTS_ERROR in missing_inter.followup.send.await_args.args[0]
        msg_obj.edit.assert_awaited_once()
    finally:
        view.stop()


async def test_rotation_info_view_skips_confirmation_when_refresh_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(info_module, "defer_and_authorize_guild_user_interaction", _defer_auth_ok)
    rot = make_rotation(id=uuid4(), server_id=1, name="Henesys Map", alias="hene", channel_id=555, leader_ids=(100,))
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    summary = replace(_make_summary(member_count=0), rotation_id=rot.id)

    monkeypatch.setattr(
        info_module,
        "join_server_rotation",
        AsyncMock(
            return_value=JoinRotationResult(
                rotation=rot,
                member=make_party_member(party_id=rot.id, user_id=200, joined_at=now),
                active_character_name="HeroMain",
            )
        ),
    )
    monkeypatch.setattr(
        info_module,
        "leave_server_rotation",
        AsyncMock(return_value=LeaveRotationResult(rotation=rot)),
    )

    view = RotationInfoView(
        view_ctx=ViewContext(author_id=100),
        summary=summary,
        display_names={"100": "Alice"},
    )
    try:
        # Refresh fails with a generic error after join: only the error notice is sent, not "Joined rotation".
        monkeypatch.setattr(info_module, "load_rotation_info_card", AsyncMock(side_effect=RuntimeError("db fail")))
        join_inter = _make_interaction(user_id=200)
        await view.join_button.callback(join_inter)  # type: ignore[arg-type]
        join_inter.followup.send.assert_awaited_once()
        assert "Joined rotation" not in join_inter.followup.send.await_args.args[0]

        # Refresh fails with ROTATION_NOT_FOUND after leave: only the missing notice is sent, not "You left rotation".
        monkeypatch.setattr(
            info_module,
            "load_rotation_info_card",
            AsyncMock(side_effect=RotationError.not_found(rotation_id=str(rot.id))),
        )
        leave_inter = _make_interaction(user_id=200)
        await view.leave_button.callback(leave_inter)  # type: ignore[arg-type]
        leave_inter.followup.send.assert_awaited_once()
        assert ROTATION_NO_LONGER_EXISTS_ERROR in leave_inter.followup.send.await_args.args[0]
        assert "You left rotation" not in leave_inter.followup.send.await_args.args[0]
    finally:
        view.stop()


async def test_rotation_info_view_roster_pagination_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    summary = _make_summary(member_count=20)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)

    def _make_members_data(page: int) -> RotationMembersViewData:
        uid = 200 + page
        member = make_party_member(party_id=summary.rotation_id, user_id=uid, joined_at=now)
        entry = RotationRosterMemberEntry(
            member=member,
            display_name=f"Player{page}",
            is_leader=(page == 0),
            character_name=f"Char{page}",
            character_level=150 + page,
        )
        return RotationMembersViewData(
            summary=summary,
            page=RotationMembersPage(members=(member,), page=page, page_size=15, total_count=20, total_pages=2),
            entries=(entry,),
            display_names={str(uid): f"Player{page}"},
        )

    monkeypatch.setattr(
        info_module,
        "load_rotation_members_page",
        AsyncMock(side_effect=lambda **kw: _make_members_data(kw["page"])),
    )
    monkeypatch.setattr(
        info_module,
        "load_rotation_info_card",
        AsyncMock(return_value=RotationInfoCardData(summary=summary, display_names={"100": "Alice"})),
    )

    eph_inter = _make_interaction(user_id=100)
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=100),
        summary=summary,
        display_names={"100": "Alice"},
        is_ephemeral=True,
        interaction=eph_inter,  # type: ignore[arg-type]
    )
    try:
        # Non-caller cannot switch to roster mode.
        other_inter = _make_interaction(user_id=999)
        await view.view_roster_button.callback(other_inter)  # type: ignore[arg-type]
        assert other_inter.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR

        # Caller switches to roster page 0.
        caller_inter = _make_interaction(user_id=100)
        await view.view_roster_button.callback(caller_inter)  # type: ignore[arg-type]
        assert view.mode == "roster"
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is False
        roster_text = _collect_text(view.container)
        assert "Char0 (Lv. 150)" in roster_text
        assert "Page 1 of 2" in roster_text

        # Caller advances to page 1.
        next_inter = _make_interaction(user_id=100)
        await view.next_button.callback(next_inter)  # type: ignore[arg-type]
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        assert "Char1 (Lv. 151)" in _collect_text(view.container)

        # Caller returns to info mode.
        back_inter = _make_interaction(user_id=100)
        await view.rotation_info_button.callback(back_inter)  # type: ignore[arg-type]
        assert view.mode == "info"

        # Ephemeral timeout edits original response.
        await view.on_timeout()
        assert view.join_button.disabled is True
        eph_inter.edit_original_response.assert_awaited_once()
    finally:
        view.stop()
