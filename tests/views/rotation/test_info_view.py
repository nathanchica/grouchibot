from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest

from data.classicrank.types import ClassicRankCharacter
from data.party.constants import PartyAccess
from data.rotation.constants import RotationCheckinStatus, RotationStatus
from data.rotation.types import (
    RotationMembersPage,
    RotationSlotSummary,
    RotationSummary,
    RotationTeamSummary,
)
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import ClassicRankLookupResult, ClassicRankLookupSource
from services.rotation.errors import RotationError
from services.rotation.types import (
    JoinRotationResult,
    LeaveRotationResult,
    RotationInfoCardData,
    RotationMembersViewData,
    RotationPrerequisiteFailure,
    RotationRosterMemberEntry,
    RotationTeamInspectorData,
)
from tests.factories import make_party_member, make_rotation
from utils.interactions import DeferredNoticeMode
from views import common as common_views
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, ViewContext
from views.rotation import info_view as info_module
from views.rotation.formatting.common import ROTATION_NO_LONGER_EXISTS_ERROR
from views.rotation.info_view import RotationInfoView
from views.user_characters.character_view import CharacterView
from views.user_characters.formatting import format_classicrank_error_message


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
        cr_char = (
            ClassicRankCharacter(
                world="windia",
                name=f"Char{page}",
                display_name=f"Char{page}",
                level=150 + page,
                job="Hero",
                fame=10,
            )
            if page == 0
            else None
        )
        entry = RotationRosterMemberEntry(
            member=member,
            display_name=f"Player{page}",
            is_leader=(page == 0),
            character_name=f"Char{page}",
            character_level=150 + page,
            classicrank_character=cr_char,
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
        assert (
            "`\u00a01` **Char0** • Hero Lv. 150\n`\u00a0\u00a0` [Player0](https://discord.com/users/200) (Leader)"
            in roster_text
        )
        assert "Page 1 of 2" in roster_text

        # Caller advances to page 1.
        next_inter = _make_interaction(user_id=100)
        await view.next_button.callback(next_inter)  # type: ignore[arg-type]
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        assert "`16` **Char1** • Lv. 151\n`\u00a0\u00a0` [Player1](https://discord.com/users/201)" in _collect_text(
            view.container
        )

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


def _has_select(item: object) -> bool:
    if isinstance(item, discord.ui.Select):
        return True
    return any(_has_select(child) for child in getattr(item, "children", ()))


def _make_26_slot_summary(*, status: RotationStatus = RotationStatus.STOPPED) -> RotationSummary:
    team_1_id = uuid4()
    team_2_id = uuid4()
    return RotationSummary(
        rotation_id=uuid4(),
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description="24/7 grind",
        role_id=888,
        channel_id=555,
        status=status,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=5,
        teams=(
            RotationTeamSummary(
                team_id=team_1_id,
                name="ch19",
                sort_order=1,
                slot_count=20,
                seeded_slot_count=5,
                active_slot_count=12,
            ),
            RotationTeamSummary(
                team_id=team_2_id,
                name="ch20",
                sort_order=2,
                slot_count=6,
                seeded_slot_count=0,
                active_slot_count=4,
            ),
        ),
    )


async def test_rotation_info_view_inline_vs_compact_and_team_inspector_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    monkeypatch.setattr(info_module, "defer_and_authorize_guild_user_interaction", _defer_auth_ok)

    # 1. Mode="team" validation guards.
    base_summary = _make_summary()
    view_ctx = ViewContext(author_id=100)
    with pytest.raises(ValueError, match="inspected_team_id is required"):
        RotationInfoView(view_ctx=view_ctx, summary=base_summary, mode="team")
    with pytest.raises(ValueError, match="must match a team"):
        RotationInfoView(view_ctx=view_ctx, summary=base_summary, mode="team", inspected_team_id=uuid4())

    # 2. Inline slot mode (<= 25 slots) renders slots inline without mounting a Team Select.
    t1_id = uuid4()
    inline_summary = RotationSummary(
        rotation_id=uuid4(),
        server_id=1,
        name="Henesys Map",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.RUNNING,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(100,),
        member_count=3,
        teams=(
            RotationTeamSummary(
                team_id=t1_id,
                name="ch19",
                sort_order=1,
                slot_count=2,
                slots=(
                    RotationSlotSummary(
                        slot_id=uuid4(),
                        team_id=t1_id,
                        name="Top",
                        sort_order=1,
                        active_user_id=200,
                        active_checkin_status=RotationCheckinStatus.SEEKING_FILL,
                        priority_count=2,
                    ),
                    RotationSlotSummary(
                        slot_id=uuid4(),
                        team_id=t1_id,
                        name="Mid",
                        sort_order=2,
                        active_user_id=100,
                        active_checkin_status=RotationCheckinStatus.CONFIRMED,
                    ),
                    RotationSlotSummary(
                        slot_id=uuid4(),
                        team_id=t1_id,
                        name="Bottom",
                        sort_order=3,
                    ),
                ),
                active_slot_count=2,
            ),
        ),
    )
    inline_view = RotationInfoView(
        view_ctx=view_ctx,
        summary=inline_summary,
        display_names={"100": "Alice", "200": "Bob"},
    )
    try:
        assert _has_select(inline_view.container) is False
        inline_text = _collect_text(inline_view.container)
        assert "**Top** - [Bob](https://discord.com/users/200) [Needs Cover] • 2 priority" in inline_text
        assert "**Mid** - [Alice](https://discord.com/users/100)" in inline_text
        assert "**Bottom** - OPEN" in inline_text
    finally:
        inline_view.stop()

    # Running compact mode (> 25 slots) renders active counts in team select descriptions.
    compact_running_summary = _make_26_slot_summary(status=RotationStatus.RUNNING)
    compact_running_view = RotationInfoView(
        view_ctx=view_ctx,
        summary=compact_running_summary,
        display_names={"100": "Alice"},
    )
    try:
        assert [opt.description for opt in compact_running_view.team_select.options] == [
            "12/20 active",
            "4/6 active",
        ]
    finally:
        compact_running_view.stop()

    # 3. Compact summary mode (26 slots) mounts Team Select and transitions to Team Inspector.
    compact_summary = _make_26_slot_summary(status=RotationStatus.STOPPED)
    team_1, team_2 = compact_summary.teams
    team_2_slots = tuple(
        RotationSlotSummary(
            slot_id=uuid4(),
            team_id=team_2.team_id,
            name=f"Slot {idx}",
            sort_order=idx,
            seeded_user_id=100 if idx == 1 else None,
            seeded_duration_seconds=5400 if idx == 1 else None,
            priority_count=1 if idx == 2 else 0,
        )
        for idx in range(1, 7)
    )
    inspector_data = RotationTeamInspectorData(
        summary=compact_summary,
        team=team_2,
        slots=team_2_slots,
        display_names={"100": "Alice"},
    )
    monkeypatch.setattr(info_module, "load_rotation_team_inspector", AsyncMock(return_value=inspector_data))
    monkeypatch.setattr(
        info_module,
        "load_rotation_info_card",
        AsyncMock(return_value=RotationInfoCardData(summary=compact_summary, display_names={"100": "Alice"})),
    )

    view = RotationInfoView(
        view_ctx=view_ctx,
        summary=compact_summary,
        display_names={"100": "Alice"},
    )
    try:
        assert _has_select(view.container) is True
        assert [opt.label for opt in view.team_select.options] == ["ch19", "ch20"]
        assert view.team_select.options[0].description == "20 slots, 5 seeded"
        overview_text = _collect_text(view.container)
        assert "• **ch19** - 20 slots, 5 seeded" in overview_text
        assert "• **ch20** - 6 slots" in overview_text

        # Non-caller cannot use the Team Select dropdown.
        other_inter = _make_interaction(user_id=999)
        view.team_select._values = [str(team_2.team_id)]
        await view.team_select.callback(other_inter)  # type: ignore[arg-type]
        assert other_inter.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR
        assert view.mode == "info"

        # Caller selects ch20 -> enters Team Inspector mode (Channel & Leaders omitted, All Teams visible).
        select_inter = _make_interaction(user_id=100)
        view.team_select._values = [str(team_2.team_id)]
        await view.team_select.callback(select_inter)  # type: ignore[arg-type]
        assert view.mode == "team"
        assert view.inspected_team_id == team_2.team_id
        assert [opt.default for opt in view.team_select.options] == [False, True]
        inspector_text = _collect_text(view.container)
        assert "### ch20 (6 slots)" in inspector_text
        assert "**Slot 1** - Seeded: [Alice](https://discord.com/users/100) (1h 30m)" in inspector_text
        assert "**Slot 2** - OPEN • 1 priority" in inspector_text
        assert "### Channel" not in inspector_text
        assert "### Leaders" not in inspector_text

        # Join while in Team Inspector mode preserves Team Inspector mode when still > 25 slots.
        rot = make_rotation(id=compact_summary.rotation_id, server_id=1, name="Henesys Map", alias="hene")
        now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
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
        updated_compact = replace(compact_summary, member_count=6)
        monkeypatch.setattr(
            info_module,
            "load_rotation_team_inspector",
            AsyncMock(
                return_value=RotationTeamInspectorData(
                    summary=updated_compact,
                    team=team_2,
                    slots=team_2_slots,
                    display_names={"100": "Alice"},
                )
            ),
        )
        join_inter = _make_interaction(user_id=200)
        await view.join_button.callback(join_inter)  # type: ignore[arg-type]
        assert view.mode == "team"
        assert view.summary.member_count == 6

        # All Teams button enforces caller check and returns cleanly to Overview mode.
        other_overview_inter = _make_interaction(user_id=999)
        await view.overview_button.callback(other_overview_inter)  # type: ignore[arg-type]
        assert other_overview_inter.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR
        assert view.mode == "team"

        overview_inter = _make_interaction(user_id=100)
        await view.overview_button.callback(overview_inter)  # type: ignore[arg-type]
        assert view.mode == "info"
        assert view.inspected_team_id is None
        assert _has_select(view.container) is True

        # Re-enter Team Inspector mode, then verify Leave falls back to Overview when <= 25 slots remain.
        monkeypatch.setattr(info_module, "load_rotation_team_inspector", AsyncMock(return_value=inspector_data))
        reselect_inter = _make_interaction(user_id=100)
        view.team_select._values = [str(team_2.team_id)]
        await view.team_select.callback(reselect_inter)  # type: ignore[arg-type]
        assert view.mode == "team"

        monkeypatch.setattr(
            info_module,
            "leave_server_rotation",
            AsyncMock(return_value=LeaveRotationResult(rotation=rot)),
        )
        shrunk_summary = replace(
            compact_summary,
            teams=(replace(team_1, slot_count=10, seeded_slot_count=0), team_2),
        )
        monkeypatch.setattr(
            info_module,
            "load_rotation_team_inspector",
            AsyncMock(
                return_value=RotationTeamInspectorData(
                    summary=shrunk_summary,
                    team=team_2,
                    slots=team_2_slots,
                    display_names={"100": "Alice"},
                )
            ),
        )
        leave_inter = _make_interaction(user_id=200)
        await view.leave_button.callback(leave_inter)  # type: ignore[arg-type]
        assert view.mode == "info"
        assert _has_select(view.container) is False

        # Concurrent shrink to <= 25 slots on Team Select falls back to inline Overview mode.
        view.set_summary_data(summary=compact_summary)
        shrunk_inline_summary = replace(
            compact_summary,
            teams=(
                replace(team_1, slot_count=10, seeded_slot_count=0),
                replace(team_2, slots=team_2_slots),
            ),
        )
        monkeypatch.setattr(
            info_module,
            "load_rotation_team_inspector",
            AsyncMock(
                return_value=RotationTeamInspectorData(
                    summary=shrunk_inline_summary,
                    team=team_2,
                    slots=team_2_slots,
                    display_names={"100": "Alice"},
                )
            ),
        )
        shrink_select_inter = _make_interaction(user_id=100)
        view.team_select._values = [str(team_2.team_id)]
        await view.team_select.callback(shrink_select_inter)  # type: ignore[arg-type]
        assert view.mode == "info"
        assert view.inspected_team_id is None
        assert _has_select(view.container) is False
        shrunk_text = _collect_text(view.container)
        assert "### Channel" in shrunk_text
        assert "### Leaders" in shrunk_text
        assert "**Slot 1** - Seeded: [Alice](https://discord.com/users/100) (1h 30m)" in shrunk_text

        # Concurrent team deletion on Team Select refreshes back to Overview with ephemeral error notice.
        view.set_summary_data(summary=compact_summary)
        monkeypatch.setattr(
            info_module,
            "load_rotation_team_inspector",
            AsyncMock(side_effect=RotationError.team_not_found(team_name="ch20", alias="hene")),
        )
        missing_team_inter = _make_interaction(user_id=100)
        view.team_select._values = [str(team_2.team_id)]
        await view.team_select.callback(missing_team_inter)  # type: ignore[arg-type]
        assert view.mode == "info"
        assert "Could not find team" in missing_team_inter.followup.send.await_args.args[0]

        # Concurrent team deletion during Join refresh also falls back to Overview cleanly.
        view.set_team_inspector_data(summary=compact_summary, team=team_2, slots=team_2_slots)
        join_fallback_inter = _make_interaction(user_id=200)
        await view.join_button.callback(join_fallback_inter)  # type: ignore[arg-type]
        assert view.mode == "info"

        # Timeout disables Team Select and All Teams button.
        msg_obj = SimpleNamespace(id=777, edit=AsyncMock())
        view.message = msg_obj  # type: ignore[assignment]
        view.set_team_inspector_data(summary=compact_summary, team=team_2, slots=team_2_slots)
        await view.on_timeout()
        assert view.team_select.disabled is True
        assert view.overview_button.disabled is True
        msg_obj.edit.assert_awaited_once()
    finally:
        view.stop()


def test_worst_case_rotation_info_view_stays_strictly_under_4000_chars() -> None:
    rot_id = uuid4()
    leader_ids = tuple(100_000_000_000_000_000 + idx for idx in range(25))
    leader_names = {str(uid): "*" * 30 for uid in leader_ids}

    # 1. Overview mode at 25 leaders + 25 teams x 25 slots (625 slots) with markdown-heavy max-length names.
    teams_625 = tuple(
        RotationTeamSummary(
            team_id=uuid4(),
            name="*" * 50,
            sort_order=idx + 1,
            slot_count=25,
            seeded_slot_count=25,
            active_slot_count=25,
        )
        for idx in range(25)
    )
    summary_625 = RotationSummary(
        rotation_id=rot_id,
        server_id=1,
        name="*" * 50,
        alias="_" * 8,
        access=PartyAccess.PRIVATE,
        description="*" * 50,
        role_id=999_999_999_999_999_999,
        channel_id=999_999_999_999_999_999,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=leader_ids,
        member_count=1000,
        teams=teams_625,
    )
    view_625 = RotationInfoView(
        view_ctx=ViewContext(author_id=100, embed_color=0x112233),
        summary=summary_625,
        display_names=leader_names,
    )
    try:
        assert view_625.content_length() < 4000
        assert len(view_625.team_select.options) == 25
        assert all(len(opt.label) <= 100 for opt in view_625.team_select.options)
    finally:
        view_625.stop()

    # 2. Overview mode at 25 leaders + 25 teams x 1 slot (25 inline slots) with max-length markdown-heavy names.
    teams_25 = tuple(
        RotationTeamSummary(
            team_id=uuid4(),
            name="*" * 50,
            sort_order=idx + 1,
            slot_count=1,
            slots=(
                RotationSlotSummary(
                    slot_id=uuid4(),
                    team_id=uuid4(),
                    name="*" * 30,
                    sort_order=1,
                    seeded_user_id=leader_ids[idx],
                    seeded_duration_seconds=18 * 3600 + 30 * 60,
                    priority_count=25,
                ),
            ),
            seeded_slot_count=1,
        )
        for idx in range(25)
    )
    summary_25 = replace(summary_625, teams=teams_25)
    view_25 = RotationInfoView(
        view_ctx=ViewContext(author_id=100, embed_color=0x112233),
        summary=summary_25,
        display_names=leader_names,
    )
    try:
        assert view_25.content_length() < 4000
        assert _has_select(view_25.container) is False
    finally:
        view_25.stop()

    # 3. Team Inspector mode viewing a 25-slot team with max-length 50-char team name and 30-char slot names.
    inspected_team = teams_625[0]
    slots_25 = tuple(
        RotationSlotSummary(
            slot_id=uuid4(),
            team_id=inspected_team.team_id,
            name="[" * 30,
            sort_order=idx + 1,
            active_user_id=leader_ids[idx],
            active_checkin_status=RotationCheckinStatus.SEEKING_FILL,
            priority_count=25,
        )
        for idx in range(25)
    )
    inspector_view = RotationInfoView(
        view_ctx=ViewContext(author_id=100, embed_color=0x112233),
        summary=replace(summary_625, status=RotationStatus.RUNNING),
        display_names=leader_names,
        inspected_team_id=inspected_team.team_id,
        inspected_slots=slots_25,
        mode="team",
    )
    try:
        assert inspector_view.content_length() < 4000
        assert _has_select(inspector_view.container) is True
    finally:
        inspector_view.stop()

    # 4. Roster mode on page 67 with 15 worst-case entries (32-char names, Leader badge, 25-char chars, 80-char jobs).
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    worst_members = tuple(
        make_party_member(party_id=rot_id, user_id=100_000_000_000_000_000 + idx, joined_at=now) for idx in range(15)
    )
    worst_roster_entries = tuple(
        RotationRosterMemberEntry(
            member=member,
            display_name="*" * 32,
            is_leader=True,
            character_name="*" * 25,
            character_level=200,
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="*" * 25,
                display_name="*" * 25,
                level=200,
                job="*" * 80,
                fame=10,
            ),
        )
        for member in worst_members
    )
    worst_roster_page = RotationMembersPage(
        members=worst_members,
        page=66,
        page_size=15,
        total_count=1000,
        total_pages=67,
    )
    roster_view = RotationInfoView(
        view_ctx=ViewContext(author_id=100, embed_color=0x112233),
        summary=summary_625,
        display_names=leader_names,
        members_page=worst_roster_page,
        roster_entries=worst_roster_entries,
        mode="roster",
    )
    try:
        assert roster_view.content_length() < 4000
    finally:
        roster_view.stop()


async def test_rotation_info_view_roster_character_select_and_unregistered_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    summary = _make_summary()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)

    m1 = make_party_member(party_id=summary.rotation_id, user_id=201, joined_at=now)
    m2 = make_party_member(party_id=summary.rotation_id, user_id=202, joined_at=now)
    m3 = make_party_member(party_id=summary.rotation_id, user_id=203, joined_at=now)
    m4 = make_party_member(party_id=summary.rotation_id, user_id=204, joined_at=now)

    page0_data = RotationMembersViewData(
        summary=summary,
        page=RotationMembersPage(members=(m1, m2, m3), page=0, page_size=3, total_count=4, total_pages=2),
        entries=(
            RotationRosterMemberEntry(
                member=m1,
                display_name="Alice",
                is_leader=True,
                character_name="HeroMain",
                character_level=180,
                classicrank_character=ClassicRankCharacter(
                    world="windia",
                    name="HeroMain",
                    display_name="HeroMain",
                    level=180,
                    job="Hero",
                    fame=10,
                ),
            ),
            RotationRosterMemberEntry(
                member=m2,
                display_name="Bob",
                is_leader=False,
                character_name=None,
            ),
            RotationRosterMemberEntry(
                member=m3,
                display_name="Cara",
                is_leader=False,
                character_name="BishopAlt",
                character_level=150,
            ),
        ),
        display_names={"201": "Alice", "202": "Bob", "203": "Cara"},
    )
    page1_unregistered = RotationMembersViewData(
        summary=summary,
        page=RotationMembersPage(members=(m4,), page=1, page_size=3, total_count=4, total_pages=2),
        entries=(
            RotationRosterMemberEntry(
                member=m4,
                display_name="Dan",
                is_leader=False,
                character_name=None,
            ),
        ),
        display_names={"204": "Dan"},
    )

    monkeypatch.setattr(
        info_module,
        "load_rotation_members_page",
        AsyncMock(side_effect=lambda **kw: page0_data if kw["page"] == 0 else page1_unregistered),
    )
    monkeypatch.setattr(
        info_module,
        "load_rotation_info_card",
        AsyncMock(return_value=RotationInfoCardData(summary=summary, display_names={"100": "Alice"})),
    )

    list_msg = SimpleNamespace(id=999, edit=AsyncMock())
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=100, embed_color=0x336699),
        summary=summary,
        display_names={"100": "Alice"},
        page_size=3,
    )
    view.message = list_msg
    try:
        # Info mode has no roster select mounted.
        assert view.roster_character_select.has_options is False
        assert not _has_select(view.container)

        # Switch to Roster mode -> select sits above pagination + Rotation info row, skipping unregistered Bob.
        await view.view_roster_button.callback(_make_interaction(user_id=100))  # type: ignore[arg-type]
        action_rows = [c for c in view.container.children if isinstance(c, discord.ui.ActionRow)]
        assert len(action_rows) == 2
        assert list(action_rows[0].children) == [view.roster_character_select]
        assert list(action_rows[1].children) == [view.prev_button, view.rotation_info_button, view.next_button]
        assert [opt.label for opt in view.roster_character_select.options] == [
            "#1 HeroMain • Hero Lv. 180",
            "#3 BishopAlt • Lv. 150",
        ]
        assert [opt.description for opt in view.roster_character_select.options] == ["Alice (Leader)", "Cara"]
        assert [opt.value for opt in view.roster_character_select.options] == ["0", "2"]

        # Non-caller cannot use the roster character select.
        other_inter = _make_interaction(user_id=999)
        view.roster_character_select._values = ["0"]
        await view.roster_character_select.callback(other_inter)  # type: ignore[arg-type]
        other_inter.response.send_message.assert_awaited_once_with(CALLER_ONLY_USER_CONTROL_ERROR, ephemeral=True)

        # Authorized caller selects #1 HeroMain -> sends CharacterView publicly and resets roster card.
        lookup_result = ClassicRankLookupResult(
            character=ClassicRankCharacter(
                world="windia",
                name="HeroMain",
                display_name="HeroMain",
                level=180,
                job="Hero",
                fame=10,
            ),
            fetched_at=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
            source=ClassicRankLookupSource.API,
        )
        ok_inter = _make_interaction(user_id=100)
        view.roster_character_select._values = ["0"]
        with patch(
            "views.user_characters.character_view.lookup_classicrank_character",
            new=AsyncMock(return_value=lookup_result),
        ) as mock_lookup:
            await view.roster_character_select.callback(ok_inter)  # type: ignore[arg-type]
        mock_lookup.assert_awaited_once_with(name="HeroMain")
        send_kwargs = ok_inter.followup.send.await_args.kwargs
        assert isinstance(send_kwargs["view"], CharacterView)
        assert send_kwargs["view"].result is lookup_result
        assert send_kwargs["view"].embed_color == 0x336699
        assert send_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
        list_msg.edit.assert_awaited_once()

        # ClassicRankError sends ephemeral followup notice and resets roster card.
        list_msg.edit.reset_mock()
        err = ClassicRankError.not_found(name="HeroMain", world="windia")
        err_inter = _make_interaction(user_id=100)
        err_inter.delete_original_response = AsyncMock()
        view.roster_character_select._values = ["0"]
        with patch(
            "views.user_characters.character_view.lookup_classicrank_character",
            new=AsyncMock(side_effect=err),
        ):
            await view.roster_character_select.callback(err_inter)  # type: ignore[arg-type]
        err_inter.followup.send.assert_awaited_once_with(
            format_classicrank_error_message(error=err),
            ephemeral=True,
        )
        list_msg.edit.assert_awaited_once()

        # Page with only unregistered members omits the select dropdown.
        await view.next_button.callback(_make_interaction(user_id=100))  # type: ignore[arg-type]
        assert view.roster_character_select.has_options is False
        assert not _has_select(view.container)

        # Returning to page 0 and then Info mode clears select options; timeout disables select.
        await view.prev_button.callback(_make_interaction(user_id=100))  # type: ignore[arg-type]
        assert view.roster_character_select.has_options is True
        await view.on_timeout()
        assert view.roster_character_select.disabled is True

        view._disabled = False
        await view.rotation_info_button.callback(_make_interaction(user_id=100))  # type: ignore[arg-type]
        assert view.mode == "info"
        assert view.roster_character_select.has_options is False
        assert not _has_select(view.container)

        # Resetting roster selection while no longer in roster mode is a no-op.
        list_msg.edit.reset_mock()
        await view.reset_roster_selection()
        list_msg.edit.assert_not_awaited()

        # Page 1 option values continue from the global row index (not reset to "0").
        page1_registered = RotationMembersViewData(
            summary=summary,
            page=RotationMembersPage(members=(m4,), page=1, page_size=3, total_count=4, total_pages=2),
            entries=(
                RotationRosterMemberEntry(
                    member=m4,
                    display_name="Dan",
                    is_leader=False,
                    character_name="DanMain",
                    character_level=160,
                ),
            ),
            display_names={"204": "Dan"},
        )
        view.set_roster_page_data(
            summary=page1_registered.summary,
            members_page=page1_registered.page,
            entries=page1_registered.entries,
        )
        assert [opt.label for opt in view.roster_character_select.options] == ["#4 DanMain • Lv. 160"]
        assert [opt.value for opt in view.roster_character_select.options] == ["3"]
    finally:
        view.stop()
