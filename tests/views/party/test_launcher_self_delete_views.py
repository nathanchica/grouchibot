from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest

from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party
from services.context import GuildContext
from services.party.errors import PartyError
from services.party.types import (
    AddPartyMembersOutcome,
    CreatePartyResult,
    DeletePartyResult,
    EditPartyResult,
    JoinPartyResult,
    PartyDeleteContext,
    PartyRef,
    PartySelfInfoResult,
    UpdatePartySelfResult,
)
from tests.factories import make_party, make_party_member
from utils.interactions import DeferredNoticeMode
from views import common as common_views
from views.common import ViewContext
from views.party import delete_view as delete_module
from views.party import launcher_view as launcher_module
from views.party import modals as modals_module
from views.party.delete_view import PartyDeleteConfirmView
from views.party.formatting import PARTY_NO_LONGER_EXISTS_ERROR
from views.party.info_view import PartyInfoView
from views.party.launcher_view import PartyLauncherView
from views.party.modals import AddPartyMembersModal, CreatePartyModal, EditPartyModal, JoinPartyModal, PartySelfModal
from views.party.self_view import PartySelfView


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
    user = SimpleNamespace(
        id=user_id,
        display_name="Alice",
        display_avatar=SimpleNamespace(url=f"https://cdn.example/{user_id}.png"),
    )
    is_done = MagicMock(return_value=False)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    response = SimpleNamespace(
        is_done=is_done,
        defer=AsyncMock(side_effect=_defer),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        send_modal=AsyncMock(),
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
    if deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING:
        await interaction.response.defer(ephemeral=True, thinking=True)  # type: ignore[attr-defined]
    elif deferred_mode is DeferredNoticeMode.PUBLIC_THINKING:
        await interaction.response.defer(thinking=True)  # type: ignore[attr-defined]
    elif deferred_mode is DeferredNoticeMode.MESSAGE_UPDATE:
        await interaction.response.defer()  # type: ignore[attr-defined]
    return True


def _collect_action_buttons(container: discord.ui.Container) -> list[discord.ui.Button]:
    buttons: list[discord.ui.Button] = []
    for child in container.children:
        if isinstance(child, discord.ui.ActionRow):
            for btn in child.children:
                if isinstance(btn, discord.ui.Button):
                    buttons.append(btn)
    return buttons


def _assert_non_pinging_view_edit(mock_edit: AsyncMock, expected_view: object) -> None:
    mock_edit.assert_awaited_once()
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["view"] is expected_view
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


def _make_party(*, alias: str = "zak", is_temp: bool = False) -> Party:
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 5, 1, 13, 0, tzinfo=UTC) if is_temp else None
    mtype = PartyMembershipType.TEMPORARY if is_temp else PartyMembershipType.PERMANENT
    member = make_party_member(user_id=100, membership_type=mtype, joined_at=now, expires_at=expires, bio="Bishop")
    return make_party(
        id=uuid4(),
        server_id=1,
        name="Zakum Run",
        alias=alias,
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description="Bring potions",
        leader_ids=() if is_temp else (100,),
        members=(member,),
        created_by=100,
        created_at=now,
        updated_at=now,
    )


def _copy_party(party: Party, **updates: Any) -> Party:
    members = updates.pop(
        "members",
        [
            make_party_member(
                user_id=m.user_id,
                membership_type=m.membership_type,
                bio=m.bio,
                joined_at=m.joined_at,
                expires_at=m.expires_at,
            )
            for m in party.members
        ],
    )
    has_id_override = "id" in updates
    party_id = updates.pop("id", party.id)
    copied = make_party(
        id=uuid4() if party_id is None else party_id,
        server_id=updates.pop("server_id", party.server_id),
        name=updates.pop("name", party.name),
        alias=updates.pop("alias", party.alias),
        category=updates.pop("category", party.category),
        access=updates.pop("access", party.access),
        description=updates.pop("description", party.description),
        role_id=updates.pop("role_id", party.role_id),
        created_by=updates.pop("created_by", party.created_by),
        leader_ids=updates.pop("leader_ids", party.leader_ids),
        members=members,
        created_at=updates.pop("created_at", party.created_at),
        updated_at=updates.pop("updated_at", party.updated_at),
    )
    if has_id_override and party_id is None:
        copied.id = None  # type: ignore[assignment]
    return copied


async def test_party_create_launcher_opens_fresh_modals_and_transforms_into_info_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view = PartyLauncherView.for_create(view_ctx=ViewContext(author_id=100, embed_color=0xABCDEF))
    assert _collect_text(view.container).startswith("## Create a Party\n")

    # Non-caller blocked.
    monkeypatch.setattr(launcher_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied = _make_interaction(user_id=999)
    await view.primary_button.callback(denied)  # type: ignore[arg-type]
    denied.response.send_modal.assert_not_awaited()

    # Each click instantiates a fresh CreatePartyModal.
    monkeypatch.setattr(launcher_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    ix1 = _make_interaction()
    ix2 = _make_interaction()
    await view.primary_button.callback(ix1)  # type: ignore[arg-type]
    await view.primary_button.callback(ix2)  # type: ignore[arg-type]
    modal1 = ix1.response.send_modal.call_args.args[0]
    modal2 = ix2.response.send_modal.call_args.args[0]
    assert isinstance(modal1, CreatePartyModal)
    assert isinstance(modal2, CreatePartyModal)
    assert modal1 is not modal2
    assert modal1.response_mode == "update_message"

    # Submitting with a real modal_submit-shaped interaction (message=None) edits the launcher card in-place.
    party = _make_party()
    msg = SimpleNamespace(id=555, edit=AsyncMock())
    view.message = msg  # type: ignore[assignment]
    modal1.name_input._value = party.name
    modal1.alias_input._value = party.alias
    modal1.category_select._values = [PartyCategory.BOSS.value]
    modal1.access_radio._value = PartyAccess.PUBLIC.value
    modal1.description_input._value = party.description or ""
    submit_modal_ix = _make_interaction(message=None)
    submit_modal_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: submit_modal_ix.response.is_done.configure_mock(return_value=True)
    )

    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        AsyncMock(return_value=CreatePartyResult(party=party)),
    )
    await modal1.on_submit(submit_modal_ix)  # type: ignore[arg-type]
    submit_modal_ix.response.defer.assert_awaited_once_with()
    submit_modal_ix.edit_original_response.assert_awaited_once()
    edited_view = submit_modal_ix.edit_original_response.call_args.kwargs["view"]
    assert isinstance(edited_view, PartyInfoView)
    assert edited_view.message is msg
    edited_view.stop()

    # Submitting transforms launcher message in-place into a live PartyInfoView card.
    party = _make_party()
    msg = SimpleNamespace(id=555, edit=AsyncMock())
    submit_ix = _make_interaction(message=msg)
    await view.handle_create_submitted(submit_ix, CreatePartyResult(party=party))  # type: ignore[arg-type]

    assert view.is_finished() is True
    submit_ix.response.edit_message.assert_awaited_once()
    transformed_view = submit_ix.response.edit_message.call_args.kwargs["view"]
    assert isinstance(transformed_view, PartyInfoView)
    assert transformed_view.party_id == party.id
    assert transformed_view.message is msg
    assert "## [zak] Zakum Run" in _collect_text(transformed_view.container)
    submit_ix.followup.send.assert_not_awaited()

    # Role creation warning triggers an ephemeral notice after transforming the card.
    warn_launcher = PartyLauncherView.for_create(view_ctx=ViewContext(author_id=100, embed_color=0xABCDEF))
    warn_ix = _make_interaction(message=msg)
    warn_ix.response.is_done = MagicMock(return_value=True)
    await warn_launcher.handle_create_submitted(
        warn_ix,  # type: ignore[arg-type]
        CreatePartyResult(party=party, role_warnings=("role_create_missing_permissions",)),
    )
    warn_ix.followup.send.assert_awaited_once()
    assert "Manage Roles" in warn_ix.followup.send.call_args.args[0]
    assert warn_ix.followup.send.call_args.kwargs["ephemeral"] is True


async def test_party_edit_and_join_launchers_handle_permissions_missing_cancel_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party()

    with pytest.raises(ValueError, match="Unsupported party launcher mode"):
        PartyLauncherView(view_ctx=ViewContext(author_id=100), mode="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="party with id is required"):
        PartyLauncherView(view_ctx=ViewContext(author_id=100), mode="edit", party=None)

    monkeypatch.setattr(launcher_module, "authorize_caller_interaction", AsyncMock(return_value=True))

    # Edit launcher mounts [Edit Party, Delete, Cancel] and opens EditPartyModal directly with 0 DB calls.
    edit_launcher = PartyLauncherView.for_edit(view_ctx=ViewContext(author_id=100), party=party)
    assert _collect_text(edit_launcher.container).startswith("## [zak] Edit Zakum Run\n")
    assert "or **Delete** to remove it." in _collect_text(edit_launcher.container)
    assert edit_launcher.delete_button is not None
    assert [btn.label for btn in _collect_action_buttons(edit_launcher.container)] == [
        "Edit Party",
        "Delete",
        "Cancel",
    ]
    open_edit_ix = _make_interaction()
    await edit_launcher.primary_button.callback(open_edit_ix)  # type: ignore[arg-type]
    opened_edit_modal = open_edit_ix.response.send_modal.call_args.args[0]
    assert isinstance(opened_edit_modal, EditPartyModal)
    assert opened_edit_modal.party_id == party.id
    assert opened_edit_modal.on_party_deleted == edit_launcher.handle_party_missing

    renamed = _copy_party(party, alias="zkm")
    edit_submit_ix = _make_interaction()
    await edit_launcher.handle_edit_submitted(
        edit_submit_ix,  # type: ignore[arg-type]
        EditPartyResult(previous=party, party=renamed),
    )
    assert edit_launcher.is_finished() is True
    assert edit_launcher.delete_button.disabled is True
    assert "Party Updated" in _collect_text(edit_launcher.container)
    assert "(renamed from `zak`)" in _collect_text(edit_launcher.container)

    # Ephemeral edit launcher (used by /party edit) hides Delete, fires on_edit_submitted, and edits via interaction.
    ephemeral_parent_ix = _make_interaction()
    on_edit_submitted = AsyncMock()
    eph_edit_launcher = PartyLauncherView.for_edit(
        view_ctx=ViewContext(author_id=100),
        party=party,
        is_ephemeral=True,
        interaction=ephemeral_parent_ix,  # type: ignore[arg-type]
        show_delete_button=False,
        on_edit_submitted=on_edit_submitted,
    )
    assert eph_edit_launcher.delete_button is None
    assert [btn.label for btn in _collect_action_buttons(eph_edit_launcher.container)] == ["Edit Party", "Cancel"]
    assert "**Delete**" not in _collect_text(eph_edit_launcher.container)
    eph_submit_ix = _make_interaction()
    eph_result = EditPartyResult(previous=party, party=renamed)
    await eph_edit_launcher.handle_edit_submitted(eph_submit_ix, eph_result)  # type: ignore[arg-type]
    _assert_non_pinging_view_edit(eph_submit_ix.response.edit_message, eph_edit_launcher)
    on_edit_submitted.assert_awaited_once_with(eph_submit_ix, eph_result)

    eph_timeout_launcher = PartyLauncherView.for_edit(
        view_ctx=ViewContext(author_id=100),
        party=party,
        is_ephemeral=True,
        interaction=ephemeral_parent_ix,  # type: ignore[arg-type]
        show_delete_button=False,
    )
    eph_timeout_launcher.message = SimpleNamespace(id=668, edit=AsyncMock())  # type: ignore[assignment]
    await eph_timeout_launcher.on_timeout()
    eph_timeout_launcher.message.edit.assert_not_awaited()
    _assert_non_pinging_view_edit(ephemeral_parent_ix.edit_original_response, eph_timeout_launcher)

    # Delete button on edit launcher is caller-only and opens ephemeral PartyDeleteConfirmView.
    delete_msg = SimpleNamespace(id=666, edit=AsyncMock())
    delete_edit_launcher = PartyLauncherView.for_edit(view_ctx=ViewContext(author_id=100), party=party)
    assert delete_edit_launcher.delete_button is not None
    monkeypatch.setattr(launcher_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    prep_del_mock = AsyncMock()
    monkeypatch.setattr(launcher_module, "prepare_party_delete", prep_del_mock)
    await delete_edit_launcher.delete_button.callback(_make_interaction(user_id=999, message=delete_msg))  # type: ignore[arg-type]
    prep_del_mock.assert_not_awaited()

    monkeypatch.setattr(
        launcher_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok)
    )
    monkeypatch.setattr(
        launcher_module,
        "prepare_party_delete",
        AsyncMock(return_value=PartyDeleteContext(party=party)),
    )
    del_ix = _make_interaction(user_id=100, message=delete_msg)
    await delete_edit_launcher.delete_button.callback(del_ix)  # type: ignore[arg-type]
    del_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    del_ix.edit_original_response.assert_awaited_once()
    confirm_view = del_ix.edit_original_response.call_args.kwargs["view"]
    assert isinstance(confirm_view, PartyDeleteConfirmView)

    # Delete launcher surfaces PARTY_NOT_FOUND by editing the deferred ephemeral response & disabling launcher.
    gone_del_msg = SimpleNamespace(id=667, edit=AsyncMock())
    gone_del_launcher = PartyLauncherView.for_edit(view_ctx=ViewContext(author_id=100), party=party)
    monkeypatch.setattr(
        launcher_module,
        "prepare_party_delete",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(party.id))),
    )
    gone_del_ix = _make_interaction(user_id=100, message=gone_del_msg)
    await gone_del_launcher.delete_button.callback(gone_del_ix)  # type: ignore[arg-type]
    assert gone_del_ix.edit_original_response.call_args.kwargs["content"] == PARTY_NO_LONGER_EXISTS_ERROR
    _assert_non_pinging_view_edit(gone_del_msg.edit, gone_del_launcher)

    await delete_edit_launcher.handle_party_deleted(
        del_ix,  # type: ignore[arg-type]
        DeletePartyResult(party=party, role_warnings=("role_delete_failed",)),
    )
    assert delete_edit_launcher.is_finished() is True
    assert all(btn.disabled for btn in _collect_action_buttons(delete_edit_launcher.container))
    assert "Party Deleted" in _collect_text(delete_edit_launcher.container)
    assert "Could not delete the party role" in _collect_text(delete_edit_launcher.container)
    _assert_non_pinging_view_edit(delete_msg.edit, delete_edit_launcher)

    # Join launcher: direct modal open (0 DB calls), join submit, cancel, handle_party_missing, and timeout.
    join_launcher = PartyLauncherView.for_join(view_ctx=ViewContext(author_id=200), party=party)
    assert _collect_text(join_launcher.container).startswith("## [zak] Join Zakum Run\n")

    escaped_party = _copy_party(party, alias="__mcu__", name="MCU *Watchparty* [1]")
    assert _collect_text(
        PartyLauncherView.for_edit(view_ctx=ViewContext(author_id=100), party=escaped_party).container
    ).startswith("## [\\_\\_mcu\\_\\_] Edit MCU \\*Watchparty\\* \\[1\\]\n")
    assert _collect_text(
        PartyLauncherView.for_join(view_ctx=ViewContext(author_id=100), party=escaped_party).container
    ).startswith("## [\\_\\_mcu\\_\\_] Join MCU \\*Watchparty\\* \\[1\\]\n")
    open_join_ix = _make_interaction(user_id=200)
    await join_launcher.primary_button.callback(open_join_ix)  # type: ignore[arg-type]
    opened_join_modal = open_join_ix.response.send_modal.call_args.args[0]
    assert isinstance(opened_join_modal, JoinPartyModal)
    assert opened_join_modal.party_id == party.id
    assert opened_join_modal.on_party_deleted == join_launcher.handle_party_missing

    joined_member = make_party_member(user_id=200, joined_at=party.created_at)
    await join_launcher.handle_join_submitted(
        _make_interaction(user_id=200),  # type: ignore[arg-type]
        JoinPartyResult(party=party, member=joined_member),
    )
    assert join_launcher.delete_button is None
    assert "Joined Party" in _collect_text(join_launcher.container)

    # Cancel button & external party deletion (non-ephemeral & ephemeral) & timeout.
    cancel_launcher = PartyLauncherView.for_create(view_ctx=ViewContext(author_id=100))
    cancel_ix = _make_interaction()
    await cancel_launcher.cancel_button.callback(cancel_ix)  # type: ignore[arg-type]
    assert cancel_launcher.is_finished() is True
    assert "Creation Cancelled" in _collect_text(cancel_launcher.container)

    missing_msg = SimpleNamespace(id=777, edit=AsyncMock())
    missing_launcher = PartyLauncherView.for_join(view_ctx=ViewContext(author_id=200), party=party)
    missing_ix = _make_interaction(user_id=200, message=missing_msg)
    await missing_launcher.handle_party_missing(missing_ix)  # type: ignore[arg-type]
    missing_ix.response.send_message.assert_awaited_once_with(PARTY_NO_LONGER_EXISTS_ERROR, ephemeral=True)
    _assert_non_pinging_view_edit(missing_msg.edit, missing_launcher)
    assert missing_launcher.primary_button.disabled is True

    eph_missing_parent_ix = _make_interaction(user_id=100)
    eph_missing_launcher = PartyLauncherView.for_edit(
        view_ctx=ViewContext(author_id=100),
        party=party,
        is_ephemeral=True,
        interaction=eph_missing_parent_ix,  # type: ignore[arg-type]
        show_delete_button=False,
    )
    eph_missing_click_ix = _make_interaction(user_id=100)
    await eph_missing_launcher.handle_party_missing(eph_missing_click_ix)  # type: ignore[arg-type]
    eph_missing_click_ix.response.send_message.assert_awaited_once_with(PARTY_NO_LONGER_EXISTS_ERROR, ephemeral=True)
    _assert_non_pinging_view_edit(eph_missing_parent_ix.edit_original_response, eph_missing_launcher)
    assert eph_missing_launcher.primary_button.disabled is True

    timeout_msg = SimpleNamespace(id=888, edit=AsyncMock())
    timeout_launcher = PartyLauncherView.for_create(view_ctx=ViewContext(author_id=100))
    timeout_launcher.message = timeout_msg  # type: ignore[assignment]
    await timeout_launcher.on_timeout()
    _assert_non_pinging_view_edit(timeout_msg.edit, timeout_launcher)


async def test_party_add_launcher_opens_fresh_modals_updates_in_place_and_handles_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party()
    with pytest.raises(ValueError, match="party with id is required"):
        PartyLauncherView(view_ctx=ViewContext(author_id=100), mode="add", party=None)

    add_launcher = PartyLauncherView.for_add(view_ctx=ViewContext(author_id=100), party=party)
    assert _collect_text(add_launcher.container).startswith("## [zak] Add members to Zakum Run\n")
    assert add_launcher.delete_button is None
    assert [btn.label for btn in _collect_action_buttons(add_launcher.container)] == ["Add members", "Cancel"]

    escaped_party = _copy_party(party, alias="__mcu__", name="MCU *Watchparty* [1]")
    assert _collect_text(
        PartyLauncherView.for_add(view_ctx=ViewContext(author_id=100), party=escaped_party).container
    ).startswith("## [\\_\\_mcu\\_\\_] Add members to MCU \\*Watchparty\\* \\[1\\]\n")

    # Non-caller blocked.
    monkeypatch.setattr(launcher_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied = _make_interaction(user_id=999)
    await add_launcher.primary_button.callback(denied)  # type: ignore[arg-type]
    denied.response.send_modal.assert_not_awaited()

    # Each click instantiates a fresh AddPartyMembersModal directly with 0 DB calls.
    monkeypatch.setattr(launcher_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    ix1 = _make_interaction()
    ix2 = _make_interaction()
    await add_launcher.primary_button.callback(ix1)  # type: ignore[arg-type]
    await add_launcher.primary_button.callback(ix2)  # type: ignore[arg-type]
    m1 = ix1.response.send_modal.call_args.args[0]
    m2 = ix2.response.send_modal.call_args.args[0]
    assert isinstance(m1, AddPartyMembersModal)
    assert isinstance(m2, AddPartyMembersModal)
    assert m1 is not m2
    assert m1.party_id == party.id
    assert m1.on_party_deleted == add_launcher.handle_party_missing

    # Submitting updates launcher card in-place (added vs all-skipped).
    expires = datetime(2026, 5, 1, 13, 0, tzinfo=UTC)
    await add_launcher.handle_add_submitted(
        _make_interaction(),  # type: ignore[arg-type]
        AddPartyMembersOutcome(
            party=party,
            added_user_ids=(200,),
            skipped_user_ids=(),
            membership_type=PartyMembershipType.TEMPORARY,
            expires_at=expires,
        ),
    )
    assert add_launcher.is_finished() is True
    assert add_launcher.primary_button.disabled is True
    assert add_launcher.cancel_button.disabled is True
    rendered = _collect_text(add_launcher.container)
    assert rendered.startswith("## Members Added\n")
    assert "as temporary member(s)" in rendered

    skipped_launcher = PartyLauncherView.for_add(view_ctx=ViewContext(author_id=100), party=party)
    await skipped_launcher.handle_add_submitted(
        _make_interaction(),  # type: ignore[arg-type]
        AddPartyMembersOutcome(party=party, added_user_ids=(), skipped_user_ids=(100,)),
    )
    assert _collect_text(skipped_launcher.container).startswith("## No Members Added\n")

    # Cancel button and external deletion.
    cancel_launcher = PartyLauncherView.for_add(view_ctx=ViewContext(author_id=100), party=party)
    await cancel_launcher.cancel_button.callback(_make_interaction())  # type: ignore[arg-type]
    assert cancel_launcher.is_finished() is True
    assert "Add Cancelled" in _collect_text(cancel_launcher.container)

    missing_msg = SimpleNamespace(id=778, edit=AsyncMock())
    missing_launcher = PartyLauncherView.for_add(view_ctx=ViewContext(author_id=100), party=party)
    missing_ix = _make_interaction(message=missing_msg)
    await missing_launcher.handle_party_missing(missing_ix)  # type: ignore[arg-type]
    missing_ix.response.send_message.assert_awaited_once_with(PARTY_NO_LONGER_EXISTS_ERROR, ephemeral=True)
    _assert_non_pinging_view_edit(missing_msg.edit, missing_launcher)


async def test_party_self_view_opens_modal_refreshes_and_handles_missing_and_ephemeral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temp_party = _make_party(is_temp=True)
    self_info = PartySelfInfoResult(party=temp_party, member=temp_party.members[0], is_leader=False)

    with pytest.raises(ValueError, match=r"party\.id is required"):
        PartySelfView(
            view_ctx=ViewContext(author_id=100),
            self_info=PartySelfInfoResult(
                party=_copy_party(temp_party, id=None),
                member=temp_party.members[0],
                is_leader=False,
            ),
        )

    user = SimpleNamespace(
        id=100,
        display_name="Alice",
        display_avatar=SimpleNamespace(url="https://cdn.example/100.png"),
    )
    view = PartySelfView(
        view_ctx=ViewContext(author_id=100),
        self_info=self_info,
        user=user,  # type: ignore[arg-type]
        is_ephemeral=True,
    )
    assert view.passport_section is not None
    assert view.thumbnail is not None
    assert view.thumbnail.media.url == "https://cdn.example/100.png"
    initial_rendered = _collect_text(view.container)
    assert initial_rendered.startswith("## [zak] Zakum Run\n")
    assert f"### [Alice](https://discord.com/users/100){'\u2003' * 13}\u200b" in initial_rendered
    assert view.content_length() < 4000

    # Fallback without user omits Thumbnail/Section and uses User <id> masked link.
    no_user_view = PartySelfView(view_ctx=ViewContext(author_id=100), self_info=self_info, is_ephemeral=True)
    assert no_user_view.passport_section is None
    assert no_user_view.thumbnail is None
    assert "### [User 100](https://discord.com/users/100)" in _collect_text(no_user_view.container)

    monkeypatch.setattr(launcher_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    from views.party import self_view as self_module

    monkeypatch.setattr(self_module, "authorize_caller_interaction", AsyncMock(return_value=True))

    on_updated = AsyncMock()
    view.on_updated = on_updated

    click_ix = _make_interaction()
    await view.edit_button.callback(click_ix)  # type: ignore[arg-type]
    sent_modal = click_ix.response.send_modal.call_args.args[0]
    assert isinstance(sent_modal, PartySelfModal)
    assert sent_modal.is_temporary is True
    assert sent_modal.on_not_member == view.handle_not_member
    assert sent_modal.on_party_deleted == view.handle_party_missing

    upgraded_member = make_party_member(user_id=100, joined_at=temp_party.created_at, bio="Arch Mage")
    upgraded_party = _copy_party(temp_party, members=(upgraded_member,))
    submit_result = UpdatePartySelfResult(
        party=upgraded_party,
        member=upgraded_member,
        upgraded=True,
        bio_changed=True,
        changed=True,
        role_warnings=("role_assign_failed",),
    )
    submit_ix = _make_interaction()
    submit_ix.response.edit_message = AsyncMock(
        side_effect=lambda **_k: submit_ix.response.is_done.configure_mock(return_value=True)
    )
    await view.handle_modal_submitted(
        submit_ix,  # type: ignore[arg-type]
        submit_result,
    )
    _assert_non_pinging_view_edit(submit_ix.response.edit_message, view)
    submit_ix.followup.send.assert_awaited_once()
    assert "Could not assign the party role" in submit_ix.followup.send.call_args.args[0]
    assert submit_ix.followup.send.call_args.kwargs["ephemeral"] is True
    on_updated.assert_awaited_once_with(submit_ix, submit_result)
    rendered = _collect_text(view.container)
    assert rendered.startswith("## [zak] Zakum Run\nUpgraded your membership to **Permanent** and updated your bio.\n")
    assert "### [Alice](https://discord.com/users/100)" in rendered
    assert view.passport_section is not None
    assert view.thumbnail is not None
    assert view.thumbnail.media.url == "https://cdn.example/100.png"
    assert "Arch Mage" in rendered

    # Ephemeral view without retained interaction skips message.edit on timeout.
    view.message = SimpleNamespace(id=123, edit=AsyncMock())  # type: ignore[assignment]
    await view.on_timeout()
    view.message.edit.assert_not_awaited()

    # Ephemeral view with retained interaction edits original response on timeout,
    # missing-membership, and missing-party terminal states (ignoring Discord NotFound/HTTP errors).
    eph_card_ix = _make_interaction()
    eph_timeout_view = PartySelfView(
        view_ctx=ViewContext(author_id=100),
        self_info=self_info,
        is_ephemeral=True,
        interaction=eph_card_ix,  # type: ignore[arg-type]
    )
    eph_timeout_view.message = SimpleNamespace(id=125, edit=AsyncMock())  # type: ignore[assignment]
    await eph_timeout_view.on_timeout()
    assert eph_timeout_view.edit_button.disabled is True
    eph_timeout_view.message.edit.assert_not_awaited()
    _assert_non_pinging_view_edit(eph_card_ix.edit_original_response, eph_timeout_view)

    not_member_card_ix = _make_interaction()
    eph_not_member_view = PartySelfView(
        view_ctx=ViewContext(author_id=100),
        self_info=self_info,
        is_ephemeral=True,
        interaction=not_member_card_ix,  # type: ignore[arg-type]
    )
    not_member_click_ix = _make_interaction()
    await eph_not_member_view.handle_not_member(
        not_member_click_ix,  # type: ignore[arg-type]
        PartyError.not_member(alias="zak", user_id="100", action="self"),
    )
    assert eph_not_member_view.is_finished() is True
    assert eph_not_member_view.edit_button.disabled is True
    assert "You are not a member of `zak`" in _collect_text(eph_not_member_view.container)
    not_member_click_ix.response.send_message.assert_awaited_once()
    assert not_member_click_ix.response.send_message.call_args.kwargs["ephemeral"] is True
    _assert_non_pinging_view_edit(not_member_card_ix.edit_original_response, eph_not_member_view)

    missing_card_ix = _make_interaction()
    eph_missing_view = PartySelfView(
        view_ctx=ViewContext(author_id=100),
        self_info=self_info,
        is_ephemeral=True,
        interaction=missing_card_ix,  # type: ignore[arg-type]
    )
    missing_click_ix = _make_interaction()
    await eph_missing_view.handle_party_missing(missing_click_ix)  # type: ignore[arg-type]
    assert eph_missing_view.is_finished() is True
    assert eph_missing_view.edit_button.disabled is True
    assert PARTY_NO_LONGER_EXISTS_ERROR in _collect_text(eph_missing_view.container)
    missing_click_ix.response.send_message.assert_awaited_once_with(PARTY_NO_LONGER_EXISTS_ERROR, ephemeral=True)
    _assert_non_pinging_view_edit(missing_card_ix.edit_original_response, eph_missing_view)

    gone_card_ix = _make_interaction()
    gone_card_ix.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    eph_modal_missing_view = PartySelfView(
        view_ctx=ViewContext(author_id=100),
        self_info=self_info,
        is_ephemeral=True,
        interaction=gone_card_ix,  # type: ignore[arg-type]
    )
    modal_missing_ix = _make_interaction()
    await eph_modal_missing_view.handle_party_missing(modal_missing_ix)  # type: ignore[arg-type]
    assert eph_modal_missing_view.is_finished() is True
    assert eph_modal_missing_view.edit_button.disabled is True
    modal_missing_ix.response.send_message.assert_awaited_once_with(PARTY_NO_LONGER_EXISTS_ERROR, ephemeral=True)
    _assert_non_pinging_view_edit(gone_card_ix.edit_original_response, eph_modal_missing_view)

    # Non-ephemeral view handles NOT_MEMBER and PARTY_NOT_FOUND via pub_msg.edit.
    pub_msg = SimpleNamespace(id=124, edit=AsyncMock())
    pub_view = PartySelfView(view_ctx=ViewContext(author_id=100), self_info=self_info, is_ephemeral=False)
    pub_view.message = pub_msg  # type: ignore[assignment]
    not_member_ix = _make_interaction(message=pub_msg)
    await pub_view.handle_not_member(
        not_member_ix,  # type: ignore[arg-type]
        PartyError.not_member(alias="zak", user_id="100", action="self"),
    )
    assert pub_view.edit_button.disabled is True
    _assert_non_pinging_view_edit(pub_msg.edit, pub_view)


async def test_party_delete_confirm_view_confirms_cancels_and_handles_missing_party(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party()

    with pytest.raises(ValueError, match=r"party\.id is required"):
        PartyDeleteConfirmView(view_ctx=ViewContext(author_id=100), party=_copy_party(party, id=None))

    monkeypatch.setattr(delete_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(delete_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    on_confirmed = AsyncMock()
    view = PartyDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        party=party,
        on_confirmed=on_confirmed,
    )
    delete_result = DeletePartyResult(party=party, role_warnings=("role_delete_missing_permissions",))
    delete_mock = AsyncMock(return_value=delete_result)
    monkeypatch.setattr(delete_module, "delete_server_party", delete_mock)

    confirm_ix = _make_interaction()
    await view.confirm_button.callback(confirm_ix)  # type: ignore[arg-type]
    delete_mock.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=confirm_ix.guild, bot=confirm_ix.client),
        actor=confirm_ix.user,
        party=PartyRef.by_id(party.id),
    )
    assert view.is_finished() is True
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert "Manage Roles" in _collect_text(view.container)
    _assert_non_pinging_view_edit(confirm_ix.edit_original_response, view)
    on_confirmed.assert_awaited_once_with(confirm_ix, delete_result)

    # Cancel button flow.
    cancel_view = PartyDeleteConfirmView(view_ctx=ViewContext(author_id=100), party=party)
    cancel_ix = _make_interaction()
    await cancel_view.cancel_button.callback(cancel_ix)  # type: ignore[arg-type]
    assert cancel_view.is_finished() is True
    assert "Deletion Cancelled" in _collect_text(cancel_view.container)

    # Party already deleted externally fires on_party_missing.
    on_missing = AsyncMock()
    missing_view = PartyDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        party=party,
        is_ephemeral=True,
        on_party_missing=on_missing,
    )
    monkeypatch.setattr(
        delete_module,
        "delete_server_party",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(party.id))),
    )
    missing_ix = _make_interaction()
    await missing_view.confirm_button.callback(missing_ix)  # type: ignore[arg-type]
    on_missing.assert_awaited_once_with(missing_ix)

    # Ephemeral delete confirmation edits retained interaction original response on timeout.
    prompt_ix = _make_interaction()
    eph_timeout_view = PartyDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        party=party,
        is_ephemeral=True,
        interaction=prompt_ix,  # type: ignore[arg-type]
    )
    eph_timeout_view.message = SimpleNamespace(id=301, edit=AsyncMock())  # type: ignore[assignment]
    await eph_timeout_view.on_timeout()
    assert eph_timeout_view.confirm_button.disabled is True
    assert eph_timeout_view.cancel_button.disabled is True
    assert "Deletion Timed Out" in _collect_text(eph_timeout_view.container)
    eph_timeout_view.message.edit.assert_not_awaited()
    _assert_non_pinging_view_edit(prompt_ix.edit_original_response, eph_timeout_view)

    # Ephemeral delete confirmation tolerates Discord NotFound/HTTP errors and missing interaction.
    gone_prompt_ix = _make_interaction()
    gone_prompt_ix.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    gone_eph_view = PartyDeleteConfirmView(
        view_ctx=ViewContext(author_id=100),
        party=party,
        is_ephemeral=True,
        interaction=gone_prompt_ix,  # type: ignore[arg-type]
    )
    await gone_eph_view.on_timeout()
    _assert_non_pinging_view_edit(gone_prompt_ix.edit_original_response, gone_eph_view)

    no_ix_eph_view = PartyDeleteConfirmView(view_ctx=ViewContext(author_id=100), party=party, is_ephemeral=True)
    no_ix_eph_view.message = SimpleNamespace(id=302, edit=AsyncMock())  # type: ignore[assignment]
    await no_ix_eph_view.on_timeout()
    no_ix_eph_view.message.edit.assert_not_awaited()

    # Non-ephemeral delete confirmation edits message on timeout.
    pub_del_msg = SimpleNamespace(id=303, edit=AsyncMock())
    pub_del_view = PartyDeleteConfirmView(view_ctx=ViewContext(author_id=100), party=party, is_ephemeral=False)
    pub_del_view.message = pub_del_msg  # type: ignore[assignment]
    await pub_del_view.on_timeout()
    _assert_non_pinging_view_edit(pub_del_msg.edit, pub_del_view)
