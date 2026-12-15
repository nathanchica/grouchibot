from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest
from pydantic import ValidationError

from data.party.constants import PartyAccess
from data.rotation.models import Rotation
from services.common import UserRestriction
from services.errors import AdminPermissionError, DatabaseUnavailableError
from services.rotation.errors import RotationError
from services.rotation.types import (
    AddRotationMembersOutcome,
    CreateRotationInput,
    CreateRotationResult,
    EditRotationResult,
    IneligibleRotationMember,
    RotationPrerequisiteFailure,
    RotationRef,
)
from tests.factories import make_rotation
from utils.constants import ADMIN_PERMISSION_ERROR, BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from views import common as common_views
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, ViewContext
from views.rotation import modals as modals_module
from views.rotation.launcher_view import RotationEditLauncherView
from views.rotation.modals import (
    AddRotationMembersModal,
    CreateRotationModal,
    EditRotationModal,
)


def _make_interaction(
    *,
    guild_id: int | None = 1,
    user_id: int = 100,
    channel: object | None = None,
    message: object | None = None,
    response_done: bool = False,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, get_member=MagicMock(return_value=None)) if guild_id is not None else None
    user = SimpleNamespace(id=user_id, display_name="Alice")
    is_done_mock = MagicMock(return_value=response_done)

    def _mark_done(**_kwargs: object) -> None:
        is_done_mock.configure_mock(return_value=True)

    response = SimpleNamespace(
        is_done=is_done_mock,
        defer=AsyncMock(side_effect=lambda **_k: _mark_done()),
        send_message=AsyncMock(side_effect=lambda *_a, **_k: _mark_done()),
        edit_message=AsyncMock(side_effect=lambda *_a, **_k: _mark_done()),
        send_modal=AsyncMock(side_effect=lambda *_a, **_k: _mark_done()),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        guild_id=guild_id,
        channel=channel or SimpleNamespace(id=555),
        user=user,
        message=message,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
        delete_original_response=AsyncMock(),
    )


def _assert_edited_ephemeral_notice(mock_edit: AsyncMock, expected_substring: str) -> None:
    mock_edit.assert_awaited_once()
    kwargs = mock_edit.await_args.kwargs
    assert expected_substring in kwargs["content"]
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


def _make_rot(*, alias: str = "hene", access: PartyAccess = PartyAccess.PUBLIC) -> Rotation:
    return make_rotation(
        id=uuid4(),
        server_id=1,
        name="Henesys Map",
        alias=alias,
        access=access,
        description="24/7 grind",
        channel_id=555,
        leader_ids=(100,),
    )


async def test_rotation_modal_layouts_and_argument_validation() -> None:
    rot = _make_rot()
    create_modal = CreateRotationModal(author_id=100)
    assert len(create_modal.children) == 4
    assert all(isinstance(item, discord.ui.Label) for item in create_modal.children)
    assert create_modal.name_input.placeholder == "e.g. Dilapidated Tomb"
    assert create_modal.alias_input.placeholder == "e.g. DT"

    edit_modal = EditRotationModal(rotation=rot, author_id=100)
    assert len(edit_modal.children) == 4
    assert edit_modal.name_input.default == "Henesys Map"
    assert edit_modal.alias_input.default == "hene"
    assert edit_modal.description_input.default == "24/7 grind"

    add_modal = AddRotationMembersModal(rotation_id=rot.id, rotation_alias=rot.party.alias, author_id=100)
    assert len(add_modal.children) == 1
    assert isinstance(add_modal.children[0], discord.ui.Label)
    assert isinstance(add_modal.members_select, discord.ui.UserSelect)
    assert add_modal.members_select.min_values == 1
    assert add_modal.members_select.max_values == 25

    with pytest.raises(ValueError, match="not both"):
        AddRotationMembersModal(rotation=RotationRef.by_alias("hene"), rotation_id=rot.id)
    with pytest.raises(ValueError, match="required"):
        AddRotationMembersModal()
    with pytest.raises(ValueError, match="response_mode='public_message'"):
        CreateRotationModal(response_mode="public_message")
    with pytest.raises(ValueError, match="Unsupported modal response_mode"):
        CreateRotationModal(response_mode="bad")  # type: ignore[arg-type]


async def test_create_rotation_modal_submit_and_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot = _make_rot()
    result = CreateRotationResult(rotation=rot, role_warnings=())
    create_mock = AsyncMock(return_value=result)
    monkeypatch.setattr(modals_module, "create_server_rotation", create_mock)

    on_success = AsyncMock()
    channel_obj = SimpleNamespace(id=555)
    modal = CreateRotationModal(
        channel=channel_obj,
        author_id=100,
        on_success=on_success,
        response_mode="public_message",
    )
    modal.name_input._value = "Henesys Map"
    modal.alias_input._value = "hene"
    modal.description_input._value = "24/7 grind"

    inter = _make_interaction(user_id=100)
    await modal.on_submit(inter)  # type: ignore[arg-type]
    create_mock.assert_awaited_once()
    assert create_mock.await_args.kwargs["channel"] is channel_obj
    on_success.assert_awaited_once_with(inter, result)

    # Pydantic ValidationError from service maps to user-facing message.
    try:
        CreateRotationInput(name="  ", alias="create")
    except ValidationError as exc:
        val_err = exc
    monkeypatch.setattr(modals_module, "create_server_rotation", AsyncMock(side_effect=val_err))
    err_modal = CreateRotationModal(channel=channel_obj, author_id=100)
    err_modal.name_input._value = "  "
    err_modal.alias_input._value = "create"
    err_inter = _make_interaction(user_id=100)
    await err_modal.on_submit(err_inter)  # type: ignore[arg-type]
    _assert_edited_ephemeral_notice(err_inter.edit_original_response, "Please fix the following issues:")

    # AdminPermissionError -> ADMIN_PERMISSION_ERROR
    monkeypatch.setattr(modals_module, "create_server_rotation", AsyncMock(side_effect=AdminPermissionError()))
    perm_inter = _make_interaction(user_id=100)
    await err_modal.on_submit(perm_inter)  # type: ignore[arg-type]
    _assert_edited_ephemeral_notice(perm_inter.edit_original_response, ADMIN_PERMISSION_ERROR)

    # RotationError -> formatted rotation error
    monkeypatch.setattr(
        modals_module,
        "create_server_rotation",
        AsyncMock(side_effect=RotationError.already_exists(alias="hene")),
    )
    dup_inter = _make_interaction(user_id=100)
    await err_modal.on_submit(dup_inter)  # type: ignore[arg-type]
    _assert_edited_ephemeral_notice(dup_inter.edit_original_response, "`hene` already exists")

    # Generic DB/unexpected error -> GENERIC_ERROR
    monkeypatch.setattr(modals_module, "create_server_rotation", AsyncMock(side_effect=RuntimeError("boom")))
    boom_inter = _make_interaction(user_id=100)
    await err_modal.on_submit(boom_inter)  # type: ignore[arg-type]
    _assert_edited_ephemeral_notice(boom_inter.edit_original_response, GENERIC_ERROR)

    # Post-commit callback failure falls back to display_error_message
    monkeypatch.setattr(modals_module, "create_server_rotation", AsyncMock(return_value=result))
    cb_fail_modal = CreateRotationModal(
        channel=channel_obj,
        author_id=100,
        on_success=AsyncMock(side_effect=RuntimeError("post commit fail")),
        response_mode="public_message",
    )
    cb_fail_modal.name_input._value = "Henesys Map"
    cb_fail_modal.alias_input._value = "hene"
    cb_inter = _make_interaction(user_id=100)
    await cb_fail_modal.on_submit(cb_inter)  # type: ignore[arg-type]
    cb_inter.delete_original_response.assert_awaited_once()
    cb_inter.followup.send.assert_awaited_once()
    followup_msg = cb_inter.followup.send.await_args.args[0]
    assert "display could not be updated" in followup_msg


async def test_create_rotation_modal_prechecks_and_restrictions(monkeypatch: pytest.MonkeyPatch) -> None:
    modal = CreateRotationModal(author_id=100)
    dm_inter = _make_interaction(guild_id=None, user_id=100)
    assert await modal.interaction_check(dm_inter) is False  # type: ignore[arg-type]
    assert dm_inter.response.send_message.await_args.args[0] == GUILD_ONLY_ERROR

    other_inter = _make_interaction(guild_id=1, user_id=999)
    assert await modal.interaction_check(other_inter) is False  # type: ignore[arg-type]
    assert other_inter.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR

    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=UserRestriction(kind="blocked_role")),  # type: ignore[arg-type]
    )
    restricted_inter = _make_interaction(guild_id=1, user_id=100)
    assert await modal.interaction_check(restricted_inter) is False  # type: ignore[arg-type]
    _assert_edited_ephemeral_notice(restricted_inter.edit_original_response, BOT_ACCESS_DENIED_ERROR)

    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    )
    db_inter = _make_interaction(guild_id=1, user_id=100)
    assert await modal.interaction_check(db_inter) is False  # type: ignore[arg-type]
    _assert_edited_ephemeral_notice(db_inter.edit_original_response, GENERIC_ERROR)


async def test_edit_rotation_modal_and_launcher_view(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot = _make_rot()
    updated_rot = _make_rot(alias="hene2", access=PartyAccess.PRIVATE)
    edit_result = EditRotationResult(previous=rot, rotation=updated_rot)
    monkeypatch.setattr(modals_module, "edit_server_rotation", AsyncMock(return_value=edit_result))

    launcher_inter = _make_interaction(user_id=100)
    on_edit_submitted = AsyncMock()
    launcher = RotationEditLauncherView(
        view_ctx=ViewContext(author_id=100, embed_color=0x336699),
        rotation=rot,
        is_ephemeral=True,
        interaction=launcher_inter,  # type: ignore[arg-type]
        on_edit_submitted=on_edit_submitted,
    )
    try:
        # Clicking Edit Rotation opens EditRotationModal.
        open_inter = _make_interaction(user_id=100)
        await launcher.edit_button.callback(open_inter)  # type: ignore[arg-type]
        open_inter.response.send_modal.assert_awaited_once()
        sent_modal = open_inter.response.send_modal.await_args.args[0]
        assert isinstance(sent_modal, EditRotationModal)

        # Submitting the modal updates the launcher and triggers on_edit_submitted.
        submit_inter = _make_interaction(user_id=100)
        sent_modal.name_input._value = "Henesys Map"
        sent_modal.alias_input._value = "hene2"
        await sent_modal.on_submit(submit_inter)  # type: ignore[arg-type]
        assert launcher.rotation is updated_rot
        assert launcher.edit_button.disabled is True
        assert launcher.cancel_button.disabled is True
        on_edit_submitted.assert_awaited_once_with(submit_inter, edit_result)

        # Timeout on ephemeral launcher edits original response.
        await launcher.on_timeout()
        launcher_inter.edit_original_response.assert_awaited_once()
    finally:
        launcher.stop()

    # Cancel button disables launcher cleanly.
    cancel_launcher = RotationEditLauncherView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
    )
    try:
        cancel_inter = _make_interaction(user_id=100)
        await cancel_launcher.cancel_button.callback(cancel_inter)  # type: ignore[arg-type]
        assert cancel_launcher.edit_button.disabled is True
        cancel_inter.response.edit_message.assert_awaited_once()
    finally:
        cancel_launcher.stop()

    # Deleted rotation triggers on_rotation_deleted callback on EditRotationModal.
    on_deleted = AsyncMock()
    monkeypatch.setattr(
        modals_module,
        "edit_server_rotation",
        AsyncMock(side_effect=RotationError.not_found(rotation_id=str(rot.id))),
    )
    del_modal = EditRotationModal(
        rotation=rot,
        author_id=100,
        on_rotation_deleted=on_deleted,
        response_mode="update_message",
    )
    del_inter = _make_interaction(user_id=100)
    await del_modal.on_submit(del_inter)  # type: ignore[arg-type]
    on_deleted.assert_awaited_once_with(del_inter)


async def test_add_rotation_members_modal_resolution_and_submit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot = _make_rot()

    # Build a mock Member, User (resolved via guild.get_member), and digit ID string.
    member_1 = MagicMock(spec=discord.Member)
    member_1.id = 201
    user_2 = MagicMock(spec=discord.User)
    user_2.id = 202
    user_2.bot = False
    user_2.system = False
    member_2 = MagicMock(spec=discord.Member)
    member_2.id = 202
    member_3 = MagicMock(spec=discord.Member)
    member_3.id = 203

    outcome = AddRotationMembersOutcome(
        rotation=rot,
        added_user_ids=(201, 202),
        already_member_user_ids=(),
        ineligible_members=(
            IneligibleRotationMember(
                user_id=203,
                missing_prerequisites=(RotationPrerequisiteFailure.MISSING_TIMEZONE,),
            ),
        ),
        active_character_names={201: "Hero201", 202: "Mage202"},
    )
    add_mock = AsyncMock(return_value=outcome)
    monkeypatch.setattr(modals_module, "add_members_to_rotation", add_mock)

    modal = AddRotationMembersModal(
        rotation_id=rot.id,
        rotation_alias=rot.party.alias,
        author_id=100,
    )
    modal.members_select._values = [member_1, user_2, "203"]  # type: ignore[assignment]

    inter = _make_interaction(user_id=100)
    inter.guild.get_member = MagicMock(side_effect=lambda uid: {202: member_2, 203: member_3}.get(uid))
    await modal.on_submit(inter)  # type: ignore[arg-type]
    add_mock.assert_awaited_once()
    assert add_mock.await_args.kwargs["targets"] == [member_1, member_2, member_3]
    _assert_edited_ephemeral_notice(inter.edit_original_response, "<@201> (**Hero201**)")
    assert "Skipped (missing prerequisites):" in inter.edit_original_response.await_args.kwargs["content"]

    # Bot User rejected before calling service.
    bot_user = MagicMock(spec=discord.User)
    bot_user.id = 999
    bot_user.bot = True
    bot_user.system = False
    modal.members_select._values = [bot_user]  # type: ignore[assignment]
    bot_inter = _make_interaction(user_id=100)
    await modal.on_submit(bot_inter)  # type: ignore[arg-type]
    _assert_edited_ephemeral_notice(bot_inter.edit_original_response, "cannot include a bot")

    # Empty selection rejected.
    modal.members_select._values = []  # type: ignore[assignment]
    empty_inter = _make_interaction(user_id=100)
    await modal.on_submit(empty_inter)  # type: ignore[arg-type]
    _assert_edited_ephemeral_notice(empty_inter.edit_original_response, "select at least one server member")
