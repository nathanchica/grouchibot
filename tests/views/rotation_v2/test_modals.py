"""Tests for `views/rotation_v2/modals.py`."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from data.rotation_v2.constants import ROTATION_DESCRIPTION_MAX_LENGTH, RotationAccess
from services.rotation_v2.common import RotationActor
from services.rotation_v2.effects import EffectDispatchResult
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.members import AddMembersResult
from services.rotation_v2.rotations import CreateRotationResult, EditRotationResult, RotationEditContext
from tests.views.rotation_v2.helpers import make_rotation, make_team
from utils.interactions import DeferredNoticeMode, get_interaction_deferred_mode
from views.rotation_v2.modals import (
    AddRotationMembersModal,
    CreateRotationModal,
    EditRotationModal,
)


def _make_interaction(*, user_id: int = 1, guild_id: int = 100, channel_id: int = 200) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=user_id)
    interaction.guild = SimpleNamespace(id=guild_id, chunked=False, members=[])
    interaction.channel = SimpleNamespace(id=channel_id)
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.defer = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    return interaction


async def test_create_rotation_modal_passes_spec_and_role_warnings():
    rot = make_rotation()
    team = make_team(rotation_id=rot.id)
    result = CreateRotationResult(
        rotation=rot,
        default_team=team,
        leader_ids=(1,),
        effect_result=EffectDispatchResult(),
    )
    role_setup = AsyncMock(return_value=("role_create_missing_permissions",))
    modal = CreateRotationModal(
        author_id=1,
        on_created_role_setup=role_setup,
    )
    assert modal.description_input.max_length == ROTATION_DESCRIPTION_MAX_LENGTH == 200

    modal.name_input._value = "Boss Rotation"
    modal.alias_input._value = "boss"
    modal.description_input._value = "a" * 180

    interaction = _make_interaction()
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1, is_server_admin=True)),
        ),
        patch("views.rotation_v2.modals.create_rotation", new=AsyncMock(return_value=result)) as mock_create,
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await modal.on_submit(interaction)

    assert mock_create.await_args is not None
    spec = mock_create.await_args.kwargs["spec"]
    assert spec.channel_id == 200
    assert spec.access is RotationAccess.PUBLIC
    assert len(spec.description) == 180
    role_setup.assert_awaited_once_with(interaction, result)
    assert modal.last_role_warnings == ("role_create_missing_permissions",)
    mock_notice.assert_awaited_once()


async def test_edit_rotation_modal_defaults_and_deleted_callback():
    rot = make_rotation(access=RotationAccess.PRIVATE, description="Night shift")
    on_deleted = AsyncMock()
    modal = EditRotationModal.from_context(
        context=RotationEditContext(rotation=rot),
        author_id=1,
        on_rotation_deleted=on_deleted,
        response_mode="public_message",
        on_success=AsyncMock(),
    )
    assert modal.name_input.default == rot.name
    assert modal.alias_input.default == rot.alias
    assert modal.description_input.default == "Night shift"
    assert any(opt.value == "private" and opt.default for opt in modal.access_radio.options)

    interaction = _make_interaction()
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.modals.edit_rotation",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_found()),
        ),
    ):
        await modal.on_submit(interaction)
    interaction.delete_original_response.assert_awaited_once()
    on_deleted.assert_awaited_once_with(interaction)

    # Non-404 HTTP error deleting a PUBLIC_THINKING placeholder preserves PUBLIC_THINKING mode.
    http_response = MagicMock()
    http_response.status = 500
    http_response.reason = "Internal Server Error"
    delete_failed = discord.HTTPException(http_response, "boom")
    on_deleted_fail = AsyncMock()
    fail_modal = EditRotationModal.from_context(
        context=RotationEditContext(rotation=rot),
        author_id=1,
        on_rotation_deleted=on_deleted_fail,
        response_mode="public_message",
        on_success=AsyncMock(),
    )
    fail_inter = _make_interaction()
    fail_inter.delete_original_response = AsyncMock(side_effect=delete_failed)
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.modals.edit_rotation",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_found()),
        ),
    ):
        await fail_modal.on_submit(fail_inter)
    assert get_interaction_deferred_mode(interaction=fail_inter) is DeferredNoticeMode.PUBLIC_THINKING
    on_deleted_fail.assert_awaited_once_with(fail_inter)

    # Normal submit invokes on_success callback.
    edit_res = EditRotationResult(
        previous=rot,
        rotation=rot,
        changed=False,
        alias_changed=False,
        effect_result=EffectDispatchResult(),
    )
    ok_cb = AsyncMock()
    ok_modal = EditRotationModal(rotation=rot, author_id=1, on_success=ok_cb, response_mode="update_message")
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.modals.edit_rotation", new=AsyncMock(return_value=edit_res)),
    ):
        await ok_modal.on_submit(_make_interaction())
    ok_cb.assert_awaited_once()


async def test_add_rotation_members_modal_rejects_bots_and_includes_extra_members():
    rot = make_rotation()
    modal = AddRotationMembersModal(rotation_id=rot.id, rotation_alias=rot.alias, author_id=1)

    bot_member = MagicMock(spec=discord.Member)
    bot_member.id = 999
    bot_member.bot = True
    bot_member.system = False
    modal.members_select._values = [bot_member]

    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.add_members", new=AsyncMock()) as mock_add,
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await modal.on_submit(_make_interaction())
    mock_add.assert_not_awaited()
    assert mock_notice.await_args is not None
    assert "Bots" in mock_notice.await_args.kwargs["message"]

    # Valid member passes through inside ServerMembershipSnapshot.
    good_member = MagicMock(spec=discord.Member)
    good_member.id = 42
    good_member.bot = False
    good_member.system = False
    good_member.roles = [SimpleNamespace(id=77)]
    modal.members_select._values = [good_member]
    add_res = AddMembersResult(
        rotation=rot,
        added_user_ids=(42,),
        already_member_user_ids=(),
        ineligible_members=(),
        active_character_names={42: "Hero"},
        effect_result=EffectDispatchResult(),
    )
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.modals.add_members", new=AsyncMock(return_value=add_res)) as mock_add_ok,
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_notice_ok,
    ):
        await modal.on_submit(_make_interaction())

    assert mock_add_ok.await_args is not None
    assert mock_add_ok.await_args.kwargs["user_ids"] == (42,)
    snap = mock_add_ok.await_args.kwargs["membership"]
    assert snap.member_role_ids_by_user[42] == frozenset({77})
    mock_notice_ok.assert_awaited_once()


async def test_add_rotation_members_modal_rejects_string_bot_id_and_non_ascii_digits():
    rot = make_rotation()
    modal = AddRotationMembersModal(rotation_id=rot.id, rotation_alias=rot.alias, author_id=1)

    bot_member = MagicMock(spec=discord.Member)
    bot_member.id = 888
    bot_member.bot = True
    bot_member.system = False
    modal.members_select._values = ["888"]
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.lookup_guild_member", new=AsyncMock(return_value=bot_member)),
        patch("views.rotation_v2.modals.add_members", new=AsyncMock()) as mock_add,
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await modal.on_submit(_make_interaction())
    mock_add.assert_not_awaited()
    assert mock_notice.await_args is not None
    assert "Bots" in mock_notice.await_args.kwargs["message"]

    # Non-ASCII digit string is rejected as invalid instead of crashing inside int().
    modal.members_select._values = ["²"]
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_err_notice,
    ):
        await modal.on_submit(_make_interaction())
    mock_err_notice.assert_awaited_once()


async def test_edit_rotation_modal_passes_changed_flag_and_records_deleted_deferred_mode():
    rot = make_rotation()
    edit_res = EditRotationResult(
        previous=rot,
        rotation=rot,
        changed=False,
        alias_changed=False,
        effect_result=EffectDispatchResult(),
    )
    ok_modal = EditRotationModal(
        rotation=rot,
        author_id=1,
        on_success=AsyncMock(side_effect=RuntimeError("display failed")),
        response_mode="update_message",
    )
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch("views.rotation_v2.modals.edit_rotation", new=AsyncMock(return_value=edit_res)),
        patch("views.rotation_v2.modals.send_deferred_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        await ok_modal.on_submit(_make_interaction())
    assert mock_notice.await_args is not None
    assert "Your change went through" not in mock_notice.await_args.kwargs["message"]
    assert "couldn't update the display" in mock_notice.await_args.kwargs["message"]

    seen_modes: list[DeferredNoticeMode] = []

    async def _capture_deleted(inter: discord.Interaction) -> None:
        seen_modes.append(get_interaction_deferred_mode(interaction=inter))

    ephemeral_modal = EditRotationModal(
        rotation=rot,
        author_id=1,
        on_rotation_deleted=_capture_deleted,
        response_mode="ephemeral_notice",
    )
    with (
        patch("views.rotation_v2.modals.precheck_interaction_guild_caller", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.modals.authorize_caller_interaction", new=AsyncMock(return_value=True)),
        patch(
            "views.rotation_v2.modals.resolve_rotation_actor",
            new=AsyncMock(return_value=RotationActor(user_id=1)),
        ),
        patch(
            "views.rotation_v2.modals.edit_rotation",
            new=AsyncMock(side_effect=RotationV2ServiceError.rotation_not_found()),
        ),
    ):
        await ephemeral_modal.on_submit(_make_interaction())
    assert seen_modes == [DeferredNoticeMode.EPHEMERAL_THINKING]
