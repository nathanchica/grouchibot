"""Tests for `views/rotation_v2/info_view.py`."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord

from data.rotation_v2.constants import RotationBlockState
from data.rotation_v2.types import RotationSlotSummary, RotationTeamSummary
from services.rotation_v2.common import RotationActor
from services.rotation_v2.constants import RotationMemberRemoveReason
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.members import JoinRotationResult, RemoveMemberResult
from services.rotation_v2.queries import RotationRosterEntry, RotationRosterPageResult
from tests.views.rotation_v2.helpers import make_rotation, make_schedule_result, make_summary
from utils.interactions import DeferredNoticeMode
from utils.timezone import get_timezone_info
from views.common import ViewContext
from views.rotation_v2.info_view import RotationInfoView
from views.rotation_v2.schedule_image import RotationSchedulePayload


def _make_interaction(*, user_id: int = 1, guild_id: int = 100) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=user_id)
    interaction.guild = SimpleNamespace(id=guild_id, chunked=False, members=[])
    interaction.client = MagicMock()
    interaction.message = MagicMock()
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.defer = AsyncMock()
    interaction.edit_original_response = AsyncMock(return_value=MagicMock())
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


async def test_info_view_join_leave_and_refresh():
    summary = make_summary()
    joined_cb = AsyncMock(return_value=("role_assign_missing_permissions",))
    left_cb = AsyncMock(return_value=())
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=1),
        summary=summary,
        on_member_joined=joined_cb,
        on_member_left=left_cb,
    )
    interaction = _make_interaction(user_id=22)
    join_res = JoinRotationResult(rotation=summary.rotation, user_id=22, primary_character_name="Hero")

    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=22)),
        ),
        patch("views.rotation_v2.info_view.join_rotation", new=AsyncMock(return_value=join_res)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(return_value=summary)),
        patch("views.rotation_v2.info_view.resolve_display_names", new=AsyncMock(return_value={"1": "Lead"})),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
        patch("views.rotation_v2.info_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await view.join_button.callback(interaction)
    joined_cb.assert_awaited_once_with(interaction, join_res)
    mock_notice.assert_awaited_once()

    leave_res = RemoveMemberResult(
        rotation=summary.rotation,
        removed_user_id=22,
        reason=RotationMemberRemoveReason.LEFT,
        self_removed=True,
        removed_from_roster=True,
        removed_priority_slot_ids=(),
        cleared_seed_slot_ids=(),
        vacated_blocks=(),
        closed_sessions=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(),
        cancelled_fill_ids=(),
        cancelled_fill_message_ids=(),
    )
    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=22)),
        ),
        patch("views.rotation_v2.info_view.leave_rotation", new=AsyncMock(return_value=leave_res)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(return_value=summary)),
        patch("views.rotation_v2.info_view.resolve_display_names", new=AsyncMock(return_value={"1": "Lead"})),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
        patch("views.rotation_v2.info_view.send_ephemeral_notice", new=AsyncMock()) as mock_leave_notice,
    ):
        await view.leave_button.callback(interaction)
    left_cb.assert_awaited_once_with(interaction, leave_res)
    mock_leave_notice.assert_awaited_once()


async def test_info_view_large_rotation_team_inspector_and_deleted_team_fallback():
    rot = make_rotation()
    t1, t2 = uuid4(), uuid4()
    slots_t1 = tuple(
        RotationSlotSummary(
            slot_id=uuid4(),
            team_id=t1,
            name=f"S{i}",
            sort_order=i,
            active_user_id=10,
            active_state=RotationBlockState.CONFIRMED,
        )
        for i in range(26)
    )
    large_summary = make_summary(
        rotation=rot,
        teams=(
            RotationTeamSummary(team_id=t1, name="Alpha", sort_order=0, slot_count=26, slots=slots_t1),
            RotationTeamSummary(team_id=t2, name="Beta", sort_order=1, slot_count=0, slots=()),
        ),
    )
    view = RotationInfoView(view_ctx=ViewContext(author_id=1), summary=large_summary)
    assert view._should_show_team_select() is True

    view.team_select._values = [str(t1)]
    with (
        patch("views.rotation_v2.info_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(return_value=large_summary)),
        patch("views.rotation_v2.info_view.resolve_display_names", new=AsyncMock(return_value={"10": "Alice"})),
        patch("views.rotation_v2.info_view.edit_view_from_interaction", new=AsyncMock()),
    ):
        await view.team_select.callback(_make_interaction())
    assert view.mode == "team"
    assert view.inspected_team_id == t1

    # Selecting a team that disappeared concurrently falls back to Overview mode.
    deleted_team_id = uuid4()
    view.team_select._values = [str(deleted_team_id)]
    with (
        patch("views.rotation_v2.info_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(return_value=large_summary)),
        patch("views.rotation_v2.info_view.resolve_display_names", new=AsyncMock(return_value={"1": "Lead"})),
        patch("views.rotation_v2.info_view.edit_view_from_interaction", new=AsyncMock()),
        patch("views.rotation_v2.info_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await view.team_select.callback(_make_interaction())
    assert view.mode == "info"
    mock_notice.assert_awaited_once()


async def test_info_view_roster_mode_pagination_and_schedule_shortcut():
    summary = make_summary()
    view = RotationInfoView(view_ctx=ViewContext(author_id=1), summary=summary)

    # Schedule shortcut (mounted in Overview mode) opens an ephemeral RotationScheduleView
    # and must not seed resolve_schedule_player_labels with Discord display names.
    view.display_names["10"] = "DiscordNick"
    schedule_res = make_schedule_result()
    tz_info = get_timezone_info(iana="America/New_York", curr_time=schedule_res.now_utc)
    fake_payload = RotationSchedulePayload(embed=discord.Embed(title="Sched"), file=None)
    sched_interaction = _make_interaction(user_id=55)
    resolve_labels_mock = AsyncMock(return_value={10: "AliceChar"})
    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch("views.rotation_v2.schedule_view.get_rotation_schedule", new=AsyncMock(return_value=schedule_res)),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=resolve_labels_mock,
        ),
        patch(
            "views.rotation_v2.schedule_view.RotationScheduleView.build_current_payload",
            new=AsyncMock(return_value=fake_payload),
        ),
    ):
        await view.schedule_button.callback(sched_interaction)
    resolve_labels_mock.assert_awaited_once()
    assert resolve_labels_mock.await_args is not None
    assert resolve_labels_mock.await_args.kwargs["existing"] is None
    sched_interaction.edit_original_response.assert_awaited_once()
    sent_view = sched_interaction.edit_original_response.await_args.kwargs["view"]
    assert sent_view.is_ephemeral is True
    assert sent_view.timezone == "America/New_York"

    roster_page = RotationRosterPageResult(
        rotation=summary.rotation,
        entries=(
            RotationRosterEntry(
                user_id=10,
                joined_at=datetime(2026, 12, 20, 0, 0, tzinfo=UTC),
                is_leader=True,
                primary_character_name="NightLord",
                primary_character_level=140,
            ),
        ),
        page=0,
        page_size=15,
        total_count=1,
        total_pages=1,
    )
    with (
        patch("views.rotation_v2.info_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(return_value=summary)),
        patch("views.rotation_v2.info_view.list_rotation_roster_page", new=AsyncMock(return_value=roster_page)),
        patch("views.rotation_v2.info_view.resolve_display_names", new=AsyncMock(return_value={"10": "Alice"})),
        patch("views.rotation_v2.info_view.edit_view_from_interaction", new=AsyncMock()),
    ):
        await view.view_roster_button.callback(_make_interaction())
    assert view.mode == "roster"
    assert view.roster_character_select.has_options is True

    # Missing rotation transitions card to terminal deleted layout.
    with (
        patch("views.rotation_v2.info_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.info_view.get_rotation_view",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_found()),
        ),
        patch("views.rotation_v2.info_view.send_deferred_ephemeral_notice", new=AsyncMock()),
        patch("views.rotation_v2.info_view.safe_edit_layout_view", new=AsyncMock()),
    ):
        await view.rotation_info_button.callback(_make_interaction())
    assert view.is_finished() is True
    assert view.join_button.disabled is True


async def test_info_view_join_leave_send_confirmation_on_refresh_failure_and_orphan_missing():
    summary = make_summary()
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=1),
        summary=summary,
        is_ephemeral=True,
        interaction=None,
        on_member_joined=AsyncMock(return_value=("role_assign_missing_permissions",)),
        on_member_left=AsyncMock(return_value=("role_unassign_failed",)),
    )
    join_res = JoinRotationResult(rotation=summary.rotation, user_id=22, primary_character_name="Hero")
    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=22)),
        ),
        patch("views.rotation_v2.info_view.join_rotation", new=AsyncMock(return_value=join_res)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(side_effect=RuntimeError("db blip"))),
        patch("views.rotation_v2.info_view.send_ephemeral_notice", new=AsyncMock()) as mock_join_notice,
    ):
        await view.join_button.callback(_make_interaction(user_id=22))
    mock_join_notice.assert_awaited_once()
    assert mock_join_notice.await_args is not None
    join_msg = mock_join_notice.await_args.kwargs["message"]
    assert "Joined rotation" in join_msg
    assert "Manage Roles" in join_msg
    assert "display could not be updated" in join_msg

    leave_res = RemoveMemberResult(
        rotation=summary.rotation,
        removed_user_id=22,
        reason=RotationMemberRemoveReason.LEFT,
        self_removed=True,
        removed_from_roster=True,
        removed_priority_slot_ids=(),
        cleared_seed_slot_ids=(),
        vacated_blocks=(),
        closed_sessions=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(),
        cancelled_fill_ids=(),
        cancelled_fill_message_ids=(),
    )
    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=22)),
        ),
        patch("views.rotation_v2.info_view.leave_rotation", new=AsyncMock(return_value=leave_res)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(side_effect=RuntimeError("db blip"))),
        patch("views.rotation_v2.info_view.send_ephemeral_notice", new=AsyncMock()) as mock_leave_notice,
    ):
        await view.leave_button.callback(_make_interaction(user_id=22))
    mock_leave_notice.assert_awaited_once()
    assert mock_leave_notice.await_args is not None
    leave_msg = mock_leave_notice.await_args.kwargs["message"]
    assert "You left rotation" in leave_msg
    assert "display could not be updated" in leave_msg

    # Ephemeral card with self.interaction=None still disables controls via the active MESSAGE_UPDATE interaction.
    active_inter = _make_interaction(user_id=1)
    active_inter.response.is_done = MagicMock(return_value=True)
    with (
        patch("views.rotation_v2.info_view.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_missing_notice,
        patch(
            "views.rotation_v2.info_view.safe_edit_view_from_interaction",
            new=AsyncMock(return_value=True),
        ) as mock_edit,
    ):
        await view.handle_rotation_missing(
            active_inter,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        )
    mock_missing_notice.assert_awaited_once()
    mock_edit.assert_awaited_once()
    assert view.join_button.disabled is True


async def test_info_view_update_lock_prevents_resurrection_and_schedule_missing_closes_parent():
    summary = make_summary()
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=1),
        summary=summary,
        is_ephemeral=False,
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_summary(**_kwargs):
        started.set()
        await release.wait()
        return summary

    with (
        patch("views.rotation_v2.info_view.get_rotation_view", new=_slow_summary),
        patch("views.rotation_v2.info_view.resolve_display_names", new=AsyncMock(return_value={"1": "Lead"})),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()) as mock_edit,
        patch("views.rotation_v2.info_view.send_deferred_ephemeral_notice", new=AsyncMock()),
        patch("views.rotation_v2.info_view.safe_edit_layout_view", new=AsyncMock()),
    ):
        refresh_task = asyncio.create_task(view.refresh_from_interaction(interaction=_make_interaction()))
        await started.wait()
        missing_task = asyncio.create_task(
            view.handle_rotation_missing(_make_interaction(), deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE)
        )
        timeout_task = asyncio.create_task(view.on_timeout())
        release.set()
        refreshed = await refresh_task
        await missing_task
        await timeout_task

    assert refreshed is True
    assert view._deleted is True
    assert view.is_finished() is True
    assert view.join_button.disabled is True
    mock_edit.assert_awaited_once()

    # _open_schedule_preview hitting ROTATION_NOT_FOUND closes the parent card with EPHEMERAL_THINKING.
    sched_parent = RotationInfoView(view_ctx=ViewContext(author_id=1), summary=summary)
    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=None)),
        ),
        patch(
            "views.rotation_v2.schedule_view.get_rotation_schedule",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_found()),
        ),
        patch("views.rotation_v2.info_view.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_sched_notice,
        patch("views.rotation_v2.info_view.safe_edit_layout_view", new=AsyncMock()),
    ):
        await sched_parent.schedule_button.callback(_make_interaction(user_id=55))
    assert sched_parent._deleted is True
    assert sched_parent.is_finished() is True
    assert mock_sched_notice.await_args is not None
    assert mock_sched_notice.await_args.kwargs["deferred_mode"] is DeferredNoticeMode.EPHEMERAL_THINKING


async def test_info_view_membership_service_errors_and_missing_rotation():
    summary = make_summary()
    view = RotationInfoView(view_ctx=ViewContext(author_id=1), summary=summary)
    already_err = RotationV2ServiceError.already_in_roster(user_id=22)

    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=22)),
        ),
        patch("views.rotation_v2.info_view.join_rotation", new=AsyncMock(side_effect=already_err)),
        patch("views.rotation_v2.info_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await view.join_button.callback(_make_interaction(user_id=22))
    assert view.is_finished() is False
    mock_notice.assert_awaited_once()
    assert mock_notice.await_args is not None
    assert "already" in mock_notice.await_args.kwargs["message"].lower()

    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=22)),
        ),
        patch(
            "views.rotation_v2.info_view.leave_rotation",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_found()),
        ),
        patch("views.rotation_v2.info_view.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_missing,
        patch("views.rotation_v2.info_view.safe_edit_layout_view", new=AsyncMock()),
    ):
        await view.leave_button.callback(_make_interaction(user_id=22))
    assert view._deleted is True
    assert view.is_finished() is True
    assert view.join_button.disabled is True
    mock_missing.assert_awaited_once()


async def test_info_view_overview_button_from_team_mode_and_schedule_team_fallback_and_error():
    rot = make_rotation()
    t1, t2 = uuid4(), uuid4()
    slots_t1 = tuple(
        RotationSlotSummary(
            slot_id=uuid4(),
            team_id=t1,
            name=f"S{i}",
            sort_order=i,
            active_user_id=10,
            active_state=RotationBlockState.CONFIRMED,
        )
        for i in range(26)
    )
    large_summary = make_summary(
        rotation=rot,
        teams=(
            RotationTeamSummary(team_id=t1, name="Alpha", sort_order=0, slot_count=26, slots=slots_t1),
            RotationTeamSummary(team_id=t2, name="Beta", sort_order=1, slot_count=0, slots=()),
        ),
    )
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=1),
        summary=large_summary,
        mode="team",
        inspected_team_id=t1,
    )

    # TEAM_NOT_FOUND retries schedule load with team=None and opens the ephemeral schedule view.
    schedule_res = make_schedule_result()
    tz_info = get_timezone_info(iana="America/New_York", curr_time=schedule_res.now_utc)
    fake_payload = RotationSchedulePayload(embed=discord.Embed(title="Sched"), file=None)
    get_sched_mock = AsyncMock(
        side_effect=[
            RotationV2ServiceError.team_not_found(team_id=t1, team_name="Alpha"),
            schedule_res,
        ]
    )
    sched_interaction = _make_interaction(user_id=55)
    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch("views.rotation_v2.schedule_view.get_rotation_schedule", new=get_sched_mock),
        patch(
            "views.rotation_v2.schedule_view.resolve_schedule_player_labels",
            new=AsyncMock(return_value={10: "Alice"}),
        ),
        patch(
            "views.rotation_v2.schedule_view.RotationScheduleView.build_current_payload",
            new=AsyncMock(return_value=fake_payload),
        ),
    ):
        await view.schedule_button.callback(sched_interaction)
    assert get_sched_mock.await_count == 2
    assert get_sched_mock.await_args_list[1].kwargs["team"] is None
    sched_interaction.edit_original_response.assert_awaited_once()

    # Non-not-found service error during schedule preview edits the deferred ephemeral response.
    err_interaction = _make_interaction(user_id=55)
    with (
        patch(
            "views.rotation_v2.info_view.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.info_view.load_user_settings",
            new=AsyncMock(return_value=SimpleNamespace(timezone_info=tz_info)),
        ),
        patch(
            "views.rotation_v2.schedule_view.get_rotation_schedule",
            new=AsyncMock(side_effect=RotationV2ServiceError.team_not_found(team_id=t2, team_name="Beta")),
        ),
        patch("views.rotation_v2.info_view.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_deferred_err,
    ):
        await view.schedule_button.callback(err_interaction)
    mock_deferred_err.assert_awaited_once()
    assert mock_deferred_err.await_args is not None
    assert mock_deferred_err.await_args.kwargs["interaction"] is err_interaction

    # Overview button returns from Team Inspector mode to Overview mode.
    with (
        patch("views.rotation_v2.info_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(return_value=large_summary)),
        patch("views.rotation_v2.info_view.resolve_display_names", new=AsyncMock(return_value={"1": "Lead"})),
        patch("views.rotation_v2.info_view.edit_view_from_interaction", new=AsyncMock()),
    ):
        await view.overview_button.callback(_make_interaction(user_id=1))
    assert view.mode == "info"
    assert view.inspected_team_id is None


async def test_info_view_reset_roster_selection_respects_lock_and_inactive_state():
    summary = make_summary()
    roster_page = RotationRosterPageResult(
        rotation=summary.rotation,
        entries=(),
        page=0,
        page_size=15,
        total_count=0,
        total_pages=1,
    )
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=1),
        summary=summary,
        roster_page=roster_page,
        mode="roster",
    )
    with patch("views.rotation_v2.info_view.safe_edit_layout_view", new=AsyncMock()) as mock_edit:
        await view.on_timeout()
        mock_edit.reset_mock()
        await view.reset_roster_selection()
    mock_edit.assert_not_awaited()


async def test_info_view_rapid_roster_pagination_advances_sequentially_under_lock():
    summary = make_summary()
    pages = {
        p: RotationRosterPageResult(
            rotation=summary.rotation,
            entries=(),
            page=p,
            page_size=15,
            total_count=45,
            total_pages=3,
        )
        for p in range(3)
    }
    view = RotationInfoView(
        view_ctx=ViewContext(author_id=1),
        summary=summary,
        roster_page=pages[0],
        mode="roster",
    )
    requested_pages: list[int] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def _mock_roster_page(*, page: int, **_kwargs):
        requested_pages.append(page)
        if page == 1:
            started.set()
            await release.wait()
        return pages[page]

    with (
        patch("views.rotation_v2.info_view.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.info_view.get_rotation_view", new=AsyncMock(return_value=summary)),
        patch("views.rotation_v2.info_view.list_rotation_roster_page", new=_mock_roster_page),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        click1 = asyncio.create_task(view.next_button.callback(_make_interaction()))
        await started.wait()
        click2 = asyncio.create_task(view.next_button.callback(_make_interaction()))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(click1, click2)
    assert requested_pages == [1, 2]
    assert view.page == 2
