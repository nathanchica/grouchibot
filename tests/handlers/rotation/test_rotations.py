from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord

from data.metrics.constants import MetricOutcome
from data.party.constants import PartyAccess, PartyCategory, PartyKind
from data.party.types import PartySummary
from data.rotation.types import RotationListPage
from handlers.common import get_command_metric_outcome
from handlers.rotation.rotations import (
    handle_slash_rotation_availability,
    handle_slash_rotation_channel,
    handle_slash_rotation_create,
    handle_slash_rotation_delete,
    handle_slash_rotation_edit,
    handle_slash_rotation_list,
    handle_slash_rotation_view,
)
from services.availability.errors import AvailabilityError, AvailabilityFindTimeReason
from services.errors import AdminPermissionError, DatabaseUnavailableError
from services.party.errors import PartyError
from services.party.types import AvailablePartyMemberEntry, PartyAvailabilityResult
from services.rotation.errors import RotationError
from services.rotation.types import (
    CreateRotationResult,
    RotationDeleteContext,
    RotationEditContext,
    RotationInfoCardData,
    RotationListViewData,
    RotationRef,
    UpdateRotationChannelResult,
)
from tests.handlers.rotation.helpers import (
    assert_allowed_mentions_none,
    make_bot,
    make_interaction,
    make_summary,
    make_test_rotation,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from views.party.availability_view import PartyAvailabilityView
from views.rotation.delete_view import RotationDeleteConfirmView
from views.rotation.info_view import RotationInfoView
from views.rotation.launcher_view import RotationEditLauncherView
from views.rotation.list_view import RotationListView
from views.rotation.modals import CreateRotationModal


async def test_handle_slash_rotation_create_prechecks_and_modal_callbacks():
    bot = make_bot()

    # DM rejected.
    dm_ix = make_interaction(guild_id=None)
    await handle_slash_rotation_create(bot=bot, interaction=dm_ix)
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    dm_ix.response.send_modal.assert_not_awaited()

    # Zero-DB precheck rejects non-admin without opening modal.
    non_admin_ix = make_interaction()
    with patch(
        "handlers.rotation.rotations.validate_rotation_create_precheck",
        side_effect=AdminPermissionError(),
    ):
        await handle_slash_rotation_create(bot=bot, interaction=non_admin_ix)
    assert get_command_metric_outcome(target=non_admin_ix) is MetricOutcome.REJECTED
    non_admin_ix.response.send_message.assert_awaited_once_with(ADMIN_PERMISSION_ERROR, ephemeral=True)
    non_admin_ix.response.send_modal.assert_not_awaited()

    # Zero-DB precheck rejects already-bound channel without opening modal.
    bound_ix = make_interaction()
    with patch(
        "handlers.rotation.rotations.validate_rotation_create_precheck",
        side_effect=RotationError.channel_already_bound(
            channel_id=555,
            conflict_alias="hene",
            conflict_party_kind=PartyKind.ROTATION,
        ),
    ):
        await handle_slash_rotation_create(bot=bot, interaction=bound_ix)
    assert get_command_metric_outcome(target=bound_ix) is MetricOutcome.REJECTED
    assert "already bound" in bound_ix.response.send_message.await_args.args[0]
    bound_ix.response.send_modal.assert_not_awaited()

    # Valid precheck opens CreateRotationModal and posts RotationInfoView + role warnings on submit.
    ix = make_interaction()
    with patch("handlers.rotation.rotations.validate_rotation_create_precheck", return_value=555):
        await handle_slash_rotation_create(bot=bot, interaction=ix)

    ix.response.send_modal.assert_awaited_once()
    modal = ix.response.send_modal.await_args.args[0]
    assert isinstance(modal, CreateRotationModal)
    assert modal.response_mode == "public_message"
    assert modal.channel is ix.channel

    rotation = make_test_rotation()
    submit_ix = make_interaction(response_done=True)
    result = CreateRotationResult(rotation=rotation, role_warnings=("role_create_failed",))
    with patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x123456)):
        await modal.on_success(submit_ix, result)

    first_call = submit_ix.followup.send.await_args_list[0]
    allowed = first_call.kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    assert isinstance(first_call.kwargs["view"], RotationInfoView)
    assert first_call.kwargs["wait"] is True
    assert "Could not create a Discord role" in submit_ix.followup.send.await_args_list[1].args[0]
    assert submit_ix.followup.send.await_args_list[1].kwargs["ephemeral"] is True

    # Non-deferred submit response branch uses send_message and captures original_response.
    direct_submit_ix = make_interaction(response_done=False)
    with patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x123456)):
        await modal.on_success(
            direct_submit_ix,
            CreateRotationResult(rotation=rotation, role_warnings=()),
        )
    direct_kwargs = assert_allowed_mentions_none(direct_submit_ix.response.send_message)
    assert isinstance(direct_kwargs["view"], RotationInfoView)
    direct_submit_ix.original_response.assert_awaited_once()


async def test_handle_slash_rotation_list():
    dm_ix = make_interaction(guild_id=None)
    await handle_slash_rotation_list(interaction=dm_ix)
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    # Success sends ephemeral RotationListView.
    ix = make_interaction()
    page = RotationListPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1)
    with (
        patch(
            "handlers.rotation.rotations.load_server_rotations_page",
            new=AsyncMock(return_value=RotationListViewData(page=page)),
        ),
        patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x654321)),
    ):
        await handle_slash_rotation_list(interaction=ix)
    ix.response.defer.assert_awaited_once_with(ephemeral=True)
    kwargs = assert_allowed_mentions_none(ix.edit_original_response)
    assert isinstance(kwargs["view"], RotationListView)

    # Unexpected DB error marks DB_ERROR.
    err_ix = make_interaction()
    with patch(
        "handlers.rotation.rotations.load_server_rotations_page",
        new=AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    ):
        await handle_slash_rotation_list(interaction=err_ix)
    assert get_command_metric_outcome(target=err_ix) is MetricOutcome.DB_ERROR
    assert err_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR


async def test_handle_slash_rotation_view_ephemeral_public_and_errors():
    bot = make_bot()
    rotation = make_test_rotation()
    card_data = RotationInfoCardData(
        summary=make_summary(rotation=rotation),
        display_names={"222": "Alice"},
    )

    # Default (bound channel, ephemeral).
    ix = make_interaction()
    with (
        patch(
            "handlers.rotation.rotations.load_rotation_info_card", new=AsyncMock(return_value=card_data)
        ) as mock_load,
        patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_view(bot=bot, interaction=ix)
    assert mock_load.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    assert mock_load.await_args.kwargs["viewer_id"] == 222
    ix.response.defer.assert_awaited_once_with(ephemeral=True)
    kwargs = assert_allowed_mentions_none(ix.edit_original_response)
    assert isinstance(kwargs["view"], RotationInfoView)
    assert kwargs["view"].is_ephemeral is True

    # Explicit alias + public=True.
    pub_ix = make_interaction(channel_id=None)
    with (
        patch(
            "handlers.rotation.rotations.load_rotation_info_card", new=AsyncMock(return_value=card_data)
        ) as mock_load,
        patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_view(bot=bot, interaction=pub_ix, alias="hene", public=True)
    assert mock_load.await_args.kwargs["rotation"] == RotationRef.by_alias("hene")
    pub_ix.response.defer.assert_awaited_once_with(ephemeral=False)
    pub_kwargs = assert_allowed_mentions_none(pub_ix.followup.send)
    assert isinstance(pub_kwargs["view"], RotationInfoView)
    assert pub_kwargs["view"].is_ephemeral is False
    assert pub_kwargs["wait"] is True

    # Missing channel when alias omitted -> REJECTED + ephemeral error.
    unbound_ix = make_interaction(channel_id=None)
    await handle_slash_rotation_view(bot=bot, interaction=unbound_ix, alias=None, public=False)
    assert get_command_metric_outcome(target=unbound_ix) is MetricOutcome.REJECTED
    assert "not bound to a rotation" in unbound_ix.edit_original_response.await_args.kwargs["content"]

    # Public RotationError deletes public placeholder and sends ephemeral followup.
    pub_err_ix = make_interaction()
    with patch(
        "handlers.rotation.rotations.load_rotation_info_card",
        new=AsyncMock(side_effect=RotationError.not_found(alias="missing")),
    ):
        await handle_slash_rotation_view(bot=bot, interaction=pub_err_ix, alias="missing", public=True)
    assert get_command_metric_outcome(target=pub_err_ix) is MetricOutcome.REJECTED
    pub_err_ix.delete_original_response.assert_awaited_once()
    assert pub_err_ix.followup.send.await_args.kwargs["ephemeral"] is True


async def test_handle_slash_rotation_availability():
    bot = make_bot()
    curr_time = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    party_summary = PartySummary(
        party_id=uuid4(),
        server_id=111,
        name="Henesys Map Hold",
        alias="hene",
        category=PartyCategory.TRAINING,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(222,),
        member_count=1,
        role_id=999,
        channel_id=555,
        party_kind=PartyKind.ROTATION,
    )
    avail_result = PartyAvailabilityResult(
        summary=party_summary,
        target_utc=curr_time,
        is_now=True,
        entries=(
            AvailablePartyMemberEntry(
                user_id=222,
                display_name="Alice",
                available_until_utc=curr_time + timedelta(hours=3),
                remaining=timedelta(hours=3),
                character_name="AliceHero",
            ),
        ),
        role_warnings=("role_missing",),
    )

    # Ephemeral default + role warning followup.
    ix = make_interaction()
    with (
        patch("handlers.rotation.rotations.load_rotation_availability", new=AsyncMock(return_value=avail_result)),
        patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_availability(bot=bot, interaction=ix, when="now", public=False)
    ix.response.defer.assert_awaited_once_with(ephemeral=True)
    kwargs = assert_allowed_mentions_none(ix.edit_original_response)
    assert isinstance(kwargs["view"], PartyAvailabilityView)
    assert kwargs["view"].entity_label == "rotation"
    assert ix.followup.send.await_args.kwargs["ephemeral"] is True

    # Public=True posts via send_followup_view.
    pub_ix = make_interaction()
    with (
        patch(
            "handlers.rotation.rotations.load_rotation_availability",
            new=AsyncMock(return_value=replace(avail_result, role_warnings=())),
        ),
        patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_availability(bot=bot, interaction=pub_ix, when=None, public=True)
    pub_ix.response.defer.assert_awaited_once_with(ephemeral=False)
    pub_kwargs = assert_allowed_mentions_none(pub_ix.followup.send)
    assert isinstance(pub_kwargs["view"], PartyAvailabilityView)

    # AvailabilityError & PartyError handled as REJECTED.
    avail_err_ix = make_interaction()
    with patch(
        "handlers.rotation.rotations.load_rotation_availability",
        new=AsyncMock(side_effect=AvailabilityError.invalid_find_time(reason=AvailabilityFindTimeReason.MISSING_TIME)),
    ):
        await handle_slash_rotation_availability(bot=bot, interaction=avail_err_ix, when="tomorrow")
    assert get_command_metric_outcome(target=avail_err_ix) is MetricOutcome.REJECTED

    party_err_ix = make_interaction()
    with patch(
        "handlers.rotation.rotations.load_rotation_availability",
        new=AsyncMock(side_effect=PartyError.not_found(alias="hene")),
    ):
        await handle_slash_rotation_availability(bot=bot, interaction=party_err_ix)
    assert get_command_metric_outcome(target=party_err_ix) is MetricOutcome.REJECTED


async def test_handle_slash_rotation_edit_channel_and_delete():
    bot = make_bot()
    rotation = make_test_rotation()

    # /rotation edit
    edit_ix = make_interaction()
    with (
        patch(
            "handlers.rotation.rotations.prepare_rotation_edit",
            new=AsyncMock(return_value=RotationEditContext(rotation=rotation)),
        ),
        patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_edit(interaction=edit_ix)
    edit_kwargs = assert_allowed_mentions_none(edit_ix.edit_original_response)
    assert isinstance(edit_kwargs["view"], RotationEditLauncherView)

    # /rotation channel (passes bot=bot for archived-thread fallback)
    chan_ix = make_interaction()
    target_channel = MagicMock(spec=discord.TextChannel)
    target_channel.id = 777
    moved_rotation = make_test_rotation(channel_id=777)
    move_res = UpdateRotationChannelResult(rotation=moved_rotation, previous_channel_id=555, changed=True)
    with (
        patch("handlers.rotation.rotations.update_rotation_channel", new=AsyncMock(return_value=move_res)) as mock_move,
        patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_channel(
            bot=bot,
            interaction=chan_ix,
            channel=target_channel,
            alias="hene",
        )
    assert mock_move.await_args.kwargs["ctx"].bot is bot
    assert mock_move.await_args.kwargs["rotation"] == RotationRef.by_alias("hene")
    chan_kwargs = assert_allowed_mentions_none(chan_ix.edit_original_response)
    assert "<#777>" in chan_kwargs["embed"].description

    # /rotation channel AdminPermissionError -> REJECTED
    chan_perm_ix = make_interaction()
    with patch(
        "handlers.rotation.rotations.update_rotation_channel",
        new=AsyncMock(side_effect=AdminPermissionError()),
    ):
        await handle_slash_rotation_channel(bot=bot, interaction=chan_perm_ix, channel=target_channel)
    assert get_command_metric_outcome(target=chan_perm_ix) is MetricOutcome.REJECTED
    assert chan_perm_ix.edit_original_response.await_args.kwargs["content"] == ADMIN_PERMISSION_ERROR

    # /rotation delete
    del_ix = make_interaction()
    with (
        patch(
            "handlers.rotation.rotations.prepare_rotation_delete",
            new=AsyncMock(return_value=RotationDeleteContext(rotation=rotation)),
        ) as mock_del,
        patch("handlers.rotation.rotations.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_rotation_delete(interaction=del_ix, alias=None)
    assert mock_del.await_args.kwargs["rotation"] == RotationRef.by_channel(555)
    del_kwargs = assert_allowed_mentions_none(del_ix.edit_original_response)
    assert isinstance(del_kwargs["view"], RotationDeleteConfirmView)
