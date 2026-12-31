import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from services.common import BlockedRoleRestriction, TimeoutRestriction
from services.errors import AdminPermissionError
from services.user_characters.types import (
    UnregisteredServerMemberEntry,
    UnregisteredServerMembersSnapshot,
)
from utils.constants import ADMIN_PERMISSION_ERROR, BOT_ACCESS_DENIED_ERROR
from views import interaction_auth
from views.context import ViewContext
from views.formatting import format_timeout_notice
from views.interaction_auth import CALLER_ONLY_CONTROL_ERROR
from views.roster import ROSTER_INDEX_PAD_CHAR
from views.user_characters import noreg_view as noreg_view_module
from views.user_characters.formatting import (
    UNREGISTERED_MEMBERS_INCOMPLETE_NOTICE,
    UNREGISTERED_MEMBERS_LIST_TITLE,
    UNREGISTERED_MEMBERS_PAGE_SIZE,
)
from views.user_characters.noreg_view import UnregisteredMembersListView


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
    guild_id: int = 111,
    user_id: int = 222,
    message: object | None = None,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, get_member=MagicMock(return_value=None))
    user = SimpleNamespace(id=user_id, display_name="Admin")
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
        delete_original_response=AsyncMock(),
    )


def _make_snapshot(
    *,
    count: int,
    role_id: int | None = None,
    eligible_member_count: int | None = None,
    member_cache_incomplete: bool = False,
) -> UnregisteredServerMembersSnapshot:
    entries = tuple(
        UnregisteredServerMemberEntry(user_id=100_000_000_000_000_000 + i, display_name=f"Member{i}")
        for i in range(1, count + 1)
    )
    resolved_eligible = eligible_member_count if eligible_member_count is not None else count
    return UnregisteredServerMembersSnapshot(
        server_id=111,
        entries=entries,
        role_id=role_id,
        eligible_member_count=resolved_eligible,
        member_cache_incomplete=member_cache_incomplete,
    )


async def test_noreg_view_validation_empty_single_and_worst_case() -> None:
    view_ctx = ViewContext(author_id=222, embed_color=0x336699)

    for bad_size in (0, -1, True):
        with pytest.raises(ValueError, match="page_size must be a positive integer"):
            UnregisteredMembersListView(
                view_ctx=view_ctx,
                snapshot=_make_snapshot(count=0),
                page_size=bad_size,
            )

    # Empty states distinguish 0 eligible members from all registered, with and without a role filter.
    for role_id, eligible, expected_empty in (
        (None, 0, "No members found in this server."),
        (500, 0, "No members have <@&500>."),
        (None, 3, "All server members have registered a character."),
        (500, 3, "All members with <@&500> have registered a character."),
    ):
        empty_view = UnregisteredMembersListView(
            view_ctx=view_ctx,
            snapshot=_make_snapshot(count=0, role_id=role_id, eligible_member_count=eligible),
        )
        assert empty_view.total_count == 0
        assert empty_view.total_pages == 1
        assert empty_view.is_finished() is True
        assert empty_view.container.accent_color == 0x336699
        assert _collect_action_buttons(empty_view.container) == []
        text = _collect_text(empty_view.container)
        assert UNREGISTERED_MEMBERS_LIST_TITLE in text
        if role_id is not None:
            assert f"-# Role: <@&{role_id}>" in text
        assert expected_empty in text
        assert "\u2014" not in text

    # Singular and plural single-page views stop listening immediately and omit pagination buttons.
    singular_view = UnregisteredMembersListView(view_ctx=view_ctx, snapshot=_make_snapshot(count=1))
    assert singular_view.is_finished() is True
    assert _collect_action_buttons(singular_view.container) == []
    singular_text = _collect_text(singular_view.container)
    assert "-# 1 member" in singular_text
    assert f"`{ROSTER_INDEX_PAD_CHAR}1` [Member1](https://discord.com/users/100000000000000001)" in singular_text

    full_page_view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=UNREGISTERED_MEMBERS_PAGE_SIZE, role_id=500),
    )
    assert full_page_view.total_pages == 1
    assert full_page_view.is_finished() is True
    assert _collect_action_buttons(full_page_view.container) == []
    full_page_text = _collect_text(full_page_view.container)
    assert f"-# {UNREGISTERED_MEMBERS_PAGE_SIZE} members" in full_page_text
    assert full_page_view.content_length() < 4000
    assert "\u2014" not in full_page_text

    # Incomplete member cache shows a caveat subtext line and cached wording for empty states.
    for role_id, eligible, expected_empty in (
        (None, 0, "Could not load the server member list right now. Please try again shortly."),
        (500, 0, "No cached members have <@&500>."),
        (None, 3, "All cached server members have registered a character."),
        (500, 3, "All cached members with <@&500> have registered a character."),
    ):
        incomplete_empty = UnregisteredMembersListView(
            view_ctx=view_ctx,
            snapshot=_make_snapshot(
                count=0,
                role_id=role_id,
                eligible_member_count=eligible,
                member_cache_incomplete=True,
            ),
        )
        incomplete_text = _collect_text(incomplete_empty.container)
        assert f"-# Note: {UNREGISTERED_MEMBERS_INCOMPLETE_NOTICE}" in incomplete_text
        assert expected_empty in incomplete_text
        assert "\u2014" not in incomplete_text

    # Worst-case 25-entry page with max uint64 snowflakes, escaped 32-char names, long role filter, and cache notice.
    max_snowflake = 18_446_744_073_709_551_615
    worst_view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=UnregisteredServerMembersSnapshot(
            server_id=111,
            entries=tuple(
                UnregisteredServerMemberEntry(
                    user_id=max_snowflake - i,
                    display_name="*" * 32,
                )
                for i in range(UNREGISTERED_MEMBERS_PAGE_SIZE)
            ),
            role_id=max_snowflake,
            eligible_member_count=100,
            member_cache_incomplete=True,
        ),
    )
    worst_text = _collect_text(worst_view.container)
    assert f"-# Note: {UNREGISTERED_MEMBERS_INCOMPLETE_NOTICE}" in worst_text
    assert f"https://discord.com/users/{max_snowflake})" in worst_text
    assert f"<@{max_snowflake}>" not in worst_text
    assert worst_view.content_length() < 4000


async def test_noreg_view_pagination_admin_guards_and_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view_ctx = ViewContext(author_id=222, embed_color=0xABCDEF)
    view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=51, role_id=500),
        is_ephemeral=False,
    )
    try:
        assert view.total_pages == 3
        assert view.page == 0
        assert view.is_finished() is False
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is False
        assert _collect_action_buttons(view.container) == [view.prev_button, view.next_button]

        page0_text = _collect_text(view.container)
        assert "Page 1 of 3 • 51 members" in page0_text
        assert f"`{ROSTER_INDEX_PAD_CHAR}1` [Member1](https://discord.com/users/100000000000000001)" in page0_text
        assert "`25` [Member25](https://discord.com/users/100000000000000025)" in page0_text
        assert "https://discord.com/users/100000000000000026" not in page0_text

        # Non-caller rejected before deferring.
        other_inter = _make_interaction(user_id=999)
        await view.next_button.callback(other_inter)  # type: ignore[arg-type]
        other_inter.response.send_message.assert_awaited_once_with(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)
        other_inter.response.defer.assert_not_awaited()
        assert view.page == 0

        # Blocked role & active timeout restrictions rejected via deferred ephemeral notice.
        monkeypatch.setattr(
            interaction_auth, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction())
        )
        blocked_inter = _make_interaction(user_id=222)
        await view.next_button.callback(blocked_inter)  # type: ignore[arg-type]
        blocked_inter.followup.send.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)

        expires_at = datetime(2026, 12, 20, 18, 0, tzinfo=UTC) + timedelta(hours=1)
        monkeypatch.setattr(
            interaction_auth,
            "check_user_restriction",
            AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
        )
        timeout_inter = _make_interaction(user_id=222)
        await view.next_button.callback(timeout_inter)  # type: ignore[arg-type]
        timeout_inter.followup.send.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )

        # Demoted admin rejected after deferring with ADMIN_PERMISSION_ERROR.
        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
        monkeypatch.setattr(
            interaction_auth,
            "authorize_server_admin",
            AsyncMock(side_effect=AdminPermissionError()),
        )
        demoted_inter = _make_interaction(user_id=222)
        await view.next_button.callback(demoted_inter)  # type: ignore[arg-type]
        demoted_inter.followup.send.assert_awaited_once_with(ADMIN_PERMISSION_ERROR, ephemeral=True)
        assert view.page == 0

        # Authorized admin navigation: noop boundary click does not edit.
        monkeypatch.setattr(interaction_auth, "authorize_server_admin", AsyncMock(return_value=SimpleNamespace()))
        noop_inter = _make_interaction(user_id=222)
        await view.prev_button.callback(noop_inter)  # type: ignore[arg-type]
        noop_inter.response.defer.assert_awaited_once()
        noop_inter.edit_original_response.assert_not_awaited()

        msg_obj = SimpleNamespace(id=555, edit=AsyncMock())
        next_inter = _make_interaction(user_id=222, message=msg_obj)
        await view.next_button.callback(next_inter)  # type: ignore[arg-type]
        assert view.message is msg_obj
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is False
        edit_kwargs = next_inter.edit_original_response.await_args.kwargs
        assert edit_kwargs["view"] is view
        assert edit_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
        page1_text = _collect_text(view.container)
        assert "Page 2 of 3 • 51 members" in page1_text
        assert "`26` [Member26](https://discord.com/users/100000000000000026)" in page1_text
        assert "`50` [Member50](https://discord.com/users/100000000000000050)" in page1_text

        next_inter_2 = _make_interaction(user_id=222)
        await view.next_button.callback(next_inter_2)  # type: ignore[arg-type]
        assert view.page == 2
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        assert "`51` [Member51](https://discord.com/users/100000000000000051)" in _collect_text(view.container)

        prev_inter = _make_interaction(user_id=222)
        await view.prev_button.callback(prev_inter)  # type: ignore[arg-type]
        assert view.page == 1

        await view.on_timeout()
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is True
        msg_obj.edit.assert_awaited_once()
    finally:
        view.stop()

    # 3-digit index padding on page boundary crossing 100.
    hundred_view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=101),
        is_ephemeral=True,
    )
    try:
        hundred_view.set_page(page=3)
        page3_text = _collect_text(hundred_view.container)
        assert f"`{ROSTER_INDEX_PAD_CHAR}76` [Member76](https://discord.com/users/100000000000000076)" in page3_text
        assert "`100` [Member100](https://discord.com/users/100000000000000100)" in page3_text
        hundred_view.set_page(page=4)
        page4_text = _collect_text(hundred_view.container)
        assert "`101` [Member101](https://discord.com/users/100000000000000101)" in page4_text
    finally:
        hundred_view.stop()

    # Ephemeral timeout edits original response.
    eph_inter = _make_interaction(user_id=222)
    eph_view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=26),
        is_ephemeral=True,
        interaction=eph_inter,  # type: ignore[arg-type]
    )
    try:
        await eph_view.on_timeout()
        eph_inter.edit_original_response.assert_awaited_once()
        assert eph_view.prev_button.disabled is True
        assert eph_view.next_button.disabled is True
    finally:
        eph_view.stop()


async def test_noreg_view_pagination_ignores_click_after_timeout_during_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view_ctx = ViewContext(author_id=222, embed_color=0xABCDEF)
    view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=30),
        is_ephemeral=True,
    )
    try:

        async def _timeout_during_auth(**_kwargs: object) -> bool:
            view.disable_all()
            return True

        monkeypatch.setattr(noreg_view_module, "defer_and_authorize_admin_interaction", _timeout_during_auth)
        inter = _make_interaction(user_id=222)
        await view.next_button.callback(inter)  # type: ignore[arg-type]
        assert view.page == 0
        inter.edit_original_response.assert_not_awaited()
    finally:
        view.stop()

    # Stopping the view (is_finished() == True) during auth also skips page mutation and editing.
    stopped_view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=30),
        is_ephemeral=True,
    )
    try:

        async def _stop_during_auth(**_kwargs: object) -> bool:
            stopped_view.stop()
            return True

        monkeypatch.setattr(noreg_view_module, "defer_and_authorize_admin_interaction", _stop_during_auth)
        inter = _make_interaction(user_id=222)
        await stopped_view.next_button.callback(inter)  # type: ignore[arg-type]
        assert stopped_view.page == 0
        inter.edit_original_response.assert_not_awaited()
    finally:
        stopped_view.stop()


async def test_noreg_view_on_timeout_waits_for_inflight_pagination_edit_and_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view_ctx = ViewContext(author_id=222, embed_color=0xABCDEF)
    inter = _make_interaction(user_id=222)
    inter.response.is_done.return_value = True
    view = UnregisteredMembersListView(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=30),
        is_ephemeral=True,
        interaction=inter,  # type: ignore[arg-type]
    )
    edit_started = asyncio.Event()
    allow_edit_finish = asyncio.Event()
    edit_events: list[tuple[str, bool, bool]] = []

    async def _controlled_edit(**kwargs: object) -> None:
        rendered_view = kwargs["view"]
        assert isinstance(rendered_view, UnregisteredMembersListView)
        label = "timeout" if rendered_view._disabled else "page"
        edit_events.append((label, rendered_view.prev_button.disabled, rendered_view.next_button.disabled))
        if label == "page":
            edit_started.set()
            await allow_edit_finish.wait()

    inter.edit_original_response = AsyncMock(side_effect=_controlled_edit)
    monkeypatch.setattr(noreg_view_module, "defer_and_authorize_admin_interaction", AsyncMock(return_value=True))

    try:
        page_task = asyncio.create_task(view.next_button.callback(inter))  # type: ignore[arg-type]
        await edit_started.wait()

        # Start on_timeout() while the pagination edit holds _page_lock; it must wait before editing.
        timeout_task = asyncio.create_task(view.on_timeout())
        await asyncio.sleep(0)
        assert edit_events == [("page", False, True)]
        assert view._disabled is False

        allow_edit_finish.set()
        await asyncio.gather(page_task, timeout_task)

        assert edit_events == [
            ("page", False, True),
            ("timeout", True, True),
        ]
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is True
    finally:
        view.stop()
