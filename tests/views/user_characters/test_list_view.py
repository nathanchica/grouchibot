from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from data.classicrank.constants import CLASSICRANK_JOB_FAMILIES
from data.classicrank.types import ClassicRankCharacter
from data.user_characters.models import UserCharacter
from services.classicrank.constants import CLASSICRANK_LIST_SOURCE_FOOTER
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import ClassicRankLookupResult, ClassicRankLookupSource
from services.common import BlockedRoleRestriction, TimeoutRestriction
from services.user_characters.types import ServerCharacterEntry, ServerCharactersSnapshot
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from views import interaction_auth
from views.context import ViewContext
from views.formatting import format_timeout_notice
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR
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
    format_server_characters_empty_text,
)
from views.user_characters.list_view import (
    SERVER_CHARACTERS_JOB_SELECT_PLACEHOLDER,
    SERVER_CHARACTERS_ROLE_SELECT_PLACEHOLDER,
    ServerCharactersJobSelect,
    ServerCharactersListView,
    ServerCharactersRoleSelect,
    build_server_characters_list_view,
)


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
    guild: object | None = None,
) -> SimpleNamespace:
    resolved_guild = (
        guild if guild is not None else SimpleNamespace(id=guild_id, get_member=MagicMock(return_value=None))
    )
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
        guild=resolved_guild,
        user=user,
        client=SimpleNamespace(get_user=MagicMock(return_value=None)),
        message=message,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
        delete_original_response=AsyncMock(),
    )


def _make_role(
    *,
    role_id: int,
    guild_id: int = 111,
    is_default: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=role_id,
        guild=SimpleNamespace(id=guild_id),
        is_default=lambda: is_default,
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

    # Single-page non-empty view has role filter, job filter, and character select; no pagination buttons.
    single_msg = MagicMock(spec=discord.Message, id=777, edit=AsyncMock())
    single_view = build_server_characters_list_view(
        view_ctx=view_ctx,
        snapshot=_make_snapshot(count=2),
    )
    single_view.message = single_msg
    try:
        assert single_view.total_pages == 1
        assert single_view.is_finished() is False
        assert isinstance(single_view.role_select, ServerCharactersRoleSelect)
        assert single_view.role_select.placeholder == SERVER_CHARACTERS_ROLE_SELECT_PLACEHOLDER
        assert single_view.role_select.min_values == 0
        assert single_view.role_select.max_values == 1
        assert single_view.role_select.disabled is False
        assert isinstance(single_view.job_select, ServerCharactersJobSelect)
        assert single_view.job_select.placeholder == SERVER_CHARACTERS_JOB_SELECT_PLACEHOLDER
        assert single_view.job_select.min_values == 0
        assert single_view.job_select.max_values == 1
        assert single_view.job_select.required is False
        assert single_view.job_select.disabled is False
        assert [opt.label for opt in single_view.job_select.options] == list(CLASSICRANK_JOB_FAMILIES)
        assert [opt.value for opt in single_view.job_select.options] == list(CLASSICRANK_JOB_FAMILIES)
        assert all(opt.default is False for opt in single_view.job_select.options)
        assert single_view.character_select is not None
        assert single_view.character_select.disabled is False
        single_rows = _collect_action_rows(single_view.container)
        assert len(single_rows) == 3
        assert list(single_rows[0].children) == [single_view.role_select]
        assert list(single_rows[1].children) == [single_view.job_select]
        assert list(single_rows[2].children) == [single_view.character_select]
        assert [opt.label for opt in single_view.character_select.options] == [
            "#1 Char1 • Hero Lv. 199",
            "#2 Char2 • Hero Lv. 198",
        ]
        assert [opt.description for opt in single_view.character_select.options] == ["Player1", "Player2"]
        assert [opt.value for opt in single_view.character_select.options] == ["0", "1"]

        await single_view.on_timeout()
        assert single_view.role_select.disabled is True
        assert single_view.job_select.disabled is True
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
        assert len(rows) == 4
        # Role filter, job filter, character select dropdown, then pagination controls at the bottom.
        assert list(rows[0].children) == [populated_view.role_select]
        assert list(rows[1].children) == [populated_view.job_select]
        assert list(rows[2].children) == [populated_view.character_select]
        assert list(rows[3].children) == [populated_view.prev_button, populated_view.next_button]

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
        assert worst_view.total_count == 15
        assert worst_view.content_length() < 4000
        # Also stays under 4000 characters with a role filter subtext line applied.
        worst_guild = SimpleNamespace(
            id=111,
            get_member=lambda _uid: SimpleNamespace(roles=[SimpleNamespace(id=999_999_999_999_999_999)]),
            get_role=lambda rid: SimpleNamespace(id=rid),
        )
        worst_view.set_role_filter(
            role=_make_role(role_id=999_999_999_999_999_999),  # type: ignore[arg-type]
            guild=worst_guild,  # type: ignore[arg-type]
        )
        assert worst_view.total_count == 15
        assert worst_view.content_length() < 4000
    finally:
        worst_view.stop()

    # Full 15-entry worst-case page with both role and job filters active.
    worst_job_entries = tuple(
        CharacterRosterEntry(
            user_id=100_000_000_000_000_000 + i,
            display_name="*" * 32,
            character_name="*" * 25,
            character_job="*" * 80,
            character_level=200,
            character_job_family="Magician",
        )
        for i in range(15)
    )
    worst_job_guild = SimpleNamespace(
        id=111,
        get_member=lambda _uid: SimpleNamespace(roles=[SimpleNamespace(id=999_999_999_999_999_999)]),
        get_role=lambda rid: SimpleNamespace(id=rid),
    )
    worst_job_view = ServerCharactersListView(
        view_ctx=view_ctx,
        header_text=f"## {'*' * 100}",
        entries=worst_job_entries,
    )
    try:
        worst_job_view.set_role_filter(
            role=_make_role(role_id=999_999_999_999_999_999),  # type: ignore[arg-type]
            guild=worst_job_guild,  # type: ignore[arg-type]
        )
        worst_job_view.set_job_filter(
            job_family="Magician",
            guild=worst_job_guild,  # type: ignore[arg-type]
        )
        assert worst_job_view.total_count == 15
        assert worst_job_view.content_length() < 4000
    finally:
        worst_job_view.stop()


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
            interaction_auth,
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
            interaction_auth,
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
        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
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

        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(side_effect=_flip_page_during_auth))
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
        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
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

        # Timeout disables role select, job select, character select, and pagination buttons.
        list_msg.edit.reset_mock()
        await view.on_timeout()
        assert view.role_select.disabled is True
        assert view.job_select.disabled is True
        assert select.disabled is True
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is True
        list_msg.edit.assert_awaited_once()
    finally:
        view.stop()


async def test_server_characters_list_view_role_select_filtering_and_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
            character=UserCharacter(id=4, user_id=300, name="GoneMember", normalized_name="gonemember", created_at=t0),
            classicrank_character=None,
        ),
    )

    members = {
        # Real SnowflakeList fast path for Alice (owns two characters).
        100: SimpleNamespace(roles=[], _roles=discord.utils.SnowflakeList([501])),
        200: SimpleNamespace(roles=[SimpleNamespace(id=502)]),
        # 300 intentionally missing to simulate a member who left after the list was opened.
    }
    active_roles = {501: _make_role(role_id=501), 502: _make_role(role_id=502), 503: _make_role(role_id=503)}
    guild = SimpleNamespace(
        id=111,
        name="Windia Guild",
        get_member=lambda uid: members.get(uid),
        get_role=lambda rid: active_roles.get(rid),
    )
    list_msg = MagicMock(spec=discord.Message, id=999, edit=AsyncMock())
    view = build_server_characters_list_view(
        view_ctx=ViewContext(author_id=222, embed_color=0x336699, guild=guild),  # type: ignore[arg-type]
        snapshot=ServerCharactersSnapshot(server_id=111, entries=entries),
        page_size=2,
    )
    view.message = list_msg

    try:
        role_select = view.role_select
        role_501 = active_roles[501]
        role_503 = active_roles[503]

        # Non-caller rejected ephemerally before deferring.
        other_inter = _make_interaction(user_id=999, guild=guild)
        role_select._values = [role_501]  # type: ignore[assignment]
        await role_select.callback(other_inter)  # type: ignore[arg-type]
        other_inter.response.send_message.assert_awaited_once_with(CALLER_ONLY_USER_CONTROL_ERROR, ephemeral=True)
        other_inter.response.defer.assert_not_awaited()
        assert view.selected_role_id is None

        # Blocked role & timeout restrictions rejected via deferred ephemeral notice.
        monkeypatch.setattr(
            interaction_auth, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction())
        )
        blocked_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = [role_501]  # type: ignore[assignment]
        await role_select.callback(blocked_inter)  # type: ignore[arg-type]
        blocked_inter.response.defer.assert_awaited_once_with()
        blocked_inter.followup.send.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)
        assert view.selected_role_id is None

        expires_at = datetime(2026, 12, 16, 18, 0, tzinfo=UTC) + timedelta(hours=2)
        monkeypatch.setattr(
            interaction_auth,
            "check_user_restriction",
            AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
        )
        timeout_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = [role_501]  # type: ignore[assignment]
        await role_select.callback(timeout_inter)  # type: ignore[arg-type]
        timeout_inter.followup.send.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )
        assert view.selected_role_id is None

        # Selecting a role from page 2 filters via SnowflakeList, resets to page 0, and preserves header base.
        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
        view.set_page(page=1)
        assert view.page == 1

        filter_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = [role_501]  # type: ignore[assignment]
        await role_select.callback(filter_inter)  # type: ignore[arg-type]

        assert view.selected_role_id == 501
        assert view.page == 0
        assert view.total_count == 2
        assert view.total_pages == 1
        assert [dv.id for dv in role_select.default_values] == [501]
        assert [opt.label for opt in view.character_select.options] == [
            "#1 HeroMain • Hero Lv. 180",
            "#2 PriestAlt • Priest Lv. 120",
        ]
        filtered_text = _collect_text(view.container)
        assert "## Windia Guild\n-# Role: <@&501>" in filtered_text
        assert "HeroMain" in filtered_text
        assert "PriestAlt" in filtered_text
        assert "BishopMain" not in filtered_text
        assert "GoneMember" not in filtered_text
        assert "-# 2 characters" in filtered_text
        assert "\u2014" not in filtered_text
        rows = _collect_action_rows(view.container)
        assert len(rows) == 3
        assert list(rows[0].children) == [role_select]
        assert list(rows[1].children) == [view.job_select]
        assert list(rows[2].children) == [view.character_select]
        filter_inter.edit_original_response.assert_awaited_once()
        edit_kwargs = filter_inter.edit_original_response.await_args.kwargs
        assert edit_kwargs["view"] is view
        assert edit_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()

        # Selecting a character while filtered keeps the active role filter and default_values after reset.
        lookup_result = ClassicRankLookupResult(
            character=ClassicRankCharacter(
                world="windia",
                name="HeroMain",
                display_name="HeroMain",
                level=180,
                job="Hero",
                fame=10,
                profile_url="https://classicrank.com/user/windia/HeroMain",
            ),
            fetched_at=datetime(2026, 12, 16, 12, 0, tzinfo=UTC),
            source=ClassicRankLookupSource.API,
        )
        char_inter = _make_interaction(user_id=222, guild=guild)
        view.character_select._values = ["0"]
        with patch(
            "views.user_characters.character_view.lookup_classicrank_character",
            new=AsyncMock(return_value=lookup_result),
        ):
            await view.character_select.callback(char_inter)  # type: ignore[arg-type]
        assert view.selected_role_id == 501
        assert [dv.id for dv in role_select.default_values] == [501]
        _assert_reset_edit(edit_mock=list_msg.edit, view=view)

        # If the selected role is deleted before reset_selection runs, stale default_values are cleared.
        del active_roles[501]
        list_msg.edit.reset_mock()
        await view.reset_selection()
        assert role_select.default_values == []
        _assert_reset_edit(edit_mock=list_msg.edit, view=view)

        # Role with 0 matching members shows empty filtered state and keeps both filter dropdowns active.
        empty_role_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = [role_503]  # type: ignore[assignment]
        await role_select.callback(empty_role_inter)  # type: ignore[arg-type]
        assert view.selected_role_id == 503
        assert view.total_count == 0
        assert view.total_pages == 1
        assert view.is_finished() is False
        assert view.character_select.has_options is False
        empty_rows = _collect_action_rows(view.container)
        assert len(empty_rows) == 2
        assert list(empty_rows[0].children) == [role_select]
        assert list(empty_rows[1].children) == [view.job_select]
        empty_filtered_text = _collect_text(view.container)
        assert "## Windia Guild\n-# Role: <@&503>" in empty_filtered_text
        assert format_server_characters_empty_text(role_id=503) in empty_filtered_text
        assert "Page 1 of 1" not in empty_filtered_text
        assert CLASSICRANK_LIST_SOURCE_FOOTER not in empty_filtered_text

        # Clearing the role selection restores all entries, base header, and pagination.
        clear_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = []
        await role_select.callback(clear_inter)  # type: ignore[arg-type]
        assert view.selected_role_id is None
        assert role_select.default_values == []
        assert view.total_count == 4
        assert view.total_pages == 2
        assert len(_collect_action_rows(view.container)) == 4
        restored_text = _collect_text(view.container)
        assert "## Windia Guild" in restored_text
        assert "-# Role:" not in restored_text

        # Selecting @everyone (is_default() or role.id == guild.id) normalizes to unfiltered and still edits.
        for everyone_role in (
            _make_role(role_id=999, is_default=True),
            _make_role(role_id=111, is_default=False),
        ):
            everyone_inter = _make_interaction(user_id=222, guild=guild)
            role_select._values = [everyone_role]  # type: ignore[assignment]
            await role_select.callback(everyone_inter)  # type: ignore[arg-type]
            assert view.selected_role_id is None
            assert role_select.default_values == []
            assert view.total_count == 4
            everyone_inter.edit_original_response.assert_awaited_once()

        # Cross-guild role normalizes to unfiltered.
        foreign_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = [_make_role(role_id=502, guild_id=999)]  # type: ignore[assignment]
        await role_select.callback(foreign_inter)  # type: ignore[arg-type]
        assert view.selected_role_id is None
        assert view.total_count == 4

        # Explicit guild override on set_role_filter syncs default_values against that guild, not stale self.guild.
        override_guild = SimpleNamespace(
            id=111,
            get_member=lambda uid: members.get(uid),
            get_role=lambda _rid: None,
        )
        view.set_role_filter(
            role=active_roles[502],  # type: ignore[arg-type]
            guild=override_guild,  # type: ignore[arg-type]
        )
        assert view.selected_role_id == 502
        assert role_select.default_values == []
        view.set_role_filter(role=None)

        # Timeout race during async authorization does not mutate or edit the disabled view.
        async def _timeout_during_auth(*_args: object, **_kwargs: object) -> None:
            view.disable_all()
            return None

        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(side_effect=_timeout_during_auth))
        race_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = [active_roles[502]]  # type: ignore[assignment]
        await role_select.callback(race_inter)  # type: ignore[arg-type]
        assert view.selected_role_id is None
        race_inter.edit_original_response.assert_not_awaited()
    finally:
        view.stop()


async def test_server_characters_list_view_job_select_filtering_composition_and_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    entries = (
        ServerCharacterEntry(
            user_id=100,
            display_name="Alice",
            character=UserCharacter(id=1, user_id=100, name="BegMain", normalized_name="begmain", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="BegMain",
                display_name="BegMain",
                level=10,
                job="Beginner",
                family="Beginner",
                fame=1,
            ),
        ),
        ServerCharacterEntry(
            user_id=100,
            display_name="Alice",
            character=UserCharacter(id=2, user_id=100, name="SpearMain", normalized_name="spearmain", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="SpearMain",
                display_name="SpearMain",
                level=180,
                job="Hero",
                family="  warrior  ",
                fame=10,
            ),
        ),
        ServerCharacterEntry(
            user_id=200,
            display_name="Bob",
            character=UserCharacter(id=3, user_id=200, name="PriestMain", normalized_name="priestmain", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="PriestMain",
                display_name="PriestMain",
                level=150,
                job="PRIEST",
                family="MAGICIAN",
                fame=5,
            ),
        ),
        ServerCharacterEntry(
            user_id=200,
            display_name="Bob",
            character=UserCharacter(id=4, user_id=200, name="IceMage", normalized_name="icemage", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="IceMage",
                display_name="IceMage",
                level=130,
                job=None,
                family="Magician",
                fame=4,
            ),
        ),
        ServerCharacterEntry(
            user_id=200,
            display_name="Bob",
            character=UserCharacter(id=10, user_id=200, name="FireMage", normalized_name="firemage", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="FireMage",
                display_name="FireMage",
                level=125,
                job="Mage (Fire/Poison)",
                family="Magician",
                fame=4,
            ),
        ),
        ServerCharacterEntry(
            user_id=100,
            display_name="Alice",
            character=UserCharacter(id=5, user_id=100, name="BowMain", normalized_name="bowmain", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="BowMain",
                display_name="BowMain",
                level=110,
                job="Hunter",
                family="Bowman",
                fame=3,
            ),
        ),
        ServerCharacterEntry(
            user_id=200,
            display_name="Bob",
            character=UserCharacter(id=6, user_id=200, name="SinAlt", normalized_name="sinalt", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="SinAlt",
                display_name="SinAlt",
                level=90,
                job="Hermit",
                family="Thief",
                fame=2,
            ),
        ),
        ServerCharacterEntry(
            user_id=300,
            display_name="Cara",
            character=UserCharacter(id=7, user_id=300, name="BlankJob", normalized_name="blankjob", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="BlankJob",
                display_name="BlankJob",
                level=50,
                job="Cleric",
                family="   ",
                fame=0,
            ),
        ),
        ServerCharacterEntry(
            user_id=300,
            display_name="Cara",
            character=UserCharacter(id=8, user_id=300, name="Unscanned", normalized_name="unscanned", created_at=t0),
            classicrank_character=None,
        ),
        ServerCharacterEntry(
            user_id=300,
            display_name="Cara",
            character=UserCharacter(id=9, user_id=300, name="UnknownJob", normalized_name="unknownjob", created_at=t0),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="UnknownJob",
                display_name="UnknownJob",
                level=40,
                job="Hunter",
                family=None,
                fame=0,
            ),
        ),
        ServerCharacterEntry(
            user_id=300,
            display_name="Cara",
            character=UserCharacter(
                id=11,
                user_id=300,
                name="OtherFamily",
                normalized_name="otherfamily",
                created_at=t0,
            ),
            classicrank_character=ClassicRankCharacter(
                world="windia",
                name="OtherFamily",
                display_name="OtherFamily",
                level=35,
                job="Dawn Warrior",
                family="Cygnus",
                fame=0,
            ),
        ),
    )

    members = {
        100: SimpleNamespace(roles=[], _roles=discord.utils.SnowflakeList([501])),
        200: SimpleNamespace(roles=[SimpleNamespace(id=502)]),
        300: SimpleNamespace(roles=[SimpleNamespace(id=501)]),
    }
    active_roles = {501: _make_role(role_id=501), 502: _make_role(role_id=502)}
    guild = SimpleNamespace(
        id=111,
        name="Windia Guild",
        get_member=lambda uid: members.get(uid),
        get_role=lambda rid: active_roles.get(rid),
    )
    list_msg = MagicMock(spec=discord.Message, id=1001, edit=AsyncMock())
    view = build_server_characters_list_view(
        view_ctx=ViewContext(author_id=222, embed_color=0x336699, guild=guild),  # type: ignore[arg-type]
        snapshot=ServerCharactersSnapshot(server_id=111, entries=entries),
        page_size=2,
    )
    view.message = list_msg

    try:
        role_select = view.role_select
        job_select = view.job_select

        # Non-caller rejected ephemerally before deferring.
        other_inter = _make_interaction(user_id=999, guild=guild)
        job_select._values = ["Warrior"]
        await job_select.callback(other_inter)  # type: ignore[arg-type]
        other_inter.response.send_message.assert_awaited_once_with(CALLER_ONLY_USER_CONTROL_ERROR, ephemeral=True)
        other_inter.response.defer.assert_not_awaited()
        assert view.selected_job_family is None

        # Blocked role & timeout restrictions rejected via deferred ephemeral notice.
        monkeypatch.setattr(
            interaction_auth, "check_user_restriction", AsyncMock(return_value=BlockedRoleRestriction())
        )
        blocked_inter = _make_interaction(user_id=222, guild=guild)
        job_select._values = ["Warrior"]
        await job_select.callback(blocked_inter)  # type: ignore[arg-type]
        blocked_inter.response.defer.assert_awaited_once_with()
        blocked_inter.followup.send.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)
        assert view.selected_job_family is None

        expires_at = datetime(2026, 12, 16, 18, 0, tzinfo=UTC) + timedelta(hours=2)
        monkeypatch.setattr(
            interaction_auth,
            "check_user_restriction",
            AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
        )
        timeout_inter = _make_interaction(user_id=222, guild=guild)
        job_select._values = ["Warrior"]
        await job_select.callback(timeout_inter)  # type: ignore[arg-type]
        timeout_inter.followup.send.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )
        assert view.selected_job_family is None

        # Filter by each family and verify exact matches (case-insensitive, trimmed, excludes blanks/unscanned/unknown).
        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))
        expected_by_family: dict[str, list[str]] = {
            "Beginner": ["BegMain"],
            "Bowman": ["BowMain"],
            "Magician": ["PriestMain", "IceMage", "FireMage"],
            "Pirate": [],
            "Thief": ["SinAlt"],
            "Warrior": ["SpearMain"],
        }
        assert set(expected_by_family) == set(CLASSICRANK_JOB_FAMILIES)
        for family, expected_names in expected_by_family.items():
            view.set_page(page=1)
            inter = _make_interaction(user_id=222, guild=guild)
            job_select._values = [family]
            await job_select.callback(inter)  # type: ignore[arg-type]

            assert view.selected_job_family == family
            assert view.page == 0
            assert [entry.character_name for entry in view.entries] == expected_names
            assert [opt.value for opt in job_select.options if opt.default] == [family]
            rendered = _collect_text(view.container)
            assert f"## Windia Guild\n-# Job: {family}" in rendered
            assert "\u2014" not in rendered
            inter.edit_original_response.assert_awaited_once()
            edit_kwargs = inter.edit_original_response.await_args.kwargs
            assert edit_kwargs["view"] is view
            assert edit_kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
            if not expected_names:
                assert format_server_characters_empty_text(job_family=family) in rendered
                assert view.character_select.has_options is False
                assert CLASSICRANK_LIST_SOURCE_FOOTER not in rendered
                assert "Page 1 of 1" not in rendered
                empty_rows = _collect_action_rows(view.container)
                assert len(empty_rows) == 2
                assert list(empty_rows[0].children) == [role_select]
                assert list(empty_rows[1].children) == [job_select]

        # Compose role + job filters (AND semantics): role first, then job.
        role_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = [active_roles[501]]  # type: ignore[assignment]
        await role_select.callback(role_inter)  # type: ignore[arg-type]
        assert view.selected_role_id == 501
        assert view.selected_job_family == "Warrior"
        assert [entry.character_name for entry in view.entries] == ["SpearMain"]
        assert "## Windia Guild\n-# Role: <@&501> • Job: Warrior" in _collect_text(view.container)

        # Switching job while role 501 is active to Magician yields 0 matches (Magicians belong to role 502).
        mag_inter = _make_interaction(user_id=222, guild=guild)
        job_select._values = ["Magician"]
        await job_select.callback(mag_inter)  # type: ignore[arg-type]
        assert view.selected_role_id == 501
        assert view.selected_job_family == "Magician"
        assert view.total_count == 0
        assert view.is_finished() is False
        combined_empty_text = _collect_text(view.container)
        assert "## Windia Guild\n-# Role: <@&501> • Job: Magician" in combined_empty_text
        assert format_server_characters_empty_text(role_id=501, job_family="Magician") in combined_empty_text
        assert len(_collect_action_rows(view.container)) == 2

        # Clearing role keeps the active job filter intact and preserves multi-page pagination.
        clear_role_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = []
        await role_select.callback(clear_role_inter)  # type: ignore[arg-type]
        assert view.selected_role_id is None
        assert view.selected_job_family == "Magician"
        assert [entry.character_name for entry in view.entries] == ["PriestMain", "IceMage", "FireMage"]
        assert view.total_pages == 2
        assert "## Windia Guild\n-# Job: Magician" in _collect_text(view.container)
        mag_rows = _collect_action_rows(view.container)
        assert len(mag_rows) == 4
        assert list(mag_rows[0].children) == [role_select]
        assert list(mag_rows[1].children) == [job_select]
        assert list(mag_rows[2].children) == [view.character_select]
        assert list(mag_rows[3].children) == [view.prev_button, view.next_button]

        # Turning pages while job-filtered keeps the active job default and header subtext.
        view.set_page(page=1)
        assert view.page == 1
        assert [opt.value for opt in job_select.options if opt.default] == ["Magician"]
        page2_text = _collect_text(view.container)
        assert "## Windia Guild\n-# Job: Magician" in page2_text
        assert "FireMage" in page2_text
        assert "Page 2 of 2 • 3 characters" in page2_text

        # Changing the job filter from page 2 resets back to page 0.
        thief_inter = _make_interaction(user_id=222, guild=guild)
        job_select._values = ["Thief"]
        await job_select.callback(thief_inter)  # type: ignore[arg-type]
        assert view.selected_job_family == "Thief"
        assert view.page == 0
        assert [entry.character_name for entry in view.entries] == ["SinAlt"]

        # Restore Magician filter and turn to page 2 before re-applying role 502.
        view.set_job_filter(job_family="Magician")
        view.set_page(page=1)
        assert view.page == 1

        # Re-apply role 502 while Magician is active -> resets to page 0, keeps Magicians and defaults across reset.
        role_502_inter = _make_interaction(user_id=222, guild=guild)
        role_select._values = [active_roles[502]]  # type: ignore[assignment]
        await role_select.callback(role_502_inter)  # type: ignore[arg-type]
        assert view.page == 0
        assert [entry.character_name for entry in view.entries] == ["PriestMain", "IceMage", "FireMage"]
        assert [dv.id for dv in role_select.default_values] == [502]
        assert [opt.value for opt in job_select.options if opt.default] == ["Magician"]

        list_msg.edit.reset_mock()
        await view.reset_selection()
        assert [dv.id for dv in role_select.default_values] == [502]
        assert [opt.value for opt in job_select.options if opt.default] == ["Magician"]
        _assert_reset_edit(edit_mock=list_msg.edit, view=view)

        # Direct sync_selected normalizes uncanonical inputs and clears defaults for unknown values.
        job_select.sync_selected(job_family="  warrior  ")
        assert [opt.value for opt in job_select.options if opt.default] == ["Warrior"]
        job_select.sync_selected(job_family="invalid")
        assert all(opt.default is False for opt in job_select.options)

        # Direct set_job_filter normalizes whitespace/case and honors an explicit guild override for active role checks.
        view.set_job_filter(job_family="  magician  ")
        assert view.selected_job_family == "Magician"
        assert [opt.value for opt in job_select.options if opt.default] == ["Magician"]
        override_guild = SimpleNamespace(
            id=111,
            get_member=lambda uid: members.get(uid) if uid == 200 else None,
            get_role=lambda _rid: None,
        )
        view.set_job_filter(job_family="  WARRIOR  ", guild=override_guild)  # type: ignore[arg-type]
        assert view.selected_job_family == "Warrior"
        assert view.selected_role_id == 502
        assert role_select.default_values == []
        assert view.total_count == 0
        # Restore role default against the live guild and clear the job filter.
        view.set_role_filter(role=active_roles[502], guild=guild)  # type: ignore[arg-type]

        # Clearing job keeps the active role filter intact.
        clear_job_inter = _make_interaction(user_id=222, guild=guild)
        job_select._values = []
        await job_select.callback(clear_job_inter)  # type: ignore[arg-type]
        assert view.selected_role_id == 502
        assert view.selected_job_family is None
        assert all(opt.default is False for opt in job_select.options)
        assert [entry.character_name for entry in view.entries] == ["PriestMain", "IceMage", "FireMage", "SinAlt"]
        assert "## Windia Guild\n-# Role: <@&502>" in _collect_text(view.container)

        # Clearing role too restores all entries and pagination.
        clear_role_final = _make_interaction(user_id=222, guild=guild)
        role_select._values = []
        await role_select.callback(clear_role_final)  # type: ignore[arg-type]
        assert view.selected_role_id is None
        assert view.selected_job_family is None
        assert view.total_count == len(entries)
        assert view.total_pages == 6

        # Unknown/invalid job family normalizes to unfiltered and still edits the message.
        bad_job_inter = _make_interaction(user_id=222, guild=guild)
        job_select._values = ["NotAJob"]
        await job_select.callback(bad_job_inter)  # type: ignore[arg-type]
        assert view.selected_job_family is None
        assert all(opt.default is False for opt in job_select.options)
        bad_job_inter.edit_original_response.assert_awaited_once()

        # Timeout race during async authorization does not mutate selected_job_family or edit the disabled view.
        async def _timeout_during_auth(*_args: object, **_kwargs: object) -> None:
            view.disable_all()
            return None

        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(side_effect=_timeout_during_auth))
        race_inter = _make_interaction(user_id=222, guild=guild)
        job_select._values = ["Thief"]
        await job_select.callback(race_inter)  # type: ignore[arg-type]
        assert view.selected_job_family is None
        race_inter.edit_original_response.assert_not_awaited()
    finally:
        view.stop()
