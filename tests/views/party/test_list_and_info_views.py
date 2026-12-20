from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest

from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party
from data.party.types import PartyListEntry, PartyListPage, PartyMembersPage, PartySummary
from services.common import BlockedRoleRestriction, TimeoutRestriction
from services.context import GuildContext
from services.errors import DatabaseUnavailableError
from services.party.errors import PartyError
from services.party.types import (
    CreatePartyResult,
    JoinPartyResult,
    LeavePartyResult,
    PartyInfoCardData,
    PartyListViewData,
    PartyMembersViewData,
    PartyRef,
    PartySelfInfoResult,
    UpdatePartySelfResult,
)
from tests.factories import make_party, make_party_member
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from utils.interactions import DeferredNoticeMode
from views import common as common_views
from views.common import ViewContext, format_timeout_notice
from views.party import info_view as info_module
from views.party import list_view as list_module
from views.party import modals as modals_module
from views.party.formatting import (
    CATEGORY_DISPLAY_NAMES,
    LEADERLESS_PARTY_NOTICE,
    PARTY_NO_LONGER_EXISTS_ERROR,
    PRIVATE_EMPTY_PARTY_NOTICE,
)
from views.party.info_view import PartyInfoView, build_party_summary
from views.party.list_view import PARTY_LIST_LEADER_FILTER_VALUE, PARTY_LIST_MEMBER_FILTER_VALUE, PartyListView
from views.party.modals import CreatePartyModal, JoinPartyModal
from views.party.self_view import PartySelfView


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _collect_action_buttons(container: discord.ui.Container) -> list[discord.ui.Button]:
    buttons: list[discord.ui.Button] = []
    for child in container.children:
        if isinstance(child, discord.ui.ActionRow):
            for btn in child.children:
                if isinstance(btn, discord.ui.Button):
                    buttons.append(btn)
    return buttons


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


def _make_party(*, alias: str = "zak", access: PartyAccess = PartyAccess.PUBLIC) -> Party:
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member = make_party_member(user_id=100, joined_at=curr_time, bio="Bishop Lv 265")
    return make_party(
        id=uuid4(),
        server_id=1,
        name="Zakum Run",
        alias=alias,
        category=PartyCategory.BOSS,
        access=access,
        description="Bring all-cure potions",
        leader_ids=(100,),
        members=(member,),
        created_by=100,
        created_at=curr_time,
        updated_at=curr_time,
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
    return make_party(
        id=updates.pop("id", party.id),
        server_id=updates.pop("server_id", party.server_id),
        name=updates.pop("name", party.name),
        alias=updates.pop("alias", party.alias),
        category=updates.pop("category", party.category),
        access=updates.pop("access", party.access),
        description=updates.pop("description", party.description),
        role_id=updates.pop("role_id", party.role_id),
        channel_id=updates.pop("channel_id", party.channel_id),
        created_by=updates.pop("created_by", party.created_by),
        leader_ids=updates.pop("leader_ids", party.leader_ids),
        members=members,
        created_at=updates.pop("created_at", party.created_at),
        updated_at=updates.pop("updated_at", party.updated_at),
    )


def test_worst_case_party_info_members_and_list_views_stay_strictly_under_4000_chars() -> None:
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    expires = curr_time + timedelta(days=365 * 5)

    # 1. Worst-case PartyInfoView in Info mode: 25 leaders with 30-char all-"*" display names.
    leader_ids = tuple(100_000_000_000_000_000 + idx for idx in range(25))
    leader_names = {str(uid): "*" * 30 for uid in leader_ids}
    worst_summary = PartySummary(
        party_id=uuid4(),
        server_id=1,
        name="*" * 50,
        alias="_" * 8,
        category=PartyCategory.TRAINING,
        access=PartyAccess.PRIVATE,
        description="*" * 50,
        channel_id=999_999_999_999_999_999,
        leader_ids=leader_ids,
        member_count=1000,
    )
    info_view = PartyInfoView(
        view_ctx=ViewContext(author_id=100, embed_color=0x112233),
        summary=worst_summary,
        display_names=leader_names,
    )
    assert info_view.content_length() < 4000
    rendered_info = _collect_text(info_view.container)
    assert "### Channel\n<#999999999999999999>" in rendered_info
    assert "### Leaders" in rendered_info

    # 2. Worst-case PartyInfoView in Members mode: 15 leader rows, masked links, temp timers, 50-char all-"*" bios.
    members = tuple(
        make_party_member(
            user_id=100_000_000_000_000_000 + idx,
            membership_type=PartyMembershipType.TEMPORARY,
            joined_at=curr_time + timedelta(seconds=idx),
            expires_at=expires,
            bio="*" * 50,
        )
        for idx in range(15)
    )
    member_names = {str(member.user_id): "*" * 30 for member in members}
    worst_members_summary = replace(worst_summary, leader_ids=tuple(member.user_id for member in members))
    worst_members_page = PartyMembersPage(
        members=members,
        page=66,
        page_size=15,
        total_count=1000,
        total_pages=67,
    )
    members_view = PartyInfoView(
        view_ctx=ViewContext(author_id=100, embed_color=0x112233),
        summary=worst_members_summary,
        members_page=worst_members_page,
        mode="members",
        display_names=member_names,
    )
    assert members_view.content_length() < 4000
    rendered_members = _collect_text(members_view.container)
    assert rendered_members.count("\\*" * 50) == 17

    # 3. Worst-case PartyListView: 25 private parties with 50-char all-"*" names and 1000 members.
    worst_entries = tuple(
        PartyListEntry(
            party_id=uuid4(),
            server_id=1,
            name="*" * 50,
            alias=f"__{idx:02d}____",
            category=PartyCategory.TRAINING,
            access=PartyAccess.PRIVATE,
            member_count=1000,
            leader_ids=(100,),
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
    list_view = PartyListView(view_ctx=ViewContext(author_id=100), list_page=worst_list_page)
    assert list_view.content_length() < 4000


async def test_party_list_view_enforces_caller_only_pagination_and_clamps_shrinking_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="page_size must be positive"):
        PartyListView(
            view_ctx=ViewContext(author_id=100),
            list_page=PartyListPage(entries=(), page=0, page_size=0, total_count=0, total_pages=1),
        )

    single_entry = PartyListEntry(
        party_id=uuid4(),
        server_id=1,
        name="Alpha",
        alias="alpha",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=2,
        leader_ids=(100,),
    )
    one_page_view = PartyListView(
        view_ctx=ViewContext(author_id=100),
        list_page=PartyListPage(entries=(single_entry,), page=0, page_size=25, total_count=1, total_pages=1),
    )
    rendered_one_page = _collect_text(one_page_view.container)
    assert rendered_one_page.startswith("## Party List\n")
    assert "member" not in rendered_one_page
    assert [btn.label for btn in _collect_action_buttons(one_page_view.container)] == ["Create"]
    assert one_page_view.filter_select.min_values == 0
    assert one_page_view.filter_select.max_values == 8
    assert one_page_view.filter_select.required is False
    assert [(opt.label, opt.value) for opt in one_page_view.filter_select.options] == [
        ("Member", PARTY_LIST_MEMBER_FILTER_VALUE),
        ("Leading", PARTY_LIST_LEADER_FILTER_VALUE),
        *((label, category.value) for category, label in CATEGORY_DISPLAY_NAMES.items()),
    ]
    assert one_page_view.filter_select.options[0].description is None
    assert one_page_view.filter_select.options[1].description is None
    container_children = list(one_page_view.container.children)
    select_row_idx = next(
        idx
        for idx, child in enumerate(container_children)
        if isinstance(child, discord.ui.ActionRow) and one_page_view.filter_select in child.children
    )
    list_body_idx = next(
        idx
        for idx, child in enumerate(container_children)
        if isinstance(child, discord.ui.TextDisplay) and "• [alpha]" in child.content
    )
    assert list_body_idx == select_row_idx + 1

    two_page_view = PartyListView(
        view_ctx=ViewContext(author_id=100),
        list_page=PartyListPage(entries=(single_entry,), page=0, page_size=1, total_count=2, total_pages=2),
    )
    assert [btn.label for btn in _collect_action_buttons(two_page_view.container)] == [
        "◀ Previous",
        "Create",
        "Next ▶",
    ]
    assert two_page_view.prev_button.disabled is True
    assert two_page_view.create_button.disabled is False
    assert two_page_view.next_button.disabled is False

    monkeypatch.setattr(list_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    load_mock = AsyncMock()
    monkeypatch.setattr(list_module, "load_server_parties_page", load_mock)
    await two_page_view.next_button.callback(_make_interaction(user_id=999))  # type: ignore[arg-type]
    load_mock.assert_not_awaited()

    monkeypatch.setattr(list_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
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
    assert [btn.label for btn in _collect_action_buttons(two_page_view.container)] == ["Create"]
    next_ix.edit_original_response.assert_awaited_once_with(view=two_page_view)

    err_view = PartyListView(
        view_ctx=ViewContext(author_id=100),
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


def _assert_non_pinging_view_edit(mock_edit: AsyncMock, expected_view: object) -> None:
    mock_edit.assert_awaited_once()
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["view"] is expected_view
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


async def test_party_list_view_filtering_pagination_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry_boss = PartyListEntry(
        party_id=uuid4(),
        server_id=1,
        name="Alpha",
        alias="alpha",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=2,
        leader_ids=(100,),
    )
    entry_movie = PartyListEntry(
        party_id=uuid4(),
        server_id=1,
        name="Beta",
        alias="beta",
        category=PartyCategory.MOVIE,
        access=PartyAccess.PUBLIC,
        member_count=1,
        leader_ids=(200,),
    )
    list_msg = SimpleNamespace(id=700, edit=AsyncMock())
    view = PartyListView(
        view_ctx=ViewContext(author_id=100),
        list_page=PartyListPage(entries=(entry_boss,), page=1, page_size=1, total_count=2, total_pages=2),
    )
    view.message = list_msg  # type: ignore[assignment]

    # Non-caller blocked from filter select.
    monkeypatch.setattr(list_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    blocked_load = AsyncMock()
    monkeypatch.setattr(list_module, "load_server_parties_page", blocked_load)
    view.filter_select._values = [PARTY_LIST_MEMBER_FILTER_VALUE]
    await view.filter_select.callback(_make_interaction(user_id=999))  # type: ignore[arg-type]
    blocked_load.assert_not_awaited()
    assert view.filter_member is False

    # Caller selects Member + Leading + multiple categories -> resets to page 0, passes filters, syncs defaults.
    monkeypatch.setattr(list_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    filtered_p0 = PartyListPage(entries=(entry_boss,), page=0, page_size=1, total_count=2, total_pages=2)
    filtered_p1 = PartyListPage(entries=(entry_movie,), page=1, page_size=1, total_count=2, total_pages=2)
    filter_load = AsyncMock(return_value=PartyListViewData(page=filtered_p0))
    monkeypatch.setattr(list_module, "load_server_parties_page", filter_load)

    view.filter_select._values = [
        PARTY_LIST_MEMBER_FILTER_VALUE,
        PARTY_LIST_LEADER_FILTER_VALUE,
        PartyCategory.MOVIE.value,
        PartyCategory.BOSS.value,
    ]
    filter_ix = _make_interaction(user_id=100, message=list_msg)
    await view.filter_select.callback(filter_ix)  # type: ignore[arg-type]
    filter_load.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=filter_ix.guild, bot=filter_ix.client),
        page=0,
        page_size=1,
        categories=(PartyCategory.BOSS, PartyCategory.MOVIE),
        member_user_id=100,
        leader_user_id=100,
    )
    assert view.page == 0
    assert view.filter_member is True
    assert view.filter_leader is True
    assert view.selected_categories == (PartyCategory.BOSS, PartyCategory.MOVIE)
    assert view.has_active_filters is True
    assert [opt.value for opt in view.filter_select.options if opt.default] == [
        PARTY_LIST_MEMBER_FILTER_VALUE,
        PARTY_LIST_LEADER_FILTER_VALUE,
        PartyCategory.BOSS.value,
        PartyCategory.MOVIE.value,
    ]
    filter_ix.edit_original_response.assert_awaited_once_with(view=view)

    # Pagination preserves active filters.
    page_load = AsyncMock(return_value=PartyListViewData(page=filtered_p1))
    monkeypatch.setattr(list_module, "load_server_parties_page", page_load)
    page_ix = _make_interaction(user_id=100, message=list_msg)
    await view.next_button.callback(page_ix)  # type: ignore[arg-type]
    page_load.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=page_ix.guild, bot=filter_ix.client),
        page=1,
        page_size=1,
        categories=(PartyCategory.BOSS, PartyCategory.MOVIE),
        member_user_id=100,
        leader_user_id=100,
    )
    assert view.page == 1
    assert "• [beta]" in _collect_text(view.container)

    # DB failure during filter change leaves previous filter state and option defaults intact.
    monkeypatch.setattr(
        list_module,
        "load_server_parties_page",
        AsyncMock(side_effect=DatabaseUnavailableError("down")),
    )
    view.filter_select._values = [PartyCategory.TRAINING.value]
    err_filter_ix = _make_interaction(user_id=100, message=list_msg)
    err_filter_ix.response.is_done = MagicMock(return_value=True)
    await view.filter_select.callback(err_filter_ix)  # type: ignore[arg-type]
    err_filter_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    assert view.filter_member is True
    assert view.filter_leader is True
    assert view.selected_categories == (PartyCategory.BOSS, PartyCategory.MOVIE)
    assert [opt.value for opt in view.filter_select.options if opt.default] == [
        PARTY_LIST_MEMBER_FILTER_VALUE,
        PARTY_LIST_LEADER_FILTER_VALUE,
        PartyCategory.BOSS.value,
        PartyCategory.MOVIE.value,
    ]

    # Selecting Leading alone sets filter_leader=True, filter_member=False.
    leading_load = AsyncMock(return_value=PartyListViewData(page=filtered_p0))
    monkeypatch.setattr(list_module, "load_server_parties_page", leading_load)
    view.filter_select._values = [PARTY_LIST_LEADER_FILTER_VALUE]
    leading_ix = _make_interaction(user_id=100, message=list_msg)
    await view.filter_select.callback(leading_ix)  # type: ignore[arg-type]
    leading_load.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=leading_ix.guild, bot=filter_ix.client),
        page=0,
        page_size=1,
        categories=None,
        member_user_id=None,
        leader_user_id=100,
    )
    assert view.filter_member is False
    assert view.filter_leader is True
    assert view.has_active_filters is True

    # Empty filtered result displays filtered empty-state text.
    empty_filtered = PartyListPage(entries=(), page=0, page_size=1, total_count=0, total_pages=1)
    monkeypatch.setattr(
        list_module,
        "load_server_parties_page",
        AsyncMock(return_value=PartyListViewData(page=empty_filtered)),
    )
    view.filter_select._values = [PartyCategory.SERIES.value]
    empty_ix = _make_interaction(user_id=100, message=list_msg)
    await view.filter_select.callback(empty_ix)  # type: ignore[arg-type]
    assert view.filter_member is False
    assert view.filter_leader is False
    assert view.selected_categories == (PartyCategory.SERIES,)
    assert "No parties match the selected filters." in _collect_text(view.container)

    # Clearing all filters resets to unfiltered list.
    clear_load = AsyncMock(return_value=PartyListViewData(page=filtered_p0))
    monkeypatch.setattr(list_module, "load_server_parties_page", clear_load)
    view.filter_select._values = []
    clear_ix = _make_interaction(user_id=100, message=list_msg)
    await view.filter_select.callback(clear_ix)  # type: ignore[arg-type]
    clear_load.assert_awaited_once_with(
        ctx=GuildContext(guild_id=1, guild=clear_ix.guild, bot=filter_ix.client),
        page=0,
        page_size=1,
        categories=None,
        member_user_id=None,
        leader_user_id=None,
    )
    assert view.has_active_filters is False
    assert view.filter_leader is False
    assert [opt.value for opt in view.filter_select.options if opt.default] == []

    # Timeout disables select, create button, and pagination buttons and edits message.
    await view.on_timeout()
    assert view.filter_select.disabled is True
    assert view.create_button.disabled is True
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True
    _assert_non_pinging_view_edit(list_msg.edit, view)


async def test_party_list_view_create_button_opens_modal_and_transforms_to_info_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party()
    list_msg = SimpleNamespace(id=701, edit=AsyncMock())
    view = PartyListView(
        view_ctx=ViewContext(author_id=100),
        list_page=PartyListPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1),
    )
    view.message = list_msg  # type: ignore[assignment]

    # Non-caller blocked.
    monkeypatch.setattr(list_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied_ix = _make_interaction(user_id=999, message=list_msg)
    await view.create_button.callback(denied_ix)  # type: ignore[arg-type]
    denied_ix.response.send_modal.assert_not_awaited()

    # Each click opens a fresh CreatePartyModal.
    monkeypatch.setattr(list_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    ix1 = _make_interaction(user_id=100, message=list_msg)
    ix2 = _make_interaction(user_id=100, message=list_msg)
    await view.create_button.callback(ix1)  # type: ignore[arg-type]
    await view.create_button.callback(ix2)  # type: ignore[arg-type]
    modal1 = ix1.response.send_modal.call_args.args[0]
    modal2 = ix2.response.send_modal.call_args.args[0]
    assert isinstance(modal1, CreatePartyModal)
    assert isinstance(modal2, CreatePartyModal)
    assert modal1 is not modal2
    assert modal1.author_id == 100
    assert modal1.response_mode == "update_message"

    # Successful submission transforms the list card in-place into PartyInfoView and stops PartyListView.
    submit_ix = _make_interaction(user_id=100, message=list_msg)
    submit_ix.response.edit_message = AsyncMock(
        side_effect=lambda **_k: submit_ix.response.is_done.configure_mock(return_value=True)
    )
    await view.handle_create_submitted(
        submit_ix,  # type: ignore[arg-type]
        CreatePartyResult(party=party, role_warnings=("divider_role_missing",)),
    )
    assert view.is_finished() is True
    assert view.filter_select.disabled is True
    assert view.create_button.disabled is True
    submit_ix.response.edit_message.assert_awaited_once()
    transformed_view = submit_ix.response.edit_message.call_args.kwargs["view"]
    assert isinstance(transformed_view, PartyInfoView)
    assert transformed_view.party_id == party.id
    assert transformed_view.message is list_msg
    assert "## [zak] Zakum Run" in _collect_text(transformed_view.container)
    submit_ix.followup.send.assert_awaited_once()
    assert "divider role no longer exists" in submit_ix.followup.send.call_args.args[0]
    assert submit_ix.followup.send.call_args.kwargs["ephemeral"] is True
    transformed_view.stop()

    # If editing the message fails after creation, the new PartyInfoView is stopped and modal reports fallback.
    fail_list_view = PartyListView(
        view_ctx=ViewContext(author_id=100),
        list_page=PartyListPage(entries=(), page=0, page_size=25, total_count=0, total_pages=1),
    )
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    monkeypatch.setattr(
        modals_module,
        "create_server_party",
        AsyncMock(return_value=CreatePartyResult(party=party)),
    )
    created_info_views: list[PartyInfoView] = []
    original_from_party = PartyInfoView.from_party

    async def _capture_from_party(**kwargs: object) -> PartyInfoView:
        created = await original_from_party(**kwargs)  # type: ignore[arg-type]
        created_info_views.append(created)
        return created

    monkeypatch.setattr(list_module.PartyInfoView, "from_party", _capture_from_party)

    fail_modal = CreatePartyModal(
        author_id=100,
        on_success=fail_list_view.handle_create_submitted,
        response_mode="update_message",
    )
    fail_modal.name_input._value = party.name
    fail_modal.alias_input._value = party.alias
    fail_modal.category_select._values = [PartyCategory.BOSS.value]
    fail_modal.access_radio._value = PartyAccess.PUBLIC.value
    fail_modal.description_input._value = ""

    # Use a real modal_submit-shaped interaction (message=None) to prove update_message edits the list card.
    fail_ix = _make_interaction(user_id=100, message=None)
    fail_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: fail_ix.response.is_done.configure_mock(return_value=True)
    )
    fail_ix.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    await fail_modal.on_submit(fail_ix)  # type: ignore[arg-type]
    fail_ix.response.defer.assert_awaited_once_with()
    assert len(created_info_views) == 1
    assert created_info_views[0].is_finished() is True
    assert fail_list_view.is_finished() is False
    fail_ix.followup.send.assert_awaited_once()
    fallback_msg = fail_ix.followup.send.call_args.args[0]
    assert fail_ix.followup.send.call_args.kwargs["ephemeral"] is True
    assert "Created party **Zakum Run** (`zak`)." in fallback_msg
    assert "The change succeeded, but the display could not be updated." in fallback_msg
    fail_list_view.stop()


async def test_party_info_view_buttons_quick_actions_and_live_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party()
    assert party.id is not None

    with pytest.raises(ValueError, match=r"summary\.party_id is required"):
        PartyInfoView(
            view_ctx=ViewContext(author_id=100),
            summary=replace(build_party_summary(party=party), party_id=None),  # type: ignore[arg-type]
        )

    card_msg = SimpleNamespace(id=900, edit=AsyncMock())
    view = await PartyInfoView.from_party(
        view_ctx=ViewContext(author_id=100, embed_color=0x334455),
        party=party,
        fallback_user=SimpleNamespace(id=100, display_name="Alice"),  # type: ignore[arg-type]
    )
    view.message = card_msg  # type: ignore[assignment]

    # Info mode shows exact buttons [Join, View members, My info, Leave] and leader profile link (no bio).
    buttons = _collect_action_buttons(view.container)
    assert [btn.label for btn in buttons] == ["Join", "View members", "My info", "Leave"]
    rendered_info = _collect_text(view.container)
    assert "## [zak] Zakum Run `Boss`\n-# 1 member" in rendered_info
    assert "[Alice](https://discord.com/users/100)" in rendered_info
    assert "Bishop Lv 265" not in rendered_info

    # Timed-out and role-blocked users are blocked from shared quick-action buttons.
    expires_at = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
    )
    timed_out_ix = _make_interaction(user_id=200, message=card_msg)
    await view.join_button.callback(timed_out_ix)  # type: ignore[arg-type]
    timed_out_ix.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    monkeypatch.setattr(
        common_views,
        "check_user_restriction",
        AsyncMock(return_value=BlockedRoleRestriction()),
    )
    blocked_ix = _make_interaction(user_id=200, message=card_msg)
    await view.join_button.callback(blocked_ix)  # type: ignore[arg-type]
    blocked_ix.response.send_message.assert_awaited_once_with(
        BOT_ACCESS_DENIED_ERROR,
        ephemeral=True,
    )

    # Non-caller guild user CAN click Join without defer or DB call -> opens JoinPartyModal directly.
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    join_ix = _make_interaction(user_id=200, message=card_msg)
    await view.join_button.callback(join_ix)  # type: ignore[arg-type]
    join_ix.response.defer.assert_not_awaited()
    join_modal = join_ix.response.send_modal.call_args.args[0]
    assert isinstance(join_modal, JoinPartyModal)
    assert join_modal.party_ref == PartyRef.by_id(party.id)
    assert join_modal.party_alias == "zak"
    assert join_modal.on_party_deleted == view.handle_party_missing

    # My info button defers ephemerally, loads self info, and edits original response with PartySelfView.
    monkeypatch.setattr(
        info_module,
        "get_party_self_info",
        AsyncMock(return_value=PartySelfInfoResult(party=party, member=party.members[0], is_leader=True)),
    )
    self_ix = _make_interaction(user_id=200, message=card_msg)
    await view.self_button.callback(self_ix)  # type: ignore[arg-type]
    self_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    self_view = self_ix.edit_original_response.call_args.kwargs["view"]
    assert isinstance(self_view, PartySelfView)
    assert self_view.is_ephemeral is True
    assert self_view.interaction is self_ix
    assert self_view.author_id == 200
    assert self_view.on_updated == view.handle_child_self_updated
    self_view.stop()

    # My info non-member / DB errors edit the deferred ephemeral response cleanly.
    monkeypatch.setattr(
        info_module,
        "get_party_self_info",
        AsyncMock(side_effect=PartyError.not_member(alias="zak", user_id="200", action="self")),
    )
    not_member_self_ix = _make_interaction(user_id=200, message=card_msg)
    await view.self_button.callback(not_member_self_ix)  # type: ignore[arg-type]
    assert "You are not a member of `zak`" in not_member_self_ix.edit_original_response.call_args.kwargs["content"]

    monkeypatch.setattr(
        info_module,
        "get_party_self_info",
        AsyncMock(side_effect=DatabaseUnavailableError("down")),
    )
    db_self_ix = _make_interaction(user_id=200, message=card_msg)
    await view.self_button.callback(db_self_ix)  # type: ignore[arg-type]
    assert db_self_ix.edit_original_response.call_args.kwargs["content"] == GENERIC_ERROR

    # Leave button on leaderless party updates card with leaderless notice without sending ephemeral leave notice.
    two_member_party = _copy_party(
        party,
        leader_ids=(),
        members=(make_party_member(user_id=200, joined_at=party.created_at),),
    )
    leaderless_summary = build_party_summary(party=two_member_party)
    monkeypatch.setattr(
        info_module,
        "leave_server_party",
        AsyncMock(
            return_value=LeavePartyResult(
                party=two_member_party,
                is_leaderless=True,
                became_empty=False,
                is_private=False,
            )
        ),
    )
    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(return_value=PartyInfoCardData(summary=leaderless_summary, display_names={})),
    )
    leave_leaderless_ix = _make_interaction(user_id=100, message=card_msg)

    async def _mark_done_leaderless(**_kwargs: object) -> None:
        leave_leaderless_ix.response.is_done = MagicMock(return_value=True)

    leave_leaderless_ix.response.edit_message = AsyncMock(side_effect=_mark_done_leaderless)
    await view.leave_button.callback(leave_leaderless_ix)  # type: ignore[arg-type]
    assert LEADERLESS_PARTY_NOTICE in _collect_text(view.container)
    leave_leaderless_ix.followup.send.assert_not_awaited()

    # Leave button with role warning includes warning in ephemeral notice.
    monkeypatch.setattr(
        info_module,
        "leave_server_party",
        AsyncMock(
            return_value=LeavePartyResult(
                party=two_member_party,
                is_leaderless=False,
                became_empty=False,
                is_private=False,
                role_warnings=("role_unassign_failed",),
            )
        ),
    )
    leave_warn_ix = _make_interaction(user_id=100, message=card_msg)
    leave_warn_ix.response.edit_message = AsyncMock(
        side_effect=lambda **_k: leave_warn_ix.response.is_done.configure_mock(return_value=True)
    )
    await view.leave_button.callback(leave_warn_ix)  # type: ignore[arg-type]
    leave_warn_ix.followup.send.assert_awaited_once()
    assert "Could not remove the party role" in leave_warn_ix.followup.send.call_args.args[0]
    assert leave_warn_ix.followup.send.call_args.kwargs["ephemeral"] is True

    # Handle modal mutation refresh sends ephemeral role warning for JoinPartyResult.
    join_warn_ix = _make_interaction(user_id=200, message=card_msg)
    join_warn_ix.response.edit_message = AsyncMock(
        side_effect=lambda **_k: join_warn_ix.response.is_done.configure_mock(return_value=True)
    )
    await view.handle_modal_mutation_refresh(
        join_warn_ix,  # type: ignore[arg-type]
        JoinPartyResult(party=party, member=party.members[0], role_warnings=("role_assign_missing_permissions",)),
    )
    join_warn_ix.followup.send.assert_awaited_once()
    assert "Could not assign the party role" in join_warn_ix.followup.send.call_args.args[0]
    assert join_warn_ix.followup.send.call_args.kwargs["ephemeral"] is True

    # Leave button on private party becoming empty with a remaining leader sends no admin-only notice.
    empty_private_with_leader = _copy_party(party, access=PartyAccess.PRIVATE, members=())
    monkeypatch.setattr(
        info_module,
        "leave_server_party",
        AsyncMock(
            return_value=LeavePartyResult(
                party=empty_private_with_leader,
                is_leaderless=False,
                became_empty=True,
                is_private=True,
            )
        ),
    )
    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(
            return_value=PartyInfoCardData(
                summary=build_party_summary(party=empty_private_with_leader),
                display_names={"100": "Alice"},
            )
        ),
    )
    leave_priv_leader_ix = _make_interaction(user_id=100, message=card_msg)
    leave_priv_leader_ix.response.edit_message = AsyncMock(
        side_effect=lambda **_k: leave_priv_leader_ix.response.is_done.configure_mock(return_value=True)
    )
    await view.leave_button.callback(leave_priv_leader_ix)  # type: ignore[arg-type]
    leave_priv_leader_ix.followup.send.assert_not_awaited()

    # Leave button on private leaderless party becoming empty refreshes card & sends ephemeral private notice.
    empty_private = _copy_party(party, access=PartyAccess.PRIVATE, leader_ids=(), members=())
    empty_summary = build_party_summary(party=empty_private)
    monkeypatch.setattr(
        info_module,
        "leave_server_party",
        AsyncMock(
            return_value=LeavePartyResult(
                party=empty_private,
                is_leaderless=True,
                became_empty=True,
                is_private=True,
            )
        ),
    )
    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(return_value=PartyInfoCardData(summary=empty_summary, display_names={})),
    )
    leave_ix = _make_interaction(user_id=200, message=card_msg)
    await view.leave_button.callback(leave_ix)  # type: ignore[arg-type]
    leave_ix.response.defer.assert_awaited_once_with()
    _assert_non_pinging_view_edit(leave_ix.edit_original_response, view)
    leave_ix.followup.send.assert_awaited_once_with(PRIVATE_EMPTY_PARTY_NOTICE, ephemeral=True)

    # Timeout disables all Info buttons and re-renders.
    await view.on_timeout()
    assert all(btn.disabled for btn in _collect_action_buttons(view.container))
    _assert_non_pinging_view_edit(card_msg.edit, view)


async def test_party_info_view_members_mode_switching_caller_only_pagination_and_external_deletion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    m1 = make_party_member(user_id=100, joined_at=curr_time, bio="Leader bio")
    m2 = make_party_member(user_id=200, joined_at=curr_time + timedelta(seconds=1), bio="Member bio")
    party_id = uuid4()
    summary = PartySummary(
        party_id=party_id,
        server_id=1,
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(100,),
        member_count=2,
    )
    single_page = PartyMembersPage(
        members=(m1, m2),
        page=0,
        page_size=15,
        total_count=2,
        total_pages=1,
    )
    page0 = PartyMembersPage(
        members=(m1,),
        page=0,
        page_size=1,
        total_count=2,
        total_pages=2,
    )
    page1 = PartyMembersPage(
        members=(m2,),
        page=1,
        page_size=1,
        total_count=2,
        total_pages=2,
    )
    card_msg = SimpleNamespace(id=901, edit=AsyncMock())
    view = PartyInfoView(
        view_ctx=ViewContext(author_id=100),
        summary=summary,
        display_names={"100": "Alice"},
    )
    view.message = card_msg  # type: ignore[assignment]

    # Non-caller blocked from View members.
    monkeypatch.setattr(info_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    load_members_mock = AsyncMock()
    monkeypatch.setattr(info_module, "load_party_members_page", load_members_mock)
    await view.view_members_button.callback(_make_interaction(user_id=200))  # type: ignore[arg-type]
    load_members_mock.assert_not_awaited()

    # Caller clicks View members with 1 page -> shows only [Party info] button (no prev/next).
    monkeypatch.setattr(info_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(
            return_value=PartyMembersViewData(
                summary=summary,
                page=single_page,
                display_names={"100": "Alice", "200": "Bob"},
            )
        ),
    )
    vm_ix = _make_interaction(user_id=100)
    vm_ix.response.is_done = MagicMock(return_value=True)
    await view.view_members_button.callback(vm_ix)  # type: ignore[arg-type]
    assert view.mode == "members"
    assert [btn.label for btn in _collect_action_buttons(view.container)] == ["Party info"]
    rendered_single = _collect_text(view.container)
    assert "[Alice](https://discord.com/users/100) (Leader): Leader bio" in rendered_single
    assert "• [Bob](https://discord.com/users/200): Member bio" in rendered_single
    assert "**Leader**" not in rendered_single
    assert "Permanent" not in rendered_single
    assert "Temp" not in rendered_single
    _assert_non_pinging_view_edit(vm_ix.edit_original_response, view)

    # Switch back to Party info via caller-only Party info button (non-caller blocked).
    monkeypatch.setattr(info_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    load_info_mock = AsyncMock()
    monkeypatch.setattr(info_module, "load_party_info_card", load_info_mock)
    await view.party_info_button.callback(_make_interaction(user_id=200))  # type: ignore[arg-type]
    load_info_mock.assert_not_awaited()

    monkeypatch.setattr(info_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(return_value=PartyInfoCardData(summary=summary, display_names={"100": "Alice"})),
    )
    back_ix = _make_interaction(user_id=100)
    back_ix.response.is_done = MagicMock(return_value=True)
    await view.party_info_button.callback(back_ix)  # type: ignore[arg-type]
    assert view.mode == "info"
    assert [btn.label for btn in _collect_action_buttons(view.container)] == [
        "Join",
        "View members",
        "My info",
        "Leave",
    ]
    _assert_non_pinging_view_edit(back_ix.edit_original_response, view)

    # Multi-page Members mode mounts [◀ Previous, Party info, Next ▶] and blocks non-callers.
    view.set_members_page_data(summary=summary, members_page=page0)
    assert [btn.label for btn in _collect_action_buttons(view.container)] == [
        "◀ Previous",
        "Party info",
        "Next ▶",
    ]
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False

    monkeypatch.setattr(info_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    await view.next_button.callback(_make_interaction(user_id=200))  # type: ignore[arg-type]
    assert view.page == 0

    monkeypatch.setattr(info_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(
            return_value=PartyMembersViewData(
                summary=summary,
                page=page1,
                display_names={"200": "Bob"},
            )
        ),
    )
    next_ix = _make_interaction(user_id=100)
    next_ix.response.is_done = MagicMock(return_value=True)
    await view.next_button.callback(next_ix)  # type: ignore[arg-type]
    assert view.page == 1
    assert "[Bob](https://discord.com/users/200)" in _collect_text(view.container)
    _assert_non_pinging_view_edit(next_ix.edit_original_response, view)

    # External party deletion in Members mode disables active mode controls and sends PARTY_NO_LONGER_EXISTS_ERROR.
    monkeypatch.setattr(info_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(party_id))),
    )
    gone_ix = _make_interaction(user_id=100, message=card_msg)

    async def _mark_done_on_defer() -> None:
        gone_ix.response.is_done = MagicMock(return_value=True)

    gone_ix.response.defer = AsyncMock(side_effect=_mark_done_on_defer)
    await view.prev_button.callback(gone_ix)  # type: ignore[arg-type]
    gone_ix.followup.send.assert_awaited_once_with(PARTY_NO_LONGER_EXISTS_ERROR, ephemeral=True)
    _assert_non_pinging_view_edit(card_msg.edit, view)
    assert view.party_info_button.disabled is True
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True

    # External party deletion via deferred ephemeral My info button uses EPHEMERAL_THINKING edit_original_response.
    info_gone_msg = SimpleNamespace(id=902, edit=AsyncMock())
    info_gone_view = PartyInfoView(
        view_ctx=ViewContext(author_id=100),
        summary=summary,
        display_names={"100": "Alice"},
    )
    info_gone_view.message = info_gone_msg  # type: ignore[assignment]
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    monkeypatch.setattr(
        info_module,
        "get_party_self_info",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(party_id))),
    )
    gone_info_ix = _make_interaction(user_id=200, message=info_gone_msg)
    await info_gone_view.self_button.callback(gone_info_ix)  # type: ignore[arg-type]
    gone_info_ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert gone_info_ix.edit_original_response.call_args.kwargs["content"] == PARTY_NO_LONGER_EXISTS_ERROR
    gone_info_ix.followup.send.assert_not_awaited()
    _assert_non_pinging_view_edit(info_gone_msg.edit, info_gone_view)
    assert all(btn.disabled for btn in _collect_action_buttons(info_gone_view.container))


async def test_party_info_view_renders_non_pinging_role_pill_and_handles_deleted_role() -> None:
    role_party = _copy_party(_make_party(), role_id=555000)
    role_summary = build_party_summary(party=role_party)
    uncached_guild = SimpleNamespace(
        id=1, get_member=MagicMock(return_value=None), get_role=MagicMock(return_value=None)
    )

    # from_party sets known_role_id so newly created uncached role still renders immediately.
    fresh_view = await PartyInfoView.from_party(
        view_ctx=ViewContext(author_id=100, guild=uncached_guild),  # type: ignore[arg-type]
        party=role_party,
        fallback_user=SimpleNamespace(id=100, display_name="Alice"),  # type: ignore[arg-type]
    )
    assert "-# <@&555000> • 1 member" in _collect_text(fresh_view.container)

    # Switching to members mode clears _known_role_id and checks guild.get_role.
    assert role_party.id is not None
    cached_guild = SimpleNamespace(
        id=1,
        get_member=MagicMock(return_value=None),
        get_role=MagicMock(return_value=SimpleNamespace(id=555000)),
    )
    fresh_view.view_ctx = replace(fresh_view.view_ctx, guild=cached_guild)  # type: ignore[arg-type]
    members_page = PartyMembersPage(
        members=tuple(role_party.members),
        page=0,
        page_size=15,
        total_count=1,
        total_pages=1,
    )
    fresh_view.set_members_page_data(summary=role_summary, members_page=members_page)
    assert "-# <@&555000> • 1 member" in _collect_text(fresh_view.container)

    # Once role is deleted from guild, refreshing hides the role pill cleanly.
    fresh_view.view_ctx = replace(fresh_view.view_ctx, guild=uncached_guild)  # type: ignore[arg-type]
    fresh_view.set_summary_data(summary=build_party_summary(party=role_party))
    rendered = _collect_text(fresh_view.container)
    assert "<@&555000>" not in rendered
    assert "-# 1 member" in rendered


async def test_party_info_view_modal_refresh_failure_reports_post_commit_display_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party()
    assert party.id is not None
    view = await PartyInfoView.from_party(
        view_ctx=ViewContext(author_id=100),
        party=party,
        fallback_user=SimpleNamespace(id=100, display_name="Alice"),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
    monkeypatch.setattr(
        modals_module,
        "join_server_party",
        AsyncMock(return_value=JoinPartyResult(party=party, member=party.members[0])),
    )

    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(side_effect=DatabaseUnavailableError("down")),
    )
    join_modal = JoinPartyModal(
        party_id=party.id,
        party_alias="zak",
        on_success=view.handle_modal_mutation_refresh,
        on_party_deleted=view.handle_party_missing,
        response_mode="update_message",
    )
    card_msg = SimpleNamespace(id=900, edit=AsyncMock())
    view.message = card_msg  # type: ignore[assignment]
    db_fail_ix = _make_interaction(user_id=200, message=None)
    db_fail_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: db_fail_ix.response.is_done.configure_mock(return_value=True)
    )
    await join_modal.on_submit(db_fail_ix)  # type: ignore[arg-type]
    db_fail_ix.response.defer.assert_awaited_once_with()
    db_fail_ix.followup.send.assert_awaited_once()
    db_fail_msg = db_fail_ix.followup.send.call_args.args[0]
    assert db_fail_ix.followup.send.call_args.kwargs["ephemeral"] is True
    assert db_fail_msg != GENERIC_ERROR
    assert "Joined **Zakum Run** (`zak`)" in db_fail_msg
    assert "The change succeeded, but the display could not be updated." in db_fail_msg

    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(
            return_value=PartyInfoCardData(
                summary=build_party_summary(party=party),
                display_names={"100": "Alice"},
            )
        ),
    )
    not_found_ix = _make_interaction(user_id=200, message=None)
    not_found_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: not_found_ix.response.is_done.configure_mock(return_value=True)
    )
    not_found_ix.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    await join_modal.on_submit(not_found_ix)  # type: ignore[arg-type]
    not_found_ix.response.defer.assert_awaited_once_with()
    not_found_ix.followup.send.assert_awaited_once()
    not_found_msg = not_found_ix.followup.send.call_args.args[0]
    assert not_found_ix.followup.send.call_args.kwargs["ephemeral"] is True
    assert "The change succeeded, but the display could not be updated." in not_found_msg


async def test_party_info_view_surfaces_expired_role_warnings_on_navigation_and_self_modal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party()
    assert party.id is not None
    summary = build_party_summary(party=party)
    page0 = PartyMembersPage(
        members=(party.members[0],),
        page=0,
        page_size=1,
        total_count=2,
        total_pages=2,
    )
    page1 = PartyMembersPage(
        members=(party.members[0],),
        page=1,
        page_size=1,
        total_count=2,
        total_pages=2,
    )
    view = PartyInfoView(
        view_ctx=ViewContext(author_id=100),
        summary=summary,
        display_names={"100": "Alice"},
    )

    monkeypatch.setattr(info_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(
            return_value=PartyMembersViewData(
                summary=summary,
                page=page0,
                display_names={"100": "Alice"},
                role_warnings=("expired_role_unassign_failed",),
            )
        ),
    )
    vm_ix = _make_interaction(user_id=100)
    vm_ix.response.is_done = MagicMock(return_value=True)
    await view.view_members_button.callback(vm_ix)  # type: ignore[arg-type]
    vm_ix.followup.send.assert_awaited_once()
    assert "expired temporary member(s)" in vm_ix.followup.send.call_args.args[0]
    assert vm_ix.followup.send.call_args.kwargs["ephemeral"] is True

    # Pagination button refreshes via refresh_from_interaction and forwards expired role warnings.
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(
            return_value=PartyMembersViewData(
                summary=summary,
                page=page1,
                display_names={"100": "Alice"},
                role_warnings=("expired_role_unassign_missing_permissions",),
            )
        ),
    )
    next_ix = _make_interaction(user_id=100)
    next_ix.response.is_done = MagicMock(return_value=True)
    await view.next_button.callback(next_ix)  # type: ignore[arg-type]
    next_ix.followup.send.assert_awaited_once()
    assert "expired temporary member(s)" in next_ix.followup.send.call_args.args[0]
    assert next_ix.followup.send.call_args.kwargs["ephemeral"] is True

    # Party info return button surfaces expired role warnings from load_party_info_card.
    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(
            return_value=PartyInfoCardData(
                summary=summary,
                display_names={"100": "Alice"},
                role_warnings=("expired_role_unassign_failed",),
            )
        ),
    )
    back_ix = _make_interaction(user_id=100)
    back_ix.response.is_done = MagicMock(return_value=True)
    await view.party_info_button.callback(back_ix)  # type: ignore[arg-type]
    back_ix.followup.send.assert_awaited_once()
    assert "expired temporary member(s)" in back_ix.followup.send.call_args.args[0]

    # UpdatePartySelfResult role_warnings are surfaced through handle_modal_mutation_refresh.
    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(
            return_value=PartyInfoCardData(
                summary=summary,
                display_names={"100": "Alice"},
            )
        ),
    )
    self_warn_ix = _make_interaction(user_id=100)
    self_warn_ix.response.edit_message = AsyncMock(
        side_effect=lambda **_k: self_warn_ix.response.is_done.configure_mock(return_value=True)
    )
    await view.handle_modal_mutation_refresh(
        self_warn_ix,  # type: ignore[arg-type]
        UpdatePartySelfResult(
            party=party,
            member=party.members[0],
            upgraded=False,
            bio_changed=True,
            changed=True,
            role_warnings=("expired_role_unassign_missing_permissions",),
        ),
    )
    self_warn_ix.followup.send.assert_awaited_once()
    assert "expired temporary member(s)" in self_warn_ix.followup.send.call_args.args[0]


async def test_party_info_view_handle_child_self_updated_refreshes_info_and_members_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    party = _make_party()
    assert party.id is not None
    updated_member = make_party_member(user_id=100, joined_at=party.created_at, bio="New Bio")
    updated_party = _copy_party(party, members=(updated_member,))
    updated_summary = build_party_summary(party=updated_party)
    self_result = UpdatePartySelfResult(
        party=updated_party,
        member=updated_member,
        upgraded=False,
        bio_changed=True,
        changed=True,
    )

    parent_msg = SimpleNamespace(id=950, edit=AsyncMock())
    view = PartyInfoView(
        view_ctx=ViewContext(author_id=100),
        summary=build_party_summary(party=party),
        display_names={"100": "Alice"},
    )
    view.message = parent_msg  # type: ignore[assignment]

    # 1. Info mode refreshes summary and edits parent message silently (no followup on child interaction).
    monkeypatch.setattr(
        info_module,
        "load_party_info_card",
        AsyncMock(return_value=PartyInfoCardData(summary=updated_summary, display_names={"100": "Alice"})),
    )
    child_ix = _make_interaction(user_id=100, message=None)
    await view.handle_child_self_updated(child_ix, self_result)  # type: ignore[arg-type]
    _assert_non_pinging_view_edit(parent_msg.edit, view)
    child_ix.followup.send.assert_not_awaited()
    child_ix.response.send_message.assert_not_awaited()

    # 2. Members mode refreshes members page (reflecting updated bio) and edits parent message silently.
    parent_msg.edit.reset_mock()
    members_page = PartyMembersPage(members=(updated_member,), page=0, page_size=15, total_count=1, total_pages=1)
    view.set_members_page_data(summary=build_party_summary(party=party), members_page=members_page)
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(
            return_value=PartyMembersViewData(
                summary=updated_summary,
                page=members_page,
                display_names={"100": "Alice"},
            )
        ),
    )
    await view.handle_child_self_updated(child_ix, self_result)  # type: ignore[arg-type]
    assert "New Bio" in _collect_text(view.container)
    _assert_non_pinging_view_edit(parent_msg.edit, view)

    # 3. Transient DB error logs and swallows without mutating parent or sending notices.
    parent_msg.edit.reset_mock()
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(side_effect=DatabaseUnavailableError("down")),
    )
    await view.handle_child_self_updated(child_ix, self_result)  # type: ignore[arg-type]
    parent_msg.edit.assert_not_awaited()
    child_ix.followup.send.assert_not_awaited()

    # 4. PARTY_NOT_FOUND transitions parent to deleted layout and stops it silently.
    monkeypatch.setattr(
        info_module,
        "load_party_members_page",
        AsyncMock(side_effect=PartyError.not_found(party_id=str(party.id))),
    )
    await view.handle_child_self_updated(child_ix, self_result)  # type: ignore[arg-type]
    assert view.is_finished() is True
    assert "Party Deleted" in _collect_text(view.container)
    _assert_non_pinging_view_edit(parent_msg.edit, view)
    child_ix.followup.send.assert_not_awaited()


async def test_party_info_view_renders_channel_section_in_info_mode_only() -> None:
    party_without_channel = _make_party()
    party_with_channel = _copy_party(party_without_channel, channel_id=987654321012345678)
    uncached_guild = SimpleNamespace(
        id=1,
        get_member=MagicMock(return_value=None),
        get_role=MagicMock(return_value=None),
        get_channel_or_thread=MagicMock(return_value=None),
    )

    # Without channel_id, the ### Channel section is omitted entirely.
    unset_view = await PartyInfoView.from_party(
        view_ctx=ViewContext(author_id=100, guild=uncached_guild),  # type: ignore[arg-type]
        party=party_without_channel,
        fallback_user=SimpleNamespace(id=100, display_name="Alice"),  # type: ignore[arg-type]
    )
    assert "### Channel" not in _collect_text(unset_view.container)
    assert [type(child) for child in unset_view.container.children] == [
        discord.ui.TextDisplay,
        discord.ui.Separator,
        discord.ui.TextDisplay,
        discord.ui.Separator,
        discord.ui.ActionRow,
    ]

    # With channel_id, ### Channel renders natively below the top separator and above ### Leaders.
    set_view = await PartyInfoView.from_party(
        view_ctx=ViewContext(author_id=100, guild=uncached_guild),  # type: ignore[arg-type]
        party=party_with_channel,
        fallback_user=SimpleNamespace(id=100, display_name="Alice"),  # type: ignore[arg-type]
    )
    uncached_guild.get_channel_or_thread.assert_not_called()
    children = list(set_view.container.children)
    assert [type(child) for child in children] == [
        discord.ui.TextDisplay,
        discord.ui.Separator,
        discord.ui.TextDisplay,
        discord.ui.TextDisplay,
        discord.ui.Separator,
        discord.ui.ActionRow,
    ]
    assert isinstance(children[2], discord.ui.TextDisplay)
    assert children[2].content == "### Channel\n<#987654321012345678>"
    assert isinstance(children[3], discord.ui.TextDisplay)
    assert children[3].content.startswith("### Leaders\n")

    # Switching to Members mode omits ### Channel so the 15-member roster remains compact.
    members_page = PartyMembersPage(
        members=tuple(party_with_channel.members),
        page=0,
        page_size=15,
        total_count=1,
        total_pages=1,
    )
    set_view.set_members_page_data(
        summary=build_party_summary(party=party_with_channel),
        members_page=members_page,
    )
    assert "### Channel" not in _collect_text(set_view.container)
    assert "<#987654321012345678>" not in _collect_text(set_view.container)

    # Returning to Info mode restores ### Channel when set and removes it when cleared.
    set_view.set_summary_data(summary=build_party_summary(party=party_with_channel))
    assert "### Channel\n<#987654321012345678>" in _collect_text(set_view.container)

    # Timeout in Info mode preserves ### Channel while disabling action buttons.
    card_msg = SimpleNamespace(id=955, edit=AsyncMock())
    set_view.message = card_msg  # type: ignore[assignment]
    await set_view.on_timeout()
    assert "### Channel\n<#987654321012345678>" in _collect_text(set_view.container)
    assert all(btn.disabled for btn in _collect_action_buttons(set_view.container))
    _assert_non_pinging_view_edit(card_msg.edit, set_view)

    set_view.set_summary_data(summary=build_party_summary(party=party_without_channel))
    assert "### Channel" not in _collect_text(set_view.container)
    unset_view.stop()
    set_view.stop()
