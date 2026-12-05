from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from bson import ObjectId

from db.constants import PartyAccess, PartyCategory, PartyMembershipType
from db.errors import DatabaseUnavailableError
from db.models import Party, PartyMember
from db.parties import PartyListEntry, PartyListPage, PartyMembersPage
from services.party.actions import (
    DeletePartyResult,
    EditPartyResult,
    LeavePartyResult,
    PartyDeleteContext,
    PartyEditContext,
    PartyInfoViewData,
    PartyJoinContext,
    PartyListViewData,
    PartySelfInfoResult,
)
from services.party.errors import (
    AlreadyPartyMemberError,
    PartyNotFoundError,
    PartyPermissionError,
)
from utils.constants import GENERIC_ERROR
from views import common as common_views
from views.common import format_timeout_notice
from views.party import info_view as info_module
from views.party import list_view as list_module
from views.party import modals as modals_module
from views.party.delete_view import PartyDeleteConfirmView
from views.party.formatting import (
    PARTY_NO_LONGER_EXISTS_ERROR,
    PRIVATE_EMPTY_PARTY_NOTICE,
)
from views.party.info_view import PartyInfoView, build_initial_party_members_page
from views.party.list_view import PartyListView
from views.party.modals import EditPartyModal, JoinPartyModal, PartySelfModal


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
    response = SimpleNamespace(
        is_done=MagicMock(return_value=False),
        defer=AsyncMock(),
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


def _make_party(*, alias: str = "zak", access: PartyAccess = PartyAccess.PUBLIC) -> Party:
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member = PartyMember(user_id="100", joined_at=now, bio="Bishop Lv 265")
    return Party(
        _id=ObjectId(),
        server_id="1",
        name="Zakum Run",
        alias=alias,
        category=PartyCategory.BOSS,
        access=access,
        description="Bring all-cure potions",
        host_id="100",
        members=[member],
        created_by="100",
        created_at=now,
        updated_at=now,
    )


def test_worst_case_25_row_party_info_and_list_views_stay_strictly_under_4000_chars() -> None:
    db = MagicMock()
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = now + timedelta(days=365 * 5)

    # Worst-case PartyInfoView: page 40/40 (1000 members), 50-char all-"*" party name & description,
    # 30-char all-"*" host & member display names, and 25 temporary members each with a 50-char all-"*" bio!
    members = tuple(
        PartyMember(
            user_id=str(100_000_000_000_000_000 + idx),
            membership_type=PartyMembershipType.TEMPORARY,
            joined_at=now + timedelta(seconds=idx),
            expires_at=expires,
            bio="*" * 50,
        )
        for idx in range(25)
    )
    display_names = {member.user_id: "*" * 30 for member in members}
    worst_info_page = PartyMembersPage(
        party_id=ObjectId(),
        server_id="1",
        name="*" * 50,
        alias="aaaaaaaa",
        category=PartyCategory.TRAINING,
        access=PartyAccess.PRIVATE,
        description="*" * 50,
        host_id=members[0].user_id,
        members=members,
        page=39,
        page_size=25,
        total_count=1000,
        total_pages=40,
    )
    info_view = PartyInfoView(
        db=db,
        author_id=100,
        members_page=worst_info_page,
        display_names=display_names,
        embed_color=0x112233,
    )
    info_view.render_info_layout(note="Upgraded your membership to **Permanent** and updated your bio.")
    assert info_view.content_length() < 4000
    rendered_info = _collect_text(info_view.container)
    assert rendered_info.count("\\*" * 50) >= 25

    # Worst-case PartyListView: 25 private parties with 50-char all-"*" names and 1000 members on page 40/40.
    worst_entries = tuple(
        PartyListEntry(
            party_id=ObjectId(),
            server_id="1",
            name="*" * 50,
            alias=f"party{idx:02d}",
            category=PartyCategory.TRAINING,
            access=PartyAccess.PRIVATE,
            member_count=1000,
            host_id="100",
        )
        for idx in range(25)
    )
    worst_list_page = PartyListPage(
        entries=worst_entries,
        page=39,
        page_size=25,
        total_count=1000,
        total_pages=40,
    )
    list_view = PartyListView(db=db, author_id=100, list_page=worst_list_page)
    assert list_view.content_length() < 4000


async def test_party_list_view_enforces_caller_only_pagination_and_clamps_shrinking_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    with pytest.raises(ValueError, match="page_size must be positive"):
        PartyListView(
            db=db,
            author_id=100,
            list_page=PartyListPage(entries=(), page=0, page_size=0, total_count=0, total_pages=1),
        )

    single_entry = PartyListEntry(
        party_id=ObjectId(),
        server_id="1",
        name="Alpha",
        alias="alpha",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=2,
        host_id="100",
    )
    # Single page hides pagination ActionRow.
    one_page_view = PartyListView(
        db=db,
        author_id=100,
        list_page=PartyListPage(entries=(single_entry,), page=0, page_size=25, total_count=1, total_pages=1),
    )
    rendered_one_page = _collect_text(one_page_view.container)
    assert rendered_one_page.startswith("## Party List\n")
    assert "member" not in rendered_one_page
    assert not any(isinstance(child, discord.ui.ActionRow) for child in one_page_view.container.children)

    # Multi-page mounts pagination ActionRow and enforces caller-only clicks.
    two_page_view = PartyListView(
        db=db,
        author_id=100,
        list_page=PartyListPage(entries=(single_entry,), page=0, page_size=1, total_count=2, total_pages=2),
    )
    assert any(isinstance(child, discord.ui.ActionRow) for child in two_page_view.container.children)
    assert two_page_view.prev_button.disabled is True
    assert two_page_view.next_button.disabled is False

    monkeypatch.setattr(list_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    load_mock = AsyncMock()
    monkeypatch.setattr(list_module, "load_server_parties_page", load_mock)
    await two_page_view.next_button.callback(_make_interaction(user_id=999))  # type: ignore[arg-type]
    load_mock.assert_not_awaited()

    # Clicking next when server parties shrank to 1 clamps back to page 0 and hides pagination row!
    monkeypatch.setattr(list_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    shrunk_page = PartyListPage(entries=(single_entry,), page=0, page_size=1, total_count=1, total_pages=1)
    monkeypatch.setattr(
        list_module,
        "load_server_parties_page",
        AsyncMock(return_value=PartyListViewData(page=shrunk_page)),
    )
    next_ix = _make_interaction(user_id=100)
    await two_page_view.next_button.callback(next_ix)  # type: ignore[arg-type]
    assert two_page_view.page == 0
    assert two_page_view.total_pages == 1
    assert not any(isinstance(child, discord.ui.ActionRow) for child in two_page_view.container.children)
    next_ix.edit_original_response.assert_awaited_once_with(view=two_page_view)

    # DB error sends GENERIC_ERROR ephemerally.
    err_view = PartyListView(
        db=db,
        author_id=100,
        list_page=PartyListPage(entries=(single_entry,), page=0, page_size=1, total_count=2, total_pages=2),
    )
    monkeypatch.setattr(
        list_module,
        "load_server_parties_page",
        AsyncMock(side_effect=DatabaseUnavailableError("down")),
    )
    err_ix = _make_interaction(user_id=100)
    err_ix.response.is_done = MagicMock(return_value=True)
    await err_view.next_button.callback(err_ix)  # type: ignore[arg-type]
    err_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)


async def test_party_info_view_quick_actions_permissions_timeouts_and_live_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    party = _make_party()
    assert party.id is not None

    with pytest.raises(ValueError, match="party_id is required"):
        PartyInfoView(
            db=db,
            author_id=100,
            members_page=build_initial_party_members_page(party=party.model_copy(update={"id": None})),
        )

    card_msg = SimpleNamespace(id=900, edit=AsyncMock())
    view = await PartyInfoView.from_party(
        db=db,
        author_id=100,
        party=party,
        embed_color=0x334455,
        fallback_user=SimpleNamespace(id=100, display_name="Alice"),  # type: ignore[arg-type]
    )
    view.message = card_msg  # type: ignore[assignment]

    # Timed-out user is blocked from shared quick-action buttons.
    expires_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "fetch_active_timeout",
        AsyncMock(return_value=SimpleNamespace(expires_at=expires_at)),
    )
    timed_out_ix = _make_interaction(user_id=200, message=card_msg)
    await view.join_button.callback(timed_out_ix)  # type: ignore[arg-type]
    timed_out_ix.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # Non-caller guild user CAN click shared quick-action buttons when not timed out!
    monkeypatch.setattr(common_views, "fetch_active_timeout", AsyncMock(return_value=None))
    monkeypatch.setattr(
        info_module,
        "prepare_party_join",
        AsyncMock(return_value=PartyJoinContext(party=party)),
    )
    join_ix = _make_interaction(user_id=200, message=card_msg)
    await view.join_button.callback(join_ix)  # type: ignore[arg-type]
    assert isinstance(join_ix.response.send_modal.call_args.args[0], JoinPartyModal)

    # Already-joined member gets ephemeral notice.
    monkeypatch.setattr(
        info_module,
        "prepare_party_join",
        AsyncMock(side_effect=AlreadyPartyMemberError(alias="zak", user_id="100")),
    )
    dup_join_ix = _make_interaction(user_id=100, message=card_msg)
    await view.join_button.callback(dup_join_ix)  # type: ignore[arg-type]
    assert "already a member" in dup_join_ix.response.send_message.call_args.args[0]

    # My Info button opens PartySelfModal in 1 click.
    monkeypatch.setattr(
        info_module,
        "get_party_self_info",
        AsyncMock(return_value=PartySelfInfoResult(party=party, member=party.members[0], is_host=True)),
    )
    self_ix = _make_interaction(user_id=100, message=card_msg)
    await view.self_button.callback(self_ix)  # type: ignore[arg-type]
    assert isinstance(self_ix.response.send_modal.call_args.args[0], PartySelfModal)

    # Edit button blocks non-host/non-admin, opens EditPartyModal for host, and refreshes across alias rename.
    monkeypatch.setattr(
        info_module,
        "prepare_party_edit",
        AsyncMock(side_effect=PartyPermissionError(action="edit", alias="zak")),
    )
    denied_edit_ix = _make_interaction(user_id=200, message=card_msg)
    await view.edit_button.callback(denied_edit_ix)  # type: ignore[arg-type]
    assert "Only the party host" in denied_edit_ix.response.send_message.call_args.args[0]

    monkeypatch.setattr(
        info_module,
        "prepare_party_edit",
        AsyncMock(return_value=PartyEditContext(party=party)),
    )
    ok_edit_ix = _make_interaction(user_id=100, message=card_msg)
    await view.edit_button.callback(ok_edit_ix)  # type: ignore[arg-type]
    assert isinstance(ok_edit_ix.response.send_modal.call_args.args[0], EditPartyModal)

    renamed_party = party.model_copy(update={"alias": "zkm", "name": "Chaos Zakum"})
    renamed_page = build_initial_party_members_page(party=renamed_party)
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(return_value=PartyInfoViewData(page=renamed_page, display_names={"100": "Alice"})),
    )
    refresh_ix = _make_interaction(user_id=100, message=card_msg)
    await view.refresh_from_interaction(interaction=refresh_ix)  # type: ignore[arg-type]
    assert "Chaos Zakum (`zkm`)" in _collect_text(view.container)

    # Leave button on private party becoming empty refreshes card AND sends ephemeral private recovery notice!
    empty_private = renamed_party.model_copy(update={"access": PartyAccess.PRIVATE, "host_id": None, "members": []})
    empty_page = build_initial_party_members_page(party=empty_private)
    monkeypatch.setattr(
        info_module,
        "leave_server_party",
        AsyncMock(
            return_value=LeavePartyResult(
                party=empty_private,
                previous_host_id="100",
                new_host_id=None,
                host_reassigned=False,
                became_empty=True,
                is_private=True,
            )
        ),
    )
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(return_value=PartyInfoViewData(page=empty_page, display_names={})),
    )
    leave_ix = _make_interaction(user_id=100, message=card_msg)

    async def _mark_done_on_edit(**_kwargs: object) -> None:
        leave_ix.response.is_done = MagicMock(return_value=True)

    leave_ix.response.edit_message = AsyncMock(side_effect=_mark_done_on_edit)
    await view.leave_button.callback(leave_ix)  # type: ignore[arg-type]
    leave_ix.response.edit_message.assert_awaited_once_with(view=view)
    leave_ix.followup.send.assert_awaited_once_with(PRIVATE_EMPTY_PARTY_NOTICE, ephemeral=True)

    # Delete button opens ephemeral PartyDeleteConfirmView, and confirming disables PartyInfoView in-place!
    monkeypatch.setattr(
        info_module,
        "prepare_party_delete",
        AsyncMock(return_value=PartyDeleteContext(party=renamed_party)),
    )
    del_ix = _make_interaction(user_id=100, message=card_msg)
    await view.delete_button.callback(del_ix)  # type: ignore[arg-type]
    del_ix.response.send_message.assert_awaited_once()
    assert del_ix.response.send_message.call_args.kwargs["ephemeral"] is True
    confirm_view = del_ix.response.send_message.call_args.kwargs["view"]
    assert isinstance(confirm_view, PartyDeleteConfirmView)
    assert confirm_view.interaction is del_ix

    await confirm_view.on_timeout()
    assert confirm_view.confirm_button.disabled is True
    assert confirm_view.cancel_button.disabled is True
    assert "Deletion Timed Out" in _collect_text(confirm_view.container)
    del_ix.edit_original_response.assert_awaited_once_with(view=confirm_view)

    await view.handle_party_deleted(del_ix, DeletePartyResult(party=renamed_party))  # type: ignore[arg-type]
    assert view.is_finished() is True
    assert view.join_button.disabled is True
    assert view.delete_button.disabled is True
    card_msg.edit.assert_awaited_once_with(view=view)
    assert "was deleted" in _collect_text(view.container)


async def test_party_info_view_caller_only_pagination_and_external_deletion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    m1 = PartyMember(user_id="100", joined_at=now)
    m2 = PartyMember(user_id="200", joined_at=now + timedelta(seconds=1))
    party_id = ObjectId()
    page0 = PartyMembersPage(
        party_id=party_id,
        server_id="1",
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        host_id="100",
        members=(m1,),
        page=0,
        page_size=1,
        total_count=2,
        total_pages=2,
    )
    page1 = PartyMembersPage(
        party_id=party_id,
        server_id="1",
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        host_id="100",
        members=(m2,),
        page=1,
        page_size=1,
        total_count=2,
        total_pages=2,
    )
    card_msg = SimpleNamespace(id=901, edit=AsyncMock())
    view = PartyInfoView(
        db=db,
        author_id=100,
        members_page=page0,
        display_names={"100": "Alice"},
    )
    view.message = card_msg  # type: ignore[assignment]

    # Non-caller blocked from pagination.
    monkeypatch.setattr(info_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    load_mock = AsyncMock()
    monkeypatch.setattr(info_module, "load_party_members_page", load_mock)
    await view.next_button.callback(_make_interaction(user_id=200))  # type: ignore[arg-type]
    load_mock.assert_not_awaited()

    # Caller advances to page 2 and resolves Bob's display name.
    monkeypatch.setattr(info_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(return_value=PartyInfoViewData(page=page1, display_names={"200": "Bob"})),
    )
    next_ix = _make_interaction(user_id=100)
    next_ix.response.is_done = MagicMock(return_value=True)
    await view.next_button.callback(next_ix)  # type: ignore[arg-type]
    assert view.page == 1
    assert "Bob" in _collect_text(view.container)
    next_ix.edit_original_response.assert_awaited_once_with(view=view)

    # External party deletion disables controls and sends PARTY_NO_LONGER_EXISTS_ERROR ephemerally.
    monkeypatch.setattr(common_views, "fetch_active_timeout", AsyncMock(return_value=None))
    monkeypatch.setattr(
        info_module,
        "prepare_party_join",
        AsyncMock(side_effect=PartyNotFoundError(party_id=str(party_id))),
    )
    gone_ix = _make_interaction(user_id=200, message=card_msg)
    await view.join_button.callback(gone_ix)  # type: ignore[arg-type]
    gone_ix.response.send_message.assert_awaited_once_with(PARTY_NO_LONGER_EXISTS_ERROR, ephemeral=True)
    card_msg.edit.assert_awaited_once_with(view=view)
    assert view.join_button.disabled is True
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True


async def test_party_info_view_modal_refresh_failure_reports_post_commit_display_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    party = _make_party()
    assert party.id is not None
    view = await PartyInfoView.from_party(
        db=db,
        author_id=100,
        party=party,
        fallback_user=SimpleNamespace(id=100, display_name="Alice"),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(common_views, "fetch_active_timeout", AsyncMock(return_value=None))
    monkeypatch.setattr(
        modals_module,
        "edit_server_party",
        AsyncMock(return_value=EditPartyResult(previous=party, party=party)),
    )

    # DB failure while refreshing PartyInfoView after EditPartyModal commit reports saved change, not GENERIC_ERROR.
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(side_effect=DatabaseUnavailableError("down")),
    )
    edit_modal = EditPartyModal(
        db=db,
        party=party,
        on_success=view.handle_modal_mutation_refresh,
        on_party_deleted=view.handle_party_missing,
    )
    db_fail_ix = _make_interaction(user_id=100)
    await edit_modal.on_submit(db_fail_ix)  # type: ignore[arg-type]
    db_fail_ix.response.send_message.assert_awaited_once()
    db_fail_msg = db_fail_ix.response.send_message.call_args.args[0]
    assert db_fail_msg != GENERIC_ERROR
    assert "Updated party **Zakum Run** (`zak`)" in db_fail_msg
    assert "The change succeeded, but the display could not be updated." in db_fail_msg

    # Discord NotFound while editing card after modal commit also sends the post-commit notice.
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(
            return_value=PartyInfoViewData(
                page=build_initial_party_members_page(party=party),
                display_names={"100": "Alice"},
            )
        ),
    )
    not_found_ix = _make_interaction(user_id=100)
    not_found_ix.response.edit_message = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    await edit_modal.on_submit(not_found_ix)  # type: ignore[arg-type]
    not_found_ix.response.send_message.assert_awaited_once()
    not_found_msg = not_found_ix.response.send_message.call_args.args[0]
    assert "The change succeeded, but the display could not be updated." in not_found_msg
