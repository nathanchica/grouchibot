from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from data.metrics.constants import MetricOutcome
from data.party.constants import PartyKind
from data.rotation.constants import RotationCheckinStatus, RotationStatus
from data.rotation.types import CachedChannelBinding, VacatedRotationShift
from handlers.common import get_command_metric_outcome
from handlers.rotation.roster import (
    handle_slash_rotation_demote,
    handle_slash_rotation_join,
    handle_slash_rotation_leave,
    handle_slash_rotation_member_add,
    handle_slash_rotation_member_remove,
    handle_slash_rotation_promote,
)
from services.rotation.errors import RotationError
from services.rotation.types import (
    AddRotationMembersOutcome,
    DemoteRotationLeadersOutcome,
    IneligibleRotationMember,
    JoinRotationResult,
    LeaveRotationResult,
    PromoteRotationLeadersOutcome,
    RemoveRotationMemberOutcome,
    RotationPrerequisiteFailure,
    RotationRef,
)
from tests.handlers.rotation.helpers import (
    assert_allowed_mentions_none,
    make_interaction,
    make_member,
    make_test_rotation,
)
from views.rotation.modals import AddRotationMembersModal


async def test_handle_slash_rotation_join_leave_promote_demote():
    rotation = make_test_rotation()
    member = make_member(333, display_name="Bob")

    # /rotation join
    join_ix = make_interaction()
    join_res = JoinRotationResult(
        rotation=rotation,
        member=rotation.party.members[0],
        active_character_name="AliceHero",
    )
    with (
        patch("handlers.rotation.roster.join_server_rotation", new=AsyncMock(return_value=join_res)),
        patch("handlers.rotation.roster.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_join(interaction=join_ix)
    join_kwargs = assert_allowed_mentions_none(join_ix.edit_original_response)
    assert "AliceHero" in join_kwargs["embed"].description

    # /rotation leave
    leave_ix = make_interaction()
    leave_res = LeaveRotationResult(
        rotation=rotation,
        vacated_shifts=(
            VacatedRotationShift(
                shift_id=uuid4(),
                slot_id=uuid4(),
                user_id=222,
                original_start_utc=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
                original_end_utc=datetime(2026, 12, 14, 14, 0, tzinfo=UTC),
                vacated_start_utc=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
                vacated_end_utc=datetime(2026, 12, 14, 14, 0, tzinfo=UTC),
                was_active=True,
                checkin_status=RotationCheckinStatus.CONFIRMED,
            ),
        ),
    )
    with (
        patch("handlers.rotation.roster.leave_server_rotation", new=AsyncMock(return_value=leave_res)),
        patch("handlers.rotation.roster.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_leave(interaction=leave_ix)
    leave_kwargs = assert_allowed_mentions_none(leave_ix.edit_original_response)
    assert "Vacated 1 scheduled shift." in leave_kwargs["embed"].description

    # /rotation promote
    promote_ix = make_interaction()
    promote_res = PromoteRotationLeadersOutcome(rotation=rotation, promoted_user_ids=(333,))
    with (
        patch("handlers.rotation.roster.promote_rotation_leaders", new=AsyncMock(return_value=promote_res)),
        patch("handlers.rotation.roster.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_promote(interaction=promote_ix, user=member)
    promote_kwargs = assert_allowed_mentions_none(promote_ix.edit_original_response)
    assert "<@333>" in promote_kwargs["embed"].description

    # /rotation demote
    demote_ix = make_interaction()
    demote_res = DemoteRotationLeadersOutcome(
        rotation=rotation,
        demoted_user_ids=(222,),
        became_leaderless=True,
    )
    with (
        patch("handlers.rotation.roster.demote_rotation_leaders", new=AsyncMock(return_value=demote_res)),
        patch("handlers.rotation.roster.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_demote(interaction=demote_ix, user=demote_ix.user)
    demote_kwargs = assert_allowed_mentions_none(demote_ix.edit_original_response)
    assert "no leaders" in demote_kwargs["embed"].description

    # Domain error marks REJECTED.
    err_ix = make_interaction()
    with patch(
        "handlers.rotation.roster.join_server_rotation",
        new=AsyncMock(
            side_effect=RotationError.prerequisites_not_met(
                alias="hene", user_id=222, missing_prerequisites=(RotationPrerequisiteFailure.MISSING_TIMEZONE,)
            )
        ),
    ):
        await handle_slash_rotation_join(interaction=err_ix)
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.REJECTED
    assert "/settings timezone" in err_ix.edit_original_response.await_args.kwargs["content"]


async def test_handle_slash_rotation_member_add_and_remove():
    rotation = make_test_rotation()
    target_member = make_member(333, display_name="Bob")

    # user=None in unbound channel fails precheck ephemerally without opening modal.
    unbound_ix = make_interaction()
    with patch(
        "handlers.rotation.roster.validate_rotation_bound_channel_precheck",
        side_effect=RotationError.channel_not_bound(channel_id=555, action="member_add"),
    ):
        await handle_slash_rotation_member_add(interaction=unbound_ix, user=None)
    assert get_command_metric_outcome(target=unbound_ix) is MetricOutcome.REJECTED
    unbound_ix.response.send_modal.assert_not_awaited()
    assert "not bound to a rotation" in unbound_ix.response.send_message.await_args.args[0]

    # user=None with warm cached binding opens AddRotationMembersModal targeting party_id.
    warm_ix = make_interaction()
    binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=rotation.id,
        party_kind=PartyKind.ROTATION,
        alias="hene",
        rotation_status=RotationStatus.STOPPED,
    )
    with patch("handlers.rotation.roster.validate_rotation_bound_channel_precheck", return_value=binding):
        await handle_slash_rotation_member_add(interaction=warm_ix, user=None)
    warm_ix.response.send_modal.assert_awaited_once()
    modal = warm_ix.response.send_modal.await_args.args[0]
    assert isinstance(modal, AddRotationMembersModal)
    assert modal.rotation_ref == RotationRef.by_id(rotation.id)
    assert modal.rotation_alias == "hene"
    assert modal.response_mode == "ephemeral_notice"

    # Modal _on_added sends ephemeral embed via edit_original_response when deferred.
    submit_ix = make_interaction(response_done=True)
    batch_outcome = AddRotationMembersOutcome(
        rotation=rotation,
        added_user_ids=(333,),
        ineligible_members=(
            IneligibleRotationMember(
                user_id=444,
                missing_prerequisites=(RotationPrerequisiteFailure.MISSING_CHARACTER,),
            ),
        ),
        active_character_names={333: "BobMage"},
    )
    with patch("handlers.rotation.roster.get_embed_color", new=AsyncMock(return_value=0x112233)):
        await modal.on_success(submit_ix, batch_outcome)
    modal_kwargs = assert_allowed_mentions_none(submit_ix.edit_original_response)
    assert "BobMage" in modal_kwargs["embed"].description
    assert "<@444>" in modal_kwargs["embed"].description

    # user=None with cold cache (binding=None) opens modal targeting channel_id.
    cold_ix = make_interaction()
    with patch("handlers.rotation.roster.validate_rotation_bound_channel_precheck", return_value=None):
        await handle_slash_rotation_member_add(interaction=cold_ix, user=None)
    cold_modal = cold_ix.response.send_modal.await_args.args[0]
    assert cold_modal.rotation_ref == RotationRef.by_channel(555)

    # Inline user=<member> defers ephemerally and adds directly.
    inline_ix = make_interaction()
    inline_outcome = AddRotationMembersOutcome(
        rotation=rotation,
        added_user_ids=(333,),
        active_character_names={333: "BobMage"},
    )
    with (
        patch("handlers.rotation.roster.add_members_to_rotation", new=AsyncMock(return_value=inline_outcome)),
        patch("handlers.rotation.roster.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_member_add(interaction=inline_ix, user=target_member)
    inline_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    inline_kwargs = assert_allowed_mentions_none(inline_ix.edit_original_response)
    assert "<@333>" in inline_kwargs["embed"].description

    # /rotation member remove
    rem_ix = make_interaction()
    rem_outcome = RemoveRotationMemberOutcome(
        rotation=rotation,
        removed_user_id=333,
        self_removed=False,
    )
    with (
        patch("handlers.rotation.roster.remove_member_from_rotation", new=AsyncMock(return_value=rem_outcome)),
        patch("handlers.rotation.roster.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_member_remove(interaction=rem_ix, user=target_member)
    rem_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    rem_kwargs = assert_allowed_mentions_none(rem_ix.edit_original_response)
    assert "Removed <@333>" in rem_kwargs["embed"].description
