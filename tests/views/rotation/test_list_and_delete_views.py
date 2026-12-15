from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest

from data.party.constants import PartyAccess
from data.rotation.constants import RotationStatus
from data.rotation.types import RotationListEntry, RotationListPage
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError
from services.rotation.types import DeleteRotationResult, RotationListViewData
from tests.factories import make_party_member, make_rotation
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from views import common as common_views
from views.common import CALLER_ONLY_CONTROL_ERROR, CALLER_ONLY_USER_CONTROL_ERROR, ViewContext
from views.rotation import delete_view as delete_module
from views.rotation import list_view as list_module
from views.rotation.delete_view import RotationDeleteConfirmView
from views.rotation.formatting.common import ROTATION_NO_LONGER_EXISTS_ERROR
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
        client=SimpleNamespace(get_user=MagicMock(return_value=None)),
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
