import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest

from data.party.constants import PartyAccess
from data.rotation.constants import RotationStatus
from data.rotation.models import RotationSlot
from data.rotation.types import RotationListEntry, RotationListPage
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError
from services.rotation.types import (
    DeleteRotationResult,
    DeleteRotationTeamOutcome,
    RotationListViewData,
    RotationRef,
)
from tests.factories import make_party_member, make_rotation, make_rotation_team
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from views import common as common_views
from views.common import CALLER_ONLY_CONTROL_ERROR, CALLER_ONLY_USER_CONTROL_ERROR, ViewContext
from views.rotation import delete_view as delete_module
from views.rotation import list_view as list_module
from views.rotation.delete_view import RotationDeleteConfirmView, TeamDeleteConfirmView
from views.rotation.formatting.common import (
    ROTATION_DELETE_TIMEOUT_SECONDS,
    ROTATION_NO_LONGER_EXISTS_ERROR,
)
from views.rotation.list_view import RotationListView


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
    client: object | None = None,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, get_member=MagicMock(return_value=None))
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
        client=client if client is not None else SimpleNamespace(get_user=MagicMock(return_value=None)),
        message=message,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


def _make_list_entry(idx: int) -> RotationListEntry:
    return RotationListEntry(
        rotation_id=uuid4(),
        server_id=1,
        name=f"Rotation {idx}",
        alias=f"rot{idx}",
        access=PartyAccess.PUBLIC,
        channel_id=500 + idx,
        status=RotationStatus.RUNNING if idx % 2 == 0 else RotationStatus.STOPPED,
        team_count=1,
        slot_count=2,
        member_count=3,
        leader_ids=(100,),
    )


async def test_rotation_list_view_empty_single_and_paginated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    view_ctx = ViewContext(author_id=100, embed_color=0x336699)

    with pytest.raises(ValueError, match="positive integer"):
        RotationListView(
            view_ctx=view_ctx,
            list_page=RotationListPage(entries=(), page=0, page_size=0, total_count=0, total_pages=1),
        )
    with pytest.raises(ValueError, match="positive integer"):
        RotationListView(
            view_ctx=view_ctx,
            list_page=RotationListPage(entries=(), page=0, page_size=True, total_count=0, total_pages=1),  # type: ignore[arg-type]
        )

    empty_view = RotationListView(
        view_ctx=view_ctx,
        list_page=RotationListPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1),
    )
    assert empty_view.is_finished() is True
    assert "No rotations have been created in this server yet." in _collect_text(empty_view.container)

    page_0 = RotationListPage(entries=(_make_list_entry(1),), page=0, page_size=1, total_count=2, total_pages=2)
    page_1 = RotationListPage(entries=(_make_list_entry(2),), page=1, page_size=1, total_count=2, total_pages=2)
    monkeypatch.setattr(
        list_module,
        "load_server_rotations_page",
        AsyncMock(side_effect=lambda **kw: RotationListViewData(page=page_1 if kw["page"] == 1 else page_0)),
    )

    eph_inter = _make_interaction(user_id=100)
    view = RotationListView(
        view_ctx=view_ctx,
        list_page=page_0,
        is_ephemeral=True,
        interaction=eph_inter,  # type: ignore[arg-type]
    )
    try:
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is False

        # Non-caller rejected.
        other_inter = _make_interaction(user_id=999)
        await view.next_button.callback(other_inter)  # type: ignore[arg-type]
        assert other_inter.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR

        # Caller navigates forward and back.
        next_inter = _make_interaction(user_id=100)
        await view.next_button.callback(next_inter)  # type: ignore[arg-type]
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        assert "[rot2]" in _collect_text(view.container)

        prev_inter = _make_interaction(user_id=100)
        await view.prev_button.callback(prev_inter)  # type: ignore[arg-type]
        assert view.page == 0
        assert "[rot1]" in _collect_text(view.container)

        # DB failure sends ephemeral notice.
        monkeypatch.setattr(list_module, "load_server_rotations_page", AsyncMock(side_effect=RuntimeError("db err")))
        err_inter = _make_interaction(user_id=100)
        await view.next_button.callback(err_inter)  # type: ignore[arg-type]
        assert err_inter.followup.send.await_args.args[0] == GENERIC_ERROR

        # Timeout disables buttons and edits original ephemeral response.
        await view.on_timeout()
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is True
        eph_inter.edit_original_response.assert_awaited_once()
    finally:
        view.stop()


async def test_rotation_delete_confirm_view_flows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot = make_rotation(
        id=uuid4(),
        server_id=1,
        name="Henesys Map",
        alias="hene",
        channel_id=555,
        members=(make_party_member(user_id=200),),
    )

    bad_rot = make_rotation(name="No ID", alias="noid")
    bad_rot.id = None  # type: ignore[assignment]
    with pytest.raises(ValueError, match=r"rotation\.id is required"):
        RotationDeleteConfirmView(view_ctx=ViewContext(author_id=100), rotation=bad_rot)

    on_confirmed = AsyncMock()
    eph_inter = _make_interaction(user_id=100)
    view = RotationDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        is_ephemeral=True,
        interaction=eph_inter,  # type: ignore[arg-type]
        on_confirmed=on_confirmed,
    )
    try:
        prompt_text = _collect_text(view.container)
        assert "<#555>" in prompt_text
        assert "1 team, 1 roster member" in prompt_text

        # Non-caller rejected with admin-only message.
        other_inter = _make_interaction(user_id=999)
        await view.confirm_button.callback(other_inter)  # type: ignore[arg-type]
        assert other_inter.response.send_message.await_args.args[0] == CALLER_ONLY_CONTROL_ERROR

        # AdminPermissionError -> ephemeral notice.
        monkeypatch.setattr(delete_module, "delete_server_rotation", AsyncMock(side_effect=AdminPermissionError()))
        adm_inter = _make_interaction(user_id=100)
        await view.confirm_button.callback(adm_inter)  # type: ignore[arg-type]
        assert adm_inter.followup.send.await_args.args[0] == ADMIN_PERMISSION_ERROR

        # Success -> disables controls, updates view, calls on_confirmed.
        del_result = DeleteRotationResult(rotation=rot, role_warnings=("role_delete_failed",))
        monkeypatch.setattr(delete_module, "delete_server_rotation", AsyncMock(return_value=del_result))
        ok_inter = _make_interaction(user_id=100)
        await view.confirm_button.callback(ok_inter)  # type: ignore[arg-type]
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        assert view.is_finished() is True
        assert "Rotation Deleted" in _collect_text(view.container)
        assert "Could not delete the rotation role" in _collect_text(view.container)
        on_confirmed.assert_awaited_once_with(ok_inter, del_result)
    finally:
        view.stop()

    # Cancel button flow.
    cancel_view = RotationDeleteConfirmView(view_ctx=ViewContext(author_id=100), rotation=rot)
    try:
        cancel_inter = _make_interaction(user_id=100)
        await cancel_view.cancel_button.callback(cancel_inter)  # type: ignore[arg-type]
        assert cancel_view.confirm_button.disabled is True
        assert "Deletion Cancelled" in _collect_text(cancel_view.container)
    finally:
        cancel_view.stop()

    # Missing rotation + timeout flow.
    on_missing = AsyncMock()
    missing_inter = _make_interaction(user_id=100)
    missing_view = RotationDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        is_ephemeral=True,
        interaction=missing_inter,  # type: ignore[arg-type]
        on_rotation_missing=on_missing,
    )
    try:
        monkeypatch.setattr(
            delete_module,
            "delete_server_rotation",
            AsyncMock(side_effect=RotationError.not_found(rotation_id=str(rot.id))),
        )
        click_inter = _make_interaction(user_id=100)
        await missing_view.confirm_button.callback(click_inter)  # type: ignore[arg-type]
        assert ROTATION_NO_LONGER_EXISTS_ERROR in _collect_text(missing_view.container)
        on_missing.assert_awaited_once_with(click_inter)

        await missing_view.on_timeout()
        assert "Deletion Timed Out" in _collect_text(missing_view.container)
        missing_inter.edit_original_response.assert_awaited_once()
    finally:
        missing_view.stop()


def _make_slot(*, team_id, name: str, sort_order: int = 1) -> RotationSlot:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return RotationSlot(
        id=uuid4(),
        team_id=team_id,
        name=name,
        sort_order=sort_order,
        created_at=now,
        updated_at=now,
    )


def _assert_non_pinging_edit(edit_mock: AsyncMock, view: discord.ui.LayoutView) -> None:
    edit_mock.assert_awaited_once()
    kwargs = edit_mock.await_args.kwargs
    assert kwargs["view"] is view
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert allowed.everyone is False
    assert allowed.users is False
    assert allowed.roles is False


async def test_team_delete_confirm_view_validation_and_prompt_formatting() -> None:
    rot_id = uuid4()
    team_id = uuid4()
    slots = (_make_slot(team_id=team_id, name="Top", sort_order=1),)
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="*ch19* [Main]", slots=slots)
    rot = make_rotation(id=rot_id, server_id=1, name="[Henesys] *Farm*", alias="hene", teams=(team,))
    view_ctx = ViewContext(author_id=100, embed_color=0x123456)

    bad_rot = make_rotation(name="No ID", alias="noid")
    bad_rot.id = None  # type: ignore[assignment]
    with pytest.raises(ValueError, match=r"rotation\.id is required"):
        TeamDeleteConfirmView(view_ctx=view_ctx, rotation=bad_rot, team=team)

    bad_team = make_rotation_team(rotation_id=rot_id, name="No ID")
    bad_team.id = None  # type: ignore[assignment]
    with pytest.raises(ValueError, match=r"team\.id is required"):
        TeamDeleteConfirmView(view_ctx=view_ctx, rotation=rot, team=bad_team)

    with pytest.raises(ValueError, match="non-negative integer"):
        TeamDeleteConfirmView(view_ctx=view_ctx, rotation=rot, team=team, slot_count=-1)

    with pytest.raises(ValueError, match="non-negative integer"):
        TeamDeleteConfirmView(view_ctx=view_ctx, rotation=rot, team=team, slot_count=True)  # type: ignore[arg-type]

    # Single slot inferred from team.slots, markdown escaped, and cascade details included.
    single_view = TeamDeleteConfirmView(view_ctx=view_ctx, rotation=rot, team=team)
    try:
        assert single_view.timeout == ROTATION_DELETE_TIMEOUT_SECONDS
        assert single_view.is_ephemeral is True
        assert single_view.container.accent_color == 0x123456
        assert single_view.slot_count == 1
        assert single_view.content_length() < 4000
        prompt = _collect_text(single_view.container)
        assert "\\*ch19\\* \\[Main\\]" in prompt
        assert "\\[Henesys\\] \\*Farm\\*" in prompt
        assert "`hene`" in prompt
        assert "1 slot" in prompt
        assert "1 slots" not in prompt
        assert "slots, priority lists, shifts, and fill requests" in prompt
        assert "\u2014" not in prompt
    finally:
        single_view.stop()

    # Zero and plural slot counts render cleanly when slot_count is passed explicitly.
    zero_view = TeamDeleteConfirmView(view_ctx=view_ctx, rotation=rot, team=team, slot_count=0)
    plural_view = TeamDeleteConfirmView(view_ctx=view_ctx, rotation=rot, team=team, slot_count=3)
    try:
        assert "0 slots" in _collect_text(zero_view.container)
        assert "3 slots" in _collect_text(plural_view.container)
    finally:
        zero_view.stop()
        plural_view.stop()


async def test_team_delete_confirm_view_confirm_cancel_and_caller_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot_id = uuid4()
    team_id = uuid4()
    slots = (
        _make_slot(team_id=team_id, name="Top", sort_order=1),
        _make_slot(team_id=team_id, name="Bot", sort_order=2),
    )
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="ch19", slots=slots)
    rot = make_rotation(id=rot_id, server_id=1, name="Henesys Map", alias="hene", teams=(team,))
    after_rot = make_rotation(id=rot_id, server_id=1, name="Henesys Map", alias="hene", teams=())

    on_confirmed = AsyncMock()
    bot_client = SimpleNamespace(get_user=MagicMock(return_value=None))
    eph_inter = _make_interaction(user_id=100, client=bot_client)
    view = TeamDeleteConfirmView(
        view_ctx=ViewContext(author_id=100, bot=bot_client),  # type: ignore[arg-type]
        rotation=rot,
        team=team,
        slot_count=2,
        is_ephemeral=True,
        interaction=eph_inter,  # type: ignore[arg-type]
        on_confirmed=on_confirmed,
    )
    try:
        delete_mock = AsyncMock(
            return_value=DeleteRotationTeamOutcome(
                rotation=after_rot,
                deleted_team=team,
                deleted_slot_count=2,
            )
        )
        monkeypatch.setattr(delete_module, "delete_rotation_team", delete_mock)

        # Non-caller rejected on Confirm Delete and Cancel without touching DB.
        other_confirm_inter = _make_interaction(user_id=999)
        await view.confirm_button.callback(other_confirm_inter)  # type: ignore[arg-type]
        assert other_confirm_inter.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR
        delete_mock.assert_not_awaited()

        other_cancel_inter = _make_interaction(user_id=999)
        await view.cancel_button.callback(other_cancel_inter)  # type: ignore[arg-type]
        assert other_cancel_inter.response.send_message.await_args.args[0] == CALLER_ONLY_USER_CONTROL_ERROR
        assert view.is_finished() is False

        # Recoverable running guard error leaves controls enabled so the caller can retry.
        monkeypatch.setattr(
            delete_module,
            "delete_rotation_team",
            AsyncMock(side_effect=RotationError.last_slotted_team_running(team_name="ch19", alias="hene")),
        )
        guard_inter = _make_interaction(user_id=100)
        await view.confirm_button.callback(guard_inter)  # type: ignore[arg-type]
        assert view.confirm_button.disabled is False
        assert view.cancel_button.disabled is False
        assert view.is_finished() is False
        assert "last team with slots while the rotation is running" in guard_inter.followup.send.await_args.args[0]
        assert guard_inter.followup.send.await_args.kwargs["ephemeral"] is True

        # Unexpected runtime error keeps controls enabled and sends GENERIC_ERROR ephemerally.
        monkeypatch.setattr(delete_module, "delete_rotation_team", AsyncMock(side_effect=RuntimeError("db down")))
        err_inter = _make_interaction(user_id=100)
        await view.confirm_button.callback(err_inter)  # type: ignore[arg-type]
        assert view.confirm_button.disabled is False
        assert view.cancel_button.disabled is False
        assert view.is_finished() is False
        assert err_inter.followup.send.await_args.args[0] == GENERIC_ERROR

        # Retry succeeds -> disables controls, stops view, updates layout, calls on_confirmed.
        monkeypatch.setattr(delete_module, "delete_rotation_team", delete_mock)
        ok_inter = _make_interaction(user_id=100, client=bot_client)
        await view.confirm_button.callback(ok_inter)  # type: ignore[arg-type]
        delete_mock.assert_awaited_once_with(
            ctx=GuildContext(guild_id=1, guild=ok_inter.guild, bot=bot_client),
            actor=ok_inter.user,
            rotation=RotationRef.by_id(rot_id),
            team_id=team_id,
        )
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        assert view.is_finished() is True
        deleted_text = _collect_text(view.container)
        assert "Team Deleted" in deleted_text
        assert "Removed team **ch19** (2 slots) from **Henesys Map** (`hene`)." in deleted_text
        assert "\u2014" not in deleted_text
        _assert_non_pinging_edit(ok_inter.edit_original_response, view)
        on_confirmed.assert_awaited_once_with(ok_inter, delete_mock.return_value)

        # Post-resolution timeout does not overwrite the confirmed deletion message.
        await view.on_timeout()
        assert "Team Deleted" in _collect_text(view.container)
        eph_inter.edit_original_response.assert_not_awaited()
    finally:
        view.stop()

    # Cancel button flow disables controls, stops view, and edits message cleanly.
    cancel_view = TeamDeleteConfirmView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team)
    try:
        cancel_inter = _make_interaction(user_id=100)
        await cancel_view.cancel_button.callback(cancel_inter)  # type: ignore[arg-type]
        assert cancel_view.confirm_button.disabled is True
        assert cancel_view.cancel_button.disabled is True
        assert cancel_view.is_finished() is True
        cancel_text = _collect_text(cancel_view.container)
        assert "Deletion Cancelled" in cancel_text
        assert "Team **ch19** in **Henesys Map** (`hene`) was not deleted." in cancel_text
        assert "\u2014" not in cancel_text
        _assert_non_pinging_edit(cancel_inter.response.edit_message, cancel_view)
    finally:
        cancel_view.stop()


async def test_team_delete_confirm_view_unavailable_permission_loss_and_timeout_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    rot_id = uuid4()
    team_id = uuid4()
    team = make_rotation_team(id=team_id, rotation_id=rot_id, name="ch20")
    rot = make_rotation(id=rot_id, server_id=1, name="Leafre Map", alias="leaf", teams=(team,))

    # 1. Missing rotation -> terminal "Team Unavailable" layout + on_unavailable callback.
    on_rot_unavailable = AsyncMock()
    missing_rot_view = TeamDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        on_unavailable=on_rot_unavailable,
    )
    try:
        monkeypatch.setattr(
            delete_module,
            "delete_rotation_team",
            AsyncMock(side_effect=RotationError.not_found(rotation_id=str(rot_id))),
        )
        rot_inter = _make_interaction(user_id=100)
        await missing_rot_view.confirm_button.callback(rot_inter)  # type: ignore[arg-type]
        assert missing_rot_view.confirm_button.disabled is True
        assert missing_rot_view.cancel_button.disabled is True
        assert missing_rot_view.is_finished() is True
        rot_text = _collect_text(missing_rot_view.container)
        assert "Team Unavailable" in rot_text
        assert ROTATION_NO_LONGER_EXISTS_ERROR in rot_text
        _assert_non_pinging_edit(rot_inter.edit_original_response, missing_rot_view)
        on_rot_unavailable.assert_awaited_once_with(rot_inter)
    finally:
        missing_rot_view.stop()

    # 2. Missing team -> terminal "Team Unavailable" layout naming the team (not UUID) + on_unavailable.
    on_team_unavailable = AsyncMock()
    missing_team_view = TeamDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        on_unavailable=on_team_unavailable,
    )
    try:
        monkeypatch.setattr(
            delete_module,
            "delete_rotation_team",
            AsyncMock(side_effect=RotationError.team_not_found(team_name=str(team_id), alias="leaf")),
        )
        team_inter = _make_interaction(user_id=100)
        await missing_team_view.confirm_button.callback(team_inter)  # type: ignore[arg-type]
        assert missing_team_view.confirm_button.disabled is True
        assert missing_team_view.cancel_button.disabled is True
        assert missing_team_view.is_finished() is True
        team_text = _collect_text(missing_team_view.container)
        assert "Team Unavailable" in team_text
        assert "Team **ch20** no longer exists in this rotation." in team_text
        assert str(team_id) not in team_text
        _assert_non_pinging_edit(team_inter.edit_original_response, missing_team_view)
        on_team_unavailable.assert_awaited_once_with(team_inter)
    finally:
        missing_team_view.stop()

    # 3. PERMISSION_DENIED -> disables controls, stops view, updates card, and sends formatted notice.
    perm_view = TeamDeleteConfirmView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team)
    try:
        monkeypatch.setattr(
            delete_module,
            "delete_rotation_team",
            AsyncMock(
                side_effect=RotationError.permission_denied(
                    action="team_delete",
                    alias="leaf",
                    is_leaderless=False,
                )
            ),
        )
        perm_inter = _make_interaction(user_id=100)
        await perm_view.confirm_button.callback(perm_inter)  # type: ignore[arg-type]
        assert perm_view.confirm_button.disabled is True
        assert perm_view.cancel_button.disabled is True
        assert perm_view.is_finished() is True
        perm_text = _collect_text(perm_view.container)
        assert "Permission Denied" in perm_text
        assert "Only a rotation leader or a server admin can delete teams from `leaf`." in perm_text
        _assert_non_pinging_edit(perm_inter.edit_original_response, perm_view)
        assert "delete teams from `leaf`" in perm_inter.followup.send.await_args.args[0]
        assert perm_inter.followup.send.await_args.kwargs["ephemeral"] is True
    finally:
        perm_view.stop()

    # 4. AdminPermissionError fallback also locks controls and sends ADMIN_PERMISSION_ERROR.
    admin_err_view = TeamDeleteConfirmView(view_ctx=ViewContext(author_id=100), rotation=rot, team=team)
    try:
        monkeypatch.setattr(delete_module, "delete_rotation_team", AsyncMock(side_effect=AdminPermissionError()))
        adm_inter = _make_interaction(user_id=100)
        await admin_err_view.confirm_button.callback(adm_inter)  # type: ignore[arg-type]
        assert admin_err_view.confirm_button.disabled is True
        assert admin_err_view.cancel_button.disabled is True
        assert admin_err_view.is_finished() is True
        assert "Permission Denied" in _collect_text(admin_err_view.container)
        _assert_non_pinging_edit(adm_inter.edit_original_response, admin_err_view)
        assert adm_inter.followup.send.await_args.args[0] == ADMIN_PERMISSION_ERROR
    finally:
        admin_err_view.stop()

    # 5. Ephemeral timeout disables controls, marks timed out, and edits original response.
    timeout_inter = _make_interaction(user_id=100)
    timeout_view = TeamDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        is_ephemeral=True,
        interaction=timeout_inter,  # type: ignore[arg-type]
    )
    try:
        await timeout_view.on_timeout()
        assert timeout_view.confirm_button.disabled is True
        assert timeout_view.cancel_button.disabled is True
        timeout_text = _collect_text(timeout_view.container)
        assert "Deletion Timed Out" in timeout_text
        assert "Team **ch20** in **Leafre Map** (`leaf`) was not deleted." in timeout_text
        assert "\u2014" not in timeout_text
        _assert_non_pinging_edit(timeout_inter.edit_original_response, timeout_view)
    finally:
        timeout_view.stop()

    # 6. Public timeout captures interaction.message on first click and calls message.edit.
    pub_msg = SimpleNamespace(id=777, edit=AsyncMock())
    pub_view = TeamDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        is_ephemeral=False,
    )
    try:
        monkeypatch.setattr(
            delete_module,
            "delete_rotation_team",
            AsyncMock(side_effect=RotationError.last_slotted_team_running(team_name="ch20", alias="leaf")),
        )
        pub_inter = _make_interaction(user_id=100, message=pub_msg)
        await pub_view.confirm_button.callback(pub_inter)  # type: ignore[arg-type]
        await pub_view.on_timeout()
        assert pub_view.confirm_button.disabled is True
        assert pub_view.cancel_button.disabled is True
        _assert_non_pinging_edit(pub_msg.edit, pub_view)
    finally:
        pub_view.stop()

    # 7. Timeout firing while an in-flight delete hits a transient error finishes timing out once unlocked.
    busy_started = asyncio.Event()
    release_busy = asyncio.Event()

    async def _slow_guard_delete(**_kwargs: object) -> None:
        busy_started.set()
        await release_busy.wait()
        raise RotationError.last_slotted_team_running(team_name="ch20", alias="leaf")

    race_inter = _make_interaction(user_id=100)
    race_view = TeamDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        is_ephemeral=True,
        interaction=race_inter,  # type: ignore[arg-type]
    )
    try:
        monkeypatch.setattr(delete_module, "delete_rotation_team", _slow_guard_delete)
        click_inter = _make_interaction(user_id=100)
        task = asyncio.create_task(race_view.confirm_button.callback(click_inter))  # type: ignore[arg-type]
        await busy_started.wait()
        # Duplicate click while busy is ignored without issuing a second delete call.
        dup_inter = _make_interaction(user_id=100)
        await race_view.confirm_button.callback(dup_inter)  # type: ignore[arg-type]
        await race_view.on_timeout()
        # Timeout waits while the delete request is busy.
        race_inter.edit_original_response.assert_not_awaited()
        release_busy.set()
        await task
        assert race_view.confirm_button.disabled is True
        assert race_view.cancel_button.disabled is True
        assert "Deletion Timed Out" in _collect_text(race_view.container)
        _assert_non_pinging_edit(race_inter.edit_original_response, race_view)
    finally:
        race_view.stop()

    # 8. Timeout firing while an in-flight delete succeeds does not overwrite "Team Deleted".
    ok_busy_started = asyncio.Event()
    ok_release_busy = asyncio.Event()
    call_count = 0

    async def _slow_ok_delete(**_kwargs: object) -> DeleteRotationTeamOutcome:
        nonlocal call_count
        call_count += 1
        ok_busy_started.set()
        await ok_release_busy.wait()
        return DeleteRotationTeamOutcome(
            rotation=make_rotation(id=rot_id, server_id=1, name="Leafre Map", alias="leaf", teams=()),
            deleted_team=team,
            deleted_slot_count=0,
        )

    ok_race_inter = _make_interaction(user_id=100)
    ok_race_view = TeamDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        rotation=rot,
        team=team,
        is_ephemeral=True,
        interaction=ok_race_inter,  # type: ignore[arg-type]
    )
    try:
        monkeypatch.setattr(delete_module, "delete_rotation_team", _slow_ok_delete)
        ok_click_inter = _make_interaction(user_id=100)
        ok_task = asyncio.create_task(ok_race_view.confirm_button.callback(ok_click_inter))  # type: ignore[arg-type]
        await ok_busy_started.wait()
        await ok_race_view.on_timeout()
        ok_release_busy.set()
        await ok_task
        assert call_count == 1
        assert ok_race_view.is_finished() is True
        assert "Team Deleted" in _collect_text(ok_race_view.container)
        ok_race_inter.edit_original_response.assert_not_awaited()
        _assert_non_pinging_edit(ok_click_inter.edit_original_response, ok_race_view)
    finally:
        ok_race_view.stop()
