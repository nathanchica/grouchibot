"""Tests for `views/rotation_v2/claim_view.py` and `views/rotation_v2/shift_views.py`."""

import asyncio
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest

from data.rotation_v2.constants import RotationFillReason
from services.rotation_v2.checkins import ConfirmCheckinResult, DeclineCheckinResult, OpenedCheckin
from services.rotation_v2.claims import ClaimableGapOption, ClaimSlotResult
from services.rotation_v2.common import RotationActor
from services.rotation_v2.constants import MAX_SHIFT_BLOCKS
from services.rotation_v2.cover import DropCoverContext, DropCoverResult, KeepCoverResult
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.sticky import ClaimableGapDescriptor
from services.rotation_v2.vacate import VacateBlocksResult
from tests.views.rotation_v2.helpers import (
    BASE_WINDOW_START,
    make_checkin,
    make_fill,
    make_rotation,
    make_slot,
    make_team,
)
from views.context import ViewContext
from views.rotation_v2.claim_view import (
    ClaimCustomDurationModal,
    RotationClaimView,
    build_claim_duration_options,
)
from views.rotation_v2.common import RotationV2ViewRuntime, register_rotation_v2_view_runtime
from views.rotation_v2.shift_views import (
    ROTATION_V2_DYNAMIC_ITEMS,
    CheckinConfirmButton,
    CheckinDeclineButton,
    CheckinPromptView,
    CoverDropConfirmView,
    FillClaimButton,
    FillDropButton,
    FillKeepButton,
    FillRequestPromptView,
    StickyBoardView,
    StickyClaimButton,
)


def _make_interaction(*, user_id: int = 10, guild_id: int = 100) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=user_id)
    interaction.guild = SimpleNamespace(id=guild_id, chunked=False, members=[])
    interaction.client = MagicMock()
    interaction.message = MagicMock()
    interaction.message.edit = AsyncMock()
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.defer = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.edit_original_response = AsyncMock(return_value=MagicMock())
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _make_gap_option(
    *,
    slot_name: str = "Top",
    team_name: str = "Team 1",
    max_blocks: int = 4,
    is_needs_cover: bool = True,
    fill_request_id=None,
) -> ClaimableGapOption:
    return ClaimableGapOption(
        gap=ClaimableGapDescriptor(
            slot_id=uuid4(),
            team_name=team_name,
            slot_name=slot_name,
            gap_start_utc=BASE_WINDOW_START,
            gap_end_utc=BASE_WINDOW_START + timedelta(minutes=30 * max_blocks),
            is_needs_cover=is_needs_cover,
            fill_request_id=fill_request_id or uuid4(),
        ),
        max_claimable_blocks=max_blocks,
        starts_new_stint=True,
    )


def test_build_claim_duration_options_caps_at_25():
    small = build_claim_duration_options(max_blocks=6, selected_blocks=4)
    assert len(small) == 6
    assert any(opt.value == "4" and opt.default for opt in small)
    assert small[-1].label.endswith("(Full opening)")

    large = build_claim_duration_options(max_blocks=MAX_SHIFT_BLOCKS, selected_blocks=11)
    assert len(large) <= 25
    assert any(opt.value == "11" and opt.default for opt in large)
    assert any(opt.value == str(MAX_SHIFT_BLOCKS) and opt.label.endswith("(Full opening)") for opt in large)


async def test_claim_view_switching_gap_custom_modal_and_execution():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    opt1 = _make_gap_option(slot_name="Top", max_blocks=4)
    opt2 = _make_gap_option(slot_name="Bottom", max_blocks=2, is_needs_cover=False)
    claimed_cb = AsyncMock()
    view = RotationClaimView(
        view_ctx=ViewContext(author_id=10),
        rotation_id=rot.id,
        options=(opt1, opt2),
        on_claimed=claimed_cb,
    )
    assert view.gap_select is not None
    assert view.selected_blocks == 4

    view.select_gap(index=1)
    assert view.selected_blocks == 2
    assert len(view.duration_select.options) == 2

    # Custom duration button opens modal with zero DB calls.
    modal_interaction = _make_interaction()
    with patch("views.rotation_v2.claim_view.authorize_caller_interaction", new=AsyncMock(return_value=True)):
        await view.custom_duration_button.callback(modal_interaction)
    sent_modal = modal_interaction.response.send_modal.await_args.args[0]
    assert isinstance(sent_modal, ClaimCustomDurationModal)

    # Custom duration modal parses "1h 15m" -> drops overhang -> 2 blocks and executes claim.
    sent_modal.duration_input._value = "1h 15m"
    claim_res = ClaimSlotResult(
        rotation=rot,
        slot=slot,
        team_name=team.name,
        claimer_user_id=10,
        claim_start_utc=BASE_WINDOW_START,
        claim_end_utc=BASE_WINDOW_START + timedelta(hours=1),
        block_count=2,
        was_needs_cover=False,
        outgoing_holder_user_id=None,
        starts_new_stint=True,
        written_blocks=(),
        closed_outgoing_session=None,
        started_claimer_session=None,
        deferred_playtime_conflict=False,
        closed_fill_ids=(),
        closed_fill_message_ids=(),
        cancelled_checkin_ids=(),
        cancelled_checkin_message_ids=(),
        remainder_vacate_result=None,
        opened_remainder_fills=(),
    )
    with (
        patch("views.rotation_v2.claim_view.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.claim_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.claim_view.claim_slot_gap", new=AsyncMock(return_value=claim_res)) as mock_claim,
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await sent_modal.on_submit(_make_interaction())

    assert mock_claim.await_args is not None
    assert mock_claim.await_args.kwargs["block_count"] == 2
    claimed_cb.assert_awaited_once()
    assert view.is_finished() is True

    # Recoverable error keeps controls active; terminal error closes view.
    rec_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1,))
    with (
        patch(
            "views.rotation_v2.claim_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch(
            "views.rotation_v2.claim_view.claim_slot_gap",
            new=AsyncMock(side_effect=RotationV2ServiceError.claim_exceeds_gap(max_blocks=2)),
        ),
        patch("views.rotation_v2.claim_view.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await rec_view.execute_claim(interaction=_make_interaction(), block_count=4)
    mock_notice.assert_awaited_once()
    assert rec_view.is_finished() is False

    with (
        patch(
            "views.rotation_v2.claim_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch(
            "views.rotation_v2.claim_view.claim_slot_gap",
            new=AsyncMock(side_effect=RotationV2ServiceError.claim_gap_unavailable()),
        ),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await rec_view.execute_claim(interaction=_make_interaction(), block_count=2)
    assert rec_view.is_finished() is True


async def test_dynamic_items_custom_id_round_trips_and_length_bounds():
    rot_id = uuid4()
    fill_id = uuid4()
    checkin_id = uuid4()

    items = [
        CheckinConfirmButton(checkin_id=checkin_id, has_multiple_teams=True),
        CheckinDeclineButton(checkin_id=checkin_id, has_multiple_teams=False),
        FillKeepButton(fill_request_id=fill_id, has_multiple_teams=True),
        FillDropButton(fill_request_id=fill_id),
        FillClaimButton(rotation_id=rot_id, fill_request_id=fill_id, has_multiple_teams=True),
        StickyClaimButton(rotation_id=rot_id, has_multiple_teams=False),
    ]
    assert len(ROTATION_V2_DYNAMIC_ITEMS) == 6
    dummy_interaction = _make_interaction()
    for item in items:
        assert item.custom_id is not None
        assert len(item.custom_id) <= 100
        pattern = item.__class__.__discord_ui_compiled_template__
        match = re.fullmatch(pattern, item.custom_id)
        assert match is not None
        rebuilt = await item.__class__.from_custom_id(dummy_interaction, item.item, match)
        assert rebuilt.custom_id == item.custom_id
        if hasattr(item, "has_multiple_teams"):
            assert rebuilt.has_multiple_teams == item.has_multiple_teams


async def test_prompt_views_allowed_mentions_and_holder_controls():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    ci = make_checkin(rotation_id=rot.id, slot_id=slot.id, user_id=10)
    ci_view = CheckinPromptView(rotation=rot, opened=OpenedCheckin(checkin=ci, slot=slot, team_name=team.name))
    assert not isinstance(ci_view.allowed_mentions.users, bool)
    assert [u.id for u in ci_view.allowed_mentions.users] == [10]

    # Holder-backed cover card mounts Claim + Keep + Drop.
    holder_fill = make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=10)
    holder_view = FillRequestPromptView(
        rotation=rot,
        fill_request=holder_fill,
        slot_name=slot.name,
        team_name=team.name,
        ping_user_ids=(11, 12),
    )
    assert holder_view.keep_button is not None
    assert holder_view.drop_button is not None
    assert {u.id for u in holder_view.allowed_mentions.users} == {11, 12}  # type: ignore[union-attr]

    # OPEN gap card mounts Claim only (no Keep or Drop).
    open_fill = make_fill(
        rotation_id=rot.id,
        slot_id=slot.id,
        holder_user_id=None,
        reason=RotationFillReason.ROTATION_STARTED,
    )
    open_view = FillRequestPromptView(
        rotation=rot,
        fill_request=open_fill,
        slot_name=slot.name,
        team_name=team.name,
        ping_user_ids=(),
    )
    assert open_view.keep_button is None
    assert open_view.drop_button is None
    assert open_view.allowed_mentions.users is False

    # Sticky board mounts Claim only when gaps exist.
    gap = _make_gap_option().gap
    sticky_with_gaps = StickyBoardView(rotation=rot, claimable_gaps=(gap,))
    assert sticky_with_gaps.claim_button is not None
    sticky_empty = StickyBoardView(rotation=rot, claimable_gaps=())
    assert sticky_empty.claim_button is None


async def test_dynamic_button_callbacks_and_drop_confirm_flow():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    ci = make_checkin(rotation_id=rot.id, slot_id=slot.id, user_id=10)
    fill = make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=10)

    on_ci_confirmed = AsyncMock()
    on_ci_declined = AsyncMock()
    on_kept = AsyncMock()
    on_dropped = AsyncMock()
    register_rotation_v2_view_runtime(
        RotationV2ViewRuntime(
            on_checkin_confirmed=on_ci_confirmed,
            on_checkin_declined=on_ci_declined,
            on_cover_kept=on_kept,
            on_cover_dropped=on_dropped,
        )
    )

    ci_confirm_res = ConfirmCheckinResult(
        rotation=rot,
        checkin=ci,
        slot=slot,
        team_name=team.name,
        confirmed_blocks=(),
    )
    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.shift_views.confirm_checkin", new=AsyncMock(return_value=ci_confirm_res)),
    ):
        await CheckinConfirmButton(checkin_id=ci.id).callback(_make_interaction())
    on_ci_confirmed.assert_awaited_once()

    ci_decline_res = DeclineCheckinResult(
        rotation=rot,
        checkin=ci,
        slot=slot,
        team_name=team.name,
        vacate_result=VacateBlocksResult(rotation=rot),
    )
    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.shift_views.decline_checkin", new=AsyncMock(return_value=ci_decline_res)),
    ):
        await CheckinDeclineButton(checkin_id=ci.id).callback(_make_interaction())
    on_ci_declined.assert_awaited_once()

    keep_res = KeepCoverResult(
        rotation=rot,
        fill_request=fill,
        slot=slot,
        team_name=team.name,
        restored_blocks=(),
    )
    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.shift_views.keep_cover", new=AsyncMock(return_value=keep_res)),
    ):
        await FillKeepButton(fill_request_id=fill.id).callback(_make_interaction())
    on_kept.assert_awaited_once()

    # FillDropButton opens CoverDropConfirmView; confirming calls drop_cover and edits source card.
    drop_ctx = DropCoverContext(
        rotation=rot,
        fill_request=fill,
        slot=slot,
        team_name=team.name,
        has_multiple_teams=False,
    )
    drop_interaction = _make_interaction()
    source_msg = drop_interaction.message
    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.shift_views.prepare_drop_cover", new=AsyncMock(return_value=drop_ctx)),
    ):
        await FillDropButton(fill_request_id=fill.id).callback(drop_interaction)
    confirm_view = drop_interaction.edit_original_response.await_args.kwargs["view"]
    assert drop_interaction.edit_original_response.await_args.kwargs["allowed_mentions"].users is False
    assert isinstance(confirm_view, CoverDropConfirmView)

    drop_res = DropCoverResult(
        rotation=rot,
        fill_request=fill,
        slot=slot,
        team_name=team.name,
        vacate_result=VacateBlocksResult(rotation=rot),
    )
    with (
        patch("views.rotation_v2.shift_views.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.shift_views.drop_cover", new=AsyncMock(return_value=drop_res)),
        patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
    ):
        await confirm_view.confirm_button.callback(_make_interaction())
    source_msg.edit.assert_awaited_once()
    on_dropped.assert_awaited_once()
    assert confirm_view.is_finished() is True

    # FillClaimButton filters to its fill_request_id; StickyClaimButton shows all options.
    opt_match = _make_gap_option(fill_request_id=fill.id)
    opt_other = _make_gap_option(slot_name="Bottom")
    fill_claim_interaction = _make_interaction()
    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.get_claimable_gap_options_for_user",
            new=AsyncMock(return_value=(opt_other, opt_match)),
        ),
    ):
        await FillClaimButton(rotation_id=rot.id, fill_request_id=fill.id).callback(fill_claim_interaction)
    fill_claim_view = fill_claim_interaction.edit_original_response.await_args.kwargs["view"]
    assert fill_claim_interaction.edit_original_response.await_args.kwargs["allowed_mentions"].users is False
    assert isinstance(fill_claim_view, RotationClaimView)
    assert len(fill_claim_view.options) == 1
    assert fill_claim_view.options[0].gap.fill_request_id == fill.id

    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.get_claimable_gap_options_for_user",
            new=AsyncMock(return_value=()),
        ),
        patch("views.rotation_v2.shift_views.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_fill_empty_err,
    ):
        await FillClaimButton(rotation_id=rot.id, fill_request_id=fill.id).callback(_make_interaction())
    mock_fill_empty_err.assert_awaited_once()
    assert mock_fill_empty_err.await_args is not None
    assert "can't claim that opening right now" in mock_fill_empty_err.await_args.kwargs["message"]

    sticky_claim_interaction = _make_interaction()
    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.get_claimable_gap_options_for_user",
            new=AsyncMock(return_value=(opt_other, opt_match)),
        ),
        patch("views.rotation_v2.shift_views.resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
    ):
        await StickyClaimButton(rotation_id=rot.id).callback(sticky_claim_interaction)
    sticky_claim_view = sticky_claim_interaction.edit_original_response.await_args.kwargs["view"]
    assert sticky_claim_interaction.edit_original_response.await_args.kwargs["allowed_mentions"].users is False
    assert isinstance(sticky_claim_view, RotationClaimView)
    assert sticky_claim_view.embed_color == 0x123456
    assert len(sticky_claim_view.options) == 2

    # StickyClaimButton with no options shows deferred ephemeral error.
    empty_sticky_interaction = _make_interaction()
    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch("views.rotation_v2.shift_views.get_claimable_gap_options_for_user", new=AsyncMock(return_value=())),
        patch("views.rotation_v2.shift_views.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_empty_err,
    ):
        await StickyClaimButton(rotation_id=rot.id).callback(empty_sticky_interaction)
    mock_empty_err.assert_awaited_once()


async def test_post_commit_http_errors_still_run_callbacks_and_terminal_claim_codes():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    ci = make_checkin(rotation_id=rot.id, slot_id=slot.id, user_id=10)
    fill = make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=10)
    http_response = MagicMock()
    http_response.status = 404
    http_response.reason = "Not Found"
    not_found = discord.NotFound(http_response, "Unknown Message")

    # Claim terminal error codes: FILL_REQUEST_NOT_FOUND, CLAIM_WINDOW_NOT_IMMINENT, single-option CLAIM_ALREADY_HOLDER.
    opt1 = _make_gap_option(slot_name="Top", max_blocks=4)
    opt2 = _make_gap_option(slot_name="Bottom", max_blocks=2, is_needs_cover=False)
    for err in (
        RotationV2ServiceError.fill_request_not_found(fill_request_id=fill.id),
        RotationV2ServiceError.claim_window_not_imminent(alias=rot.alias),
        RotationV2ServiceError.claim_already_holder(alias=rot.alias, user_id=10),
    ):
        single_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1,))
        with (
            patch(
                "views.rotation_v2.claim_view.resolve_rotation_actor",
                new=AsyncMock(return_value=RotationActor(user_id=10)),
            ),
            patch("views.rotation_v2.claim_view.claim_slot_gap", new=AsyncMock(side_effect=err)),
            patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
        ):
            await single_view.execute_claim(interaction=_make_interaction(), block_count=2)
        assert single_view.is_finished() is True

    # Multi-option per-gap errors keep the prompt open so the player can pick another gap.
    for err in (
        RotationV2ServiceError.claim_already_holder(alias=rot.alias, user_id=10),
        RotationV2ServiceError.claim_gap_unavailable(alias=rot.alias),
        RotationV2ServiceError.claim_window_not_imminent(alias=rot.alias),
        RotationV2ServiceError.fill_request_not_found(fill_request_id=fill.id),
        RotationV2ServiceError.slot_not_found(slot_name=slot.name),
    ):
        multi_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1, opt2))
        with (
            patch(
                "views.rotation_v2.claim_view.resolve_rotation_actor",
                new=AsyncMock(return_value=RotationActor(user_id=10)),
            ),
            patch("views.rotation_v2.claim_view.claim_slot_gap", new=AsyncMock(side_effect=err)),
            patch("views.rotation_v2.claim_view.send_ephemeral_notice", new=AsyncMock()) as mock_multi_notice,
        ):
            await multi_view.execute_claim(interaction=_make_interaction(), block_count=2)
        mock_multi_notice.assert_awaited_once()
        assert multi_view.is_finished() is False

    # Rotation-wide errors close even multi-option claim prompts.
    for err in (
        RotationV2ServiceError.rotation_not_found(),
        RotationV2ServiceError.rotation_not_running(alias=rot.alias),
    ):
        multi_rot_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1, opt2))
        with (
            patch(
                "views.rotation_v2.claim_view.resolve_rotation_actor",
                new=AsyncMock(return_value=RotationActor(user_id=10)),
            ),
            patch("views.rotation_v2.claim_view.claim_slot_gap", new=AsyncMock(side_effect=err)),
            patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()),
        ):
            await multi_rot_view.execute_claim(interaction=_make_interaction(), block_count=2)
        assert multi_rot_view.is_finished() is True

    # Custom duration modal gives feedback if parent claim view already timed out or is busy.
    expired_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1,))
    with patch("views.rotation_v2.claim_view.safe_edit_layout_view", new=AsyncMock()):
        await expired_view.on_timeout()
    expired_modal = ClaimCustomDurationModal(claim_view=expired_view, author_id=10)
    expired_modal.duration_input._value = "1h"
    with (
        patch("views.rotation_v2.claim_view.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_expired_notice,
    ):
        await expired_modal.on_submit(_make_interaction())
    mock_expired_notice.assert_awaited_once()
    assert mock_expired_notice.await_args is not None
    assert "expired" in mock_expired_notice.await_args.kwargs["message"]

    busy_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1,))
    busy_view._is_busy = True
    busy_modal = ClaimCustomDurationModal(claim_view=busy_view, author_id=10)
    busy_modal.duration_input._value = "1h"
    with (
        patch("views.rotation_v2.claim_view.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_busy_notice,
    ):
        await busy_modal.on_submit(_make_interaction())
    mock_busy_notice.assert_awaited_once()
    assert mock_busy_notice.await_args is not None
    assert "in progress" in mock_busy_notice.await_args.kwargs["message"]

    # Post-commit HTTP failure on claim card edit still runs on_claimed.
    on_claimed = AsyncMock()
    claim_view = RotationClaimView(
        view_ctx=ViewContext(author_id=10),
        rotation_id=rot.id,
        options=(opt1,),
        on_claimed=on_claimed,
    )
    claim_res = ClaimSlotResult(
        rotation=rot,
        slot=slot,
        team_name=team.name,
        claimer_user_id=10,
        claim_start_utc=BASE_WINDOW_START,
        claim_end_utc=BASE_WINDOW_START + timedelta(hours=1),
        block_count=2,
        was_needs_cover=False,
        outgoing_holder_user_id=None,
        starts_new_stint=True,
        written_blocks=(),
    )
    with (
        patch(
            "views.rotation_v2.claim_view.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.claim_view.claim_slot_gap", new=AsyncMock(return_value=claim_res)),
        patch(
            "views.rotation_v2.common.edit_view_from_interaction",
            new=AsyncMock(side_effect=not_found),
        ),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_claim_fallback,
    ):
        await claim_view.execute_claim(interaction=_make_interaction(), block_count=2)
    on_claimed.assert_awaited_once()
    mock_claim_fallback.assert_awaited_once()

    # Post-commit HTTP failure editing check-in confirm message still invokes runtime hook.
    on_ci_confirmed = AsyncMock()
    on_dropped = AsyncMock()
    register_rotation_v2_view_runtime(
        RotationV2ViewRuntime(
            on_checkin_confirmed=on_ci_confirmed,
            on_cover_dropped=on_dropped,
        )
    )
    ci_interaction = _make_interaction()
    ci_interaction.response.is_done = MagicMock(return_value=True)
    ci_interaction.edit_original_response = AsyncMock(side_effect=not_found)
    ci_confirm_res = ConfirmCheckinResult(
        rotation=rot,
        checkin=ci,
        slot=slot,
        team_name=team.name,
        confirmed_blocks=(),
    )
    with (
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.shift_views.confirm_checkin", new=AsyncMock(return_value=ci_confirm_res)),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_ci_fallback,
    ):
        await CheckinConfirmButton(checkin_id=ci.id).callback(ci_interaction)
    on_ci_confirmed.assert_awaited_once()
    mock_ci_fallback.assert_awaited_once()

    # CoverDropConfirmView updates source card and invokes on_dropped even when editing confirmation fails.
    drop_ctx = DropCoverContext(
        rotation=rot,
        fill_request=fill,
        slot=slot,
        team_name=team.name,
        has_multiple_teams=False,
    )
    source_msg = MagicMock()
    source_msg.edit = AsyncMock()
    leader_drop_view = CoverDropConfirmView(
        view_ctx=ViewContext(author_id=99),
        context=drop_ctx,
        source_message=source_msg,
    )
    drop_res = DropCoverResult(
        rotation=rot,
        fill_request=fill,
        slot=slot,
        team_name=team.name,
        vacate_result=VacateBlocksResult(rotation=rot),
    )
    with (
        patch("views.rotation_v2.shift_views.defer_and_authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=99, is_server_admin=True)),
        ),
        patch("views.rotation_v2.shift_views.drop_cover", new=AsyncMock(return_value=drop_res)),
        patch(
            "views.rotation_v2.common.safe_edit_view_from_interaction",
            new=AsyncMock(return_value=False),
        ),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_drop_fallback,
    ):
        await leader_drop_view.confirm_button.callback(_make_interaction(user_id=99))
    source_msg.edit.assert_awaited_once()
    on_dropped.assert_awaited_once()
    mock_drop_fallback.assert_awaited_once()

    # Leader cancel/timeout copy says "The shift is still active." instead of "Your shift is still active."
    leader_cancel_view = CoverDropConfirmView(view_ctx=ViewContext(author_id=99), context=drop_ctx)
    with (
        patch("views.rotation_v2.shift_views.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.shift_views.edit_view_from_interaction", new=AsyncMock()),
    ):
        await leader_cancel_view.cancel_button.callback(_make_interaction(user_id=99))
    cancel_rendered = str(leader_cancel_view.to_components())
    assert "The shift is still active." in cancel_rendered
    assert "Your shift is still active." not in cancel_rendered

    leader_timeout_view = CoverDropConfirmView(view_ctx=ViewContext(author_id=99), context=drop_ctx)
    with patch("views.rotation_v2.shift_views.safe_edit_layout_view", new=AsyncMock()):
        await leader_timeout_view.on_timeout()
    timeout_rendered = str(leader_timeout_view.to_components())
    assert "The shift is still active." in timeout_rendered
    assert "Your shift is still active." not in timeout_rendered

    holder_cancel_view = CoverDropConfirmView(view_ctx=ViewContext(author_id=10), context=drop_ctx)
    with (
        patch("views.rotation_v2.shift_views.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.shift_views.edit_view_from_interaction", new=AsyncMock()),
    ):
        await holder_cancel_view.cancel_button.callback(_make_interaction(user_id=10))
    assert "Your shift is still active." in str(holder_cancel_view.to_components())


async def test_claim_view_guards_custom_duration_and_select_errors():
    rot = make_rotation()
    opt1 = _make_gap_option(slot_name="Top", max_blocks=4)
    opt2 = _make_gap_option(slot_name="Bottom", max_blocks=2, is_needs_cover=False)

    # Custom Duration button rejects when busy or resolved instead of opening a modal.
    busy_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1, opt2))
    busy_view._is_busy = True
    busy_inter = _make_interaction(user_id=10)
    with (
        patch("views.rotation_v2.claim_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.send_ephemeral_notice", new=AsyncMock()) as mock_busy_notice,
    ):
        await busy_view.custom_duration_button.callback(busy_inter)
    busy_inter.response.send_modal.assert_not_awaited()
    mock_busy_notice.assert_awaited_once()

    # Selects defer without editing when busy/resolved, and send GENERIC_ERROR on invalid values.
    assert busy_view.gap_select is not None
    busy_sel_inter = _make_interaction(user_id=10)
    busy_view.gap_select._values = ["1"]
    with (
        patch("views.rotation_v2.claim_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.edit_view_from_interaction", new=AsyncMock()) as mock_sel_edit,
    ):
        await busy_view.gap_select.callback(busy_sel_inter)
    busy_sel_inter.response.defer.assert_awaited_once()
    mock_sel_edit.assert_not_awaited()

    active_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1, opt2))
    assert active_view.gap_select is not None
    active_view.gap_select._values = ["not-an-int"]
    active_view.duration_select._values = ["bad"]
    with (
        patch("views.rotation_v2.claim_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.send_ephemeral_notice", new=AsyncMock()) as mock_val_err,
    ):
        await active_view.gap_select.callback(_make_interaction(user_id=10))
        await active_view.duration_select.callback(_make_interaction(user_id=10))
    assert mock_val_err.await_count == 2

    resolved_view = RotationClaimView(view_ctx=ViewContext(author_id=10), rotation_id=rot.id, options=(opt1,))
    resolved_view._mark_resolved()
    res_inter = _make_interaction(user_id=10)
    with (
        patch("views.rotation_v2.claim_view.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.claim_view.send_ephemeral_notice", new=AsyncMock()) as mock_res_notice,
    ):
        await resolved_view.custom_duration_button.callback(res_inter)
    res_inter.response.send_modal.assert_not_awaited()
    mock_res_notice.assert_awaited_once()


async def test_deferred_shift_views_handle_edit_http_error_and_propagate_cancel():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    slot = make_slot(rotation_id=rot.id, team_id=team.id)
    fill = make_fill(rotation_id=rot.id, slot_id=slot.id, holder_user_id=10)
    opt = _make_gap_option(fill_request_id=fill.id)
    drop_ctx = DropCoverContext(
        rotation=rot,
        fill_request=fill,
        slot=slot,
        team_name=team.name,
        has_multiple_teams=False,
    )
    http_response = MagicMock()
    http_response.status = 500
    http_response.reason = "Internal Server Error"
    http_err = discord.HTTPException(http_response, "edit failed")

    # Capture constructed RotationClaimView instances so we can assert stop() was called.
    claim_views: list[RotationClaimView] = []
    orig_claim_init = RotationClaimView.__init__

    def _capture_claim_init(self: RotationClaimView, *args: object, **kwargs: object) -> None:
        orig_claim_init(self, *args, **kwargs)
        claim_views.append(self)

    # 1. StickyClaimButton handles HTTPException by stopping the view and editing the deferred error.
    claim_http_inter = _make_interaction()
    claim_http_inter.edit_original_response = AsyncMock(side_effect=http_err)
    with (
        patch.object(RotationClaimView, "__init__", _capture_claim_init),
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.get_claimable_gap_options_for_user",
            new=AsyncMock(return_value=(opt,)),
        ),
        patch("views.rotation_v2.shift_views.resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch("views.rotation_v2.shift_views.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_claim_err,
    ):
        await StickyClaimButton(rotation_id=rot.id).callback(claim_http_inter)
    assert len(claim_views) == 1
    assert claim_views[0].is_finished() is True
    mock_claim_err.assert_awaited_once()
    assert mock_claim_err.await_args is not None
    assert mock_claim_err.await_args.kwargs["interaction"] is claim_http_inter

    # 2. StickyClaimButton stops the view and propagates CancelledError without editing the error notice.
    claim_views.clear()
    claim_cancel_inter = _make_interaction()
    claim_cancel_inter.edit_original_response = AsyncMock(side_effect=asyncio.CancelledError())
    with (
        patch.object(RotationClaimView, "__init__", _capture_claim_init),
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.get_claimable_gap_options_for_user",
            new=AsyncMock(return_value=(opt,)),
        ),
        patch("views.rotation_v2.shift_views.resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch("views.rotation_v2.shift_views.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_claim_cancel,
        pytest.raises(asyncio.CancelledError),
    ):
        await StickyClaimButton(rotation_id=rot.id).callback(claim_cancel_inter)
    assert len(claim_views) == 1
    assert claim_views[0].is_finished() is True
    mock_claim_cancel.assert_not_awaited()

    # Capture constructed CoverDropConfirmView instances so we can assert stop() was called.
    drop_views: list[CoverDropConfirmView] = []
    orig_drop_init = CoverDropConfirmView.__init__

    def _capture_drop_init(self: CoverDropConfirmView, *args: object, **kwargs: object) -> None:
        orig_drop_init(self, *args, **kwargs)
        drop_views.append(self)

    # 3. FillDropButton handles HTTPException by stopping the view and editing the deferred error.
    drop_http_inter = _make_interaction()
    drop_http_inter.edit_original_response = AsyncMock(side_effect=http_err)
    with (
        patch.object(CoverDropConfirmView, "__init__", _capture_drop_init),
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.shift_views.prepare_drop_cover", new=AsyncMock(return_value=drop_ctx)),
        patch("views.rotation_v2.shift_views.resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch("views.rotation_v2.shift_views.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_drop_err,
    ):
        await FillDropButton(fill_request_id=fill.id).callback(drop_http_inter)
    assert len(drop_views) == 1
    assert drop_views[0].is_finished() is True
    mock_drop_err.assert_awaited_once()
    assert mock_drop_err.await_args is not None
    assert mock_drop_err.await_args.kwargs["interaction"] is drop_http_inter

    # 4. FillDropButton stops the view and propagates CancelledError without editing the error notice.
    drop_views.clear()
    drop_cancel_inter = _make_interaction()
    drop_cancel_inter.edit_original_response = AsyncMock(side_effect=asyncio.CancelledError())
    with (
        patch.object(CoverDropConfirmView, "__init__", _capture_drop_init),
        patch(
            "views.rotation_v2.shift_views.defer_and_authorize_guild_user_interaction",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "views.rotation_v2.shift_views.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=10)),
        ),
        patch("views.rotation_v2.shift_views.prepare_drop_cover", new=AsyncMock(return_value=drop_ctx)),
        patch("views.rotation_v2.shift_views.resolve_rotation_embed_color", new=AsyncMock(return_value=0x123456)),
        patch("views.rotation_v2.shift_views.edit_ephemeral_deferred_error", new=AsyncMock()) as mock_drop_cancel,
        pytest.raises(asyncio.CancelledError),
    ):
        await FillDropButton(fill_request_id=fill.id).callback(drop_cancel_inter)
    assert len(drop_views) == 1
    assert drop_views[0].is_finished() is True
    mock_drop_cancel.assert_not_awaited()
