from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.classicrank.types import ClassicRankCharacter
from data.user_characters.models import UserCharacter
from services.classicrank.constants import CLASSICRANK_LIST_SOURCE_FOOTER
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import ClassicRankLookupResult, ClassicRankLookupSource
from services.common import BlockedRoleRestriction, TimeoutRestriction
from services.user_characters.types import ServerCharacterEntry, ServerCharactersSnapshot
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from views import common as common_views
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, ViewContext, format_timeout_notice
from views.roster import (
    MAX_ROSTER_SELECT_OPTIONS,
    CharacterRosterEntry,
    CharacterRosterView,
)
from views.user_characters.character_view import CharacterView
from views.user_characters.formatting import (
    SERVER_CHARACTERS_EMPTY_MESSAGE,
    SERVER_CHARACTERS_LIST_TITLE,
    format_classicrank_error_message,
)
from views.user_characters.list_view import ServerCharactersListView, build_server_characters_list_view


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _collect_action_rows(container: discord.ui.Container) -> list[discord.ui.ActionRow]:
    return [child for child in container.children if isinstance(child, discord.ui.ActionRow)]


def _make_interaction(
    *,
    guild_id: int = 111,
    user_id: int = 222,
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
        delete_original_response=AsyncMock(),
    )


def _make_snapshot(*, count: int) -> ServerCharactersSnapshot:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    return ServerCharactersSnapshot(
        server_id=111,
        entries=tuple(
            ServerCharacterEntry(
                user_id=100 + i,
                display_name=f"Player{i}",
                character=UserCharacter(
                    id=i,
                    user_id=100 + i,
                    name=f"Char{i}",
                    normalized_name=f"char{i}",
                    created_at=t0,
                ),
                classicrank_character=ClassicRankCharacter(
                    world="windia",
                    name=f"Char{i}",
                    display_name=f"Char{i}",
                    level=200 - i,
                    job="Hero",
                    fame=10,
                ),
            )
            for i in range(1, count + 1)
        ),
    )


async def test_build_server_characters_list_view_empty_single_and_paginated() -> None:
    view_ctx = ViewContext(author_id=222, embed_color=0x336699)
    empty_view = build_server_characters_list_view(
        view_ctx=view_ctx,
        snapshot=ServerCharactersSnapshot(server_id=111, entries=()),
    )
    assert isinstance(empty_view, ServerCharactersListView)
    assert isinstance(empty_view, CharacterRosterView)
    assert empty_view.character_select.has_options is False
    assert empty_view.is_finished() is True
    assert empty_view.container.accent_color == 0x336699
    assert _collect_action_rows(empty_view.container) == []
    empty_text = _collect_text(empty_view.container)
    assert SERVER_CHARACTERS_LIST_TITLE in empty_text
    assert SERVER_CHARACTERS_EMPTY_MESSAGE in empty_text
    assert CLASSICRANK_LIST_SOURCE_FOOTER not in empty_text
    assert "\u2014" not in empty_text

    # Page size > 25 is rejected because Discord Select supports at most 25 options.
    with pytest.raises(ValueError, match=f"page_size cannot exceed {MAX_ROSTER_SELECT_OPTIONS}"):
        build_server_characters_list_view(
            view_ctx=view_ctx,
            snapshot=_make_snapshot(count=1),
            page_size=MAX_ROSTER_SELECT_OPTIONS + 1,
        )

    # Single-page non-empty view has select dropdown, no pagination buttons, and stays active until timeout.
    single_msg = MagicMock(spec=discord.Message, id=777, edit=AsyncMock())
    single_view = build_server_characters_list_view(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=2),
    )
    single_view.message = single_msg
    try:
        assert single_view.total_pages == 1
        assert single_view.is_finished() is False
        assert single_view.character_select is not None
        assert single_view.character_select.disabled is False
        single_rows = _collect_action_rows(single_view.container)
        assert len(single_rows) == 1
        assert list(single_rows[0].children) == [single_view.character_select]
        assert [opt.label for opt in single_view.character_select.options] == [
            "#1 Char1 • Hero Lv. 199",
            "#2 Char2 • Hero Lv. 198",
        ]
        assert [opt.description for opt in single_view.character_select.options] == ["Player1", "Player2"]
        assert [opt.value for opt in single_view.character_select.options] == ["0", "1"]

        await single_view.on_timeout()
        assert single_view.character_select.disabled is True
        single_msg.edit.assert_awaited_once()
    finally:
        single_view.stop()

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    entries = (
        ServerCharacterEntry(
            user_id=100,
            display_name="Alice",
            character=UserCharacter(id=1, user_id=100, name="HeroMain", normalized_name="heromain", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="HeroMain",
                display_name="HeroMain",
                level=180,
                job="Hero",
                fame=10,
            ),
        ),
        ServerCharacterEntry(
            user_id=200,
            display_name="Bob",
            character=UserCharacter(id=2, user_id=200, name="BishopMain", normalized_name="bishopmain", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="BishopMain",
                display_name="BishopMain",
                level=150,
                job="Bishop",
                fame=5,
            ),
        ),
        ServerCharacterEntry(
            user_id=100,
            display_name="Alice",
            character=UserCharacter(id=3, user_id=100, name="PriestAlt", normalized_name="priestalt", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="PriestAlt",
                display_name="PriestAlt",
                level=120,
                job="Priest",
                fame=2,
            ),
        ),
        ServerCharacterEntry(
            user_id=300,
            display_name="Cara",
            character=UserCharacter(id=4, user_id=300, name="Unscanned", normalized_name="unscanned", created_at=t0),
            classicrank_character=None,
        ),
    )
    populated_view = build_server_characters_list_view(
        view_ctx=ViewContext(
            author_id=222,
            embed_color=0x336699,
            guild=SimpleNamespace(id=111, name="[Windia]*\x07\nGuild"),  # type: ignore[arg-type]
        ),
        snapshot=ServerCharactersSnapshot(server_id=111, entries=entries),
        page_size=2,
    )
    try:
        assert populated_view.total_pages == 2
        assert populated_view.is_finished() is False
        assert populated_view.character_select is not None
        rows = _collect_action_rows(populated_view.container)
        assert len(rows) == 2
        # Select dropdown sits above pagination controls.
        assert list(rows[0].children) == [populated_view.character_select]
        assert list(rows[1].children) == [populated_view.prev_button, populated_view.next_button]

        page0_text = _collect_text(populated_view.container)
        assert "## \\[Windia\\]\\* Guild" in page0_text
        assert SERVER_CHARACTERS_LIST_TITLE not in page0_text
        assert (
            "`\u00a01` **HeroMain** • Hero Lv. 180\n"
            "`\u00a0\u00a0` <@100>\n"
            "`\u00a02` **BishopMain** • Bishop Lv. 150\n"
            "`\u00a0\u00a0` <@200>"
        ) in page0_text
        assert "Page 1 of 2 • 4 characters" in page0_text
        assert CLASSICRANK_LIST_SOURCE_FOOTER in page0_text
        assert [opt.label for opt in populated_view.character_select.options] == [
            "#1 HeroMain • Hero Lv. 180",
            "#2 BishopMain • Bishop Lv. 150",
        ]
        assert [opt.value for opt in populated_view.character_select.options] == ["0", "1"]
        assert "\u2014" not in page0_text

        populated_view.set_page(page=1)
        page1_text = _collect_text(populated_view.container)
        assert "## \\[Windia\\]\\* Guild" in page1_text
        assert (
            "`\u00a03` **PriestAlt** • Priest Lv. 120\n"
            "`\u00a0\u00a0` <@100>\n"
            "`\u00a04` **Unscanned**\n"
            "`\u00a0\u00a0` <@300>"
        ) in page1_text
        assert "Page 2 of 2 • 4 characters" in page1_text
        assert [opt.label for opt in populated_view.character_select.options] == [
            "#3 PriestAlt • Priest Lv. 120",
            "#4 Unscanned",
        ]
        assert [opt.value for opt in populated_view.character_select.options] == ["2", "3"]
        assert "\u2014" not in page1_text
    finally:
        populated_view.stop()

    # Worst-case full 15-entry page remains under Discord's 4000-char LayoutView limit.
    worst_entries = tuple(
        CharacterRosterEntry(
            user_id=100_000_000_000_000_000 + i,
            display_name="*" * 32,
            character_name="*" * 25,
            character_job="*" * 80,
            character_level=200,
        )
        for i in range(15)
    )
    worst_view = ServerCharactersListView(
        view_ctx=view_ctx,
        header_text="## Server Characters",
        entries=worst_entries,
    )
    try:
        assert worst_view.content_length() < 4000
    finally:
        worst_view.stop()


def _assert_reset_edit(*, edit_mock: AsyncMock, view: ServerCharactersListView) -> None:
    edit_mock.assert_awaited_once()
    assert edit_mock.await_args is not None
    kwargs = edit_mock.await_args.kwargs
    assert kwargs["view"] is view
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()


async def test_server_characters_list_view_select_callback_and_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view_ctx = ViewContext(author_id=222, embed_color=0xABCDEF)
    snapshot = _make_snapshot(count=16)
    list_msg = MagicMock(spec=discord.Message, id=888, edit=AsyncMock())
    view = build_server_characters_list_view(view_ctx=view_ctx, snapshot=snapshot, page_size=15)
    view.message = list_msg

    try:
        assert view.character_select is not None
        select = view.character_select

        # Non-caller rejected before deferring.
        other_inter = _make_interaction(user_id=999)
        select._values = ["0"]
        await select.callback(other_inter)  # type: ignore[arg-type]
        other_inter.response.send_message.assert_awaited_once_with(CALLER_ONLY_USER_CONTROL_ERROR, ephemeral=True)
        other_inter.response.defer.assert_not_awaited()

        # Blocked role & timeout restrictions rejected via deferred ephemeral cleanup.
        monkeypatch.setattr(
            common_views,
            "check_user_restriction",
            AsyncMock(return_value=BlockedRoleRestriction()),
        )
        blocked_inter = _make_interaction(user_id=222)
        select._values = ["0"]
        await select.callback(blocked_inter)  # type: ignore[arg-type]
        blocked_inter.response.defer.assert_awaited_once_with(thinking=True)
        blocked_inter.delete_original_response.assert_awaited_once()
        blocked_inter.followup.send.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)

        expires_at = datetime(2026, 12, 16, 18, 0, tzinfo=UTC) + timedelta(hours=2)
        monkeypatch.setattr(
            common_views,
            "check_user_restriction",
            AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
        )
        timeout_inter = _make_interaction(user_id=222)
        select._values = ["0"]
        await select.callback(timeout_inter)  # type: ignore[arg-type]
        timeout_inter.followup.send.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )

        # Authorized caller selects Char1 -> sends CharacterView publicly and resets list selection.
        monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
        lookup_result = ClassicRankLookupResult(
            character=ClassicRankCharacter(
                world="windia",
                name="Char1",
                display_name="Char1",
                level=199,
                job="Hero",
                fame=10,
                profile_url="https://classicrank.com/user/windia/Char1",
            ),
            fetched_at=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
            source=ClassicRankLookupSource.API,
        )
        ok_inter = _make_interaction(user_id=222)
        select._values = ["0"]
        with patch(
            "views.user_characters.character_view.lookup_classicrank_character",
            new=AsyncMock(return_value=lookup_result),
        ) as mock_lookup:
            await select.callback(ok_inter)  # type: ignore[arg-type]

        mock_lookup.assert_awaited_once_with(name="Char1")
        ok_inter.response.defer.assert_awaited_once_with(thinking=True)
        send_kwargs = ok_inter.followup.send.await_args.kwargs
        assert isinstance(send_kwargs["view"], CharacterView)
        assert send_kwargs["view"].result is lookup_result
        assert send_kwargs["view"].embed_color == 0xABCDEF
        assert send_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
        _assert_reset_edit(edit_mock=list_msg.edit, view=view)

        # ClassicRankError (e.g., NOT_FOUND / UPSTREAM_UNAVAILABLE) sends ephemeral followup notice + resets selection.
        list_msg.edit.reset_mock()
        not_found_err = ClassicRankError.not_found(name="Char1", world="windia")
        err_inter = _make_interaction(user_id=222)
        select._values = ["0"]
        with patch(
            "views.user_characters.character_view.lookup_classicrank_character",
            new=AsyncMock(side_effect=not_found_err),
        ):
            await select.callback(err_inter)  # type: ignore[arg-type]
        err_inter.delete_original_response.assert_awaited_once()
        err_inter.followup.send.assert_awaited_once_with(
            format_classicrank_error_message(error=not_found_err),
            ephemeral=True,
        )
        _assert_reset_edit(edit_mock=list_msg.edit, view=view)

        # Unexpected exception sends GENERIC_ERROR ephemerally + resets selection.
        list_msg.edit.reset_mock()
        crash_inter = _make_interaction(user_id=222)
        select._values = ["0"]
        with patch(
            "views.user_characters.character_view.lookup_classicrank_character",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ):
            await select.callback(crash_inter)  # type: ignore[arg-type]
        crash_inter.delete_original_response.assert_awaited_once()
        crash_inter.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        _assert_reset_edit(edit_mock=list_msg.edit, view=view)

        # Concurrent page change during async authorization still resolves the snapshotted selection.
        list_msg.edit.reset_mock()

        async def _flip_page_during_auth(*_args: object, **_kwargs: object) -> None:
            view.set_page(page=1)
            return None

        monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(side_effect=_flip_page_during_auth))
        race_inter = _make_interaction(user_id=222)
        select._values = ["0"]
        with patch(
            "views.user_characters.character_view.lookup_classicrank_character",
            new=AsyncMock(return_value=lookup_result),
        ) as mock_race_lookup:
            await select.callback(race_inter)  # type: ignore[arg-type]
        mock_race_lookup.assert_awaited_once_with(name="Char1")
        _assert_reset_edit(edit_mock=list_msg.edit, view=view)

        # Reset still runs in finally if followup.send raises.
        view.set_page(page=0)
        monkeypatch.setattr(common_views, "check_user_restriction", AsyncMock(return_value=None))
        list_msg.edit.reset_mock()
        send_fail_inter = _make_interaction(user_id=222)
        send_fail_inter.followup.send = AsyncMock(side_effect=RuntimeError("send failed"))
        select._values = ["0"]
        with (
            patch(
                "views.user_characters.character_view.lookup_classicrank_character",
                new=AsyncMock(return_value=lookup_result),
            ),
            pytest.raises(RuntimeError, match="send failed"),
        ):
            await select.callback(send_fail_inter)  # type: ignore[arg-type]
        _assert_reset_edit(edit_mock=list_msg.edit, view=view)

        # Timeout disables both select and pagination buttons.
        list_msg.edit.reset_mock()
        await view.on_timeout()
        assert select.disabled is True
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is True
        list_msg.edit.assert_awaited_once()
    finally:
        view.stop()
