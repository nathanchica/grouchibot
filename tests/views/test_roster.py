from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from domain.classicrank.constants import CLASSICRANK_TEXT_FIELD_MAX_LENGTH
from services.common import BlockedRoleRestriction, TimeoutRestriction
from utils.constants import BOT_ACCESS_DENIED_ERROR
from views import interaction_auth
from views.context import ViewContext
from views.formatting import format_timeout_notice
from views.interaction_auth import CALLER_ONLY_USER_CONTROL_ERROR
from views.roster import (
    DEFAULT_ROSTER_PAGE_SIZE,
    MAX_ROSTER_SELECT_OPTIONS,
    ROSTER_INDEX_PAD_CHAR,
    ROSTER_SELECT_TEXT_MAX_LENGTH,
    CharacterRosterEntry,
    CharacterRosterView,
    build_character_roster_select_options,
    compute_roster_index_width,
    format_character_roster_details,
    format_character_roster_entries,
    format_character_roster_row,
    format_character_roster_select_option,
    format_roster_index_code,
    has_character_roster_details,
)

INDENT_1 = f"`{ROSTER_INDEX_PAD_CHAR}` "
INDENT_2 = f"`{ROSTER_INDEX_PAD_CHAR * 2}` "
INDENT_3 = f"`{ROSTER_INDEX_PAD_CHAR * 3}` "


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


def _make_entries(*, count: int) -> tuple[CharacterRosterEntry, ...]:
    return tuple(
        CharacterRosterEntry(
            user_id=1000 + i,
            display_name=f"Player{i}",
            character_name=f"Char{i}",
            character_job="Hero",
            character_level=200 - i,
        )
        for i in range(1, count + 1)
    )


def test_roster_formatting_helpers_and_no_em_dash() -> None:
    assert (
        format_character_roster_row(
            user_id=100,
            character_name="[Hero]* @here",
            character_job="[Warrior]* @here",
            character_level=145,
            badge="Leader",
        )
        == f"`{ROSTER_INDEX_PAD_CHAR}1` **\\[Hero\\]\\* @\u200bhere** • \\[Warrior\\]\\* @\u200bhere Lv. 145\n"
        f"{INDENT_2}<@100> (Leader)"
    )
    assert (
        format_character_roster_row(
            user_id=101,
            character_name="Gyubee",
            character_job="Wizard (Ice/Lightning)",
            character_level=88,
            index=16,
        )
        == "`16` **Gyubee** • Wizard (Ice/Lightning) Lv. 88\n"
        f"{INDENT_2}<@101>"
    )
    assert (
        format_character_roster_row(
            user_id=100,
            character_name="Hero",
            character_level=145,
            badge="[Boss]* @here",
            index=3,
            index_width=2,
        )
        == f"`{ROSTER_INDEX_PAD_CHAR}3` **Hero** • Lv. 145\n"
        f"{INDENT_2}<@100> (\\[Boss\\]\\* @\u200bhere)"
    )
    assert (
        format_character_roster_row(
            user_id=100,
            character_name="Hero",
            character_job="   ",
            character_level=145,
            badge="   ",
            index_width=1,
        )
        == "`1` **Hero** • Lv. 145\n"
        f"{INDENT_1}<@100>"
    )
    assert (
        format_character_roster_row(
            user_id=150,
            character_name="Hero",
            character_job="Paladin",
            character_level=None,
        )
        == f"`{ROSTER_INDEX_PAD_CHAR}1` **Hero** • Paladin\n"
        f"{INDENT_2}<@150>"
    )
    assert (
        format_character_roster_row(
            user_id=175,
            character_name="Novice",
            character_job="Beginner",
            character_level=0,
        )
        == f"`{ROSTER_INDEX_PAD_CHAR}1` **Novice** • Beginner Lv. 0\n"
        f"{INDENT_2}<@175>"
    )
    assert (
        format_character_roster_row(
            user_id=200,
            character_name="Unscanned",
            character_level=None,
        )
        == f"`{ROSTER_INDEX_PAD_CHAR}1` **Unscanned**\n"
        f"{INDENT_2}<@200>"
    )
    assert (
        format_character_roster_row(
            user_id=300,
            character_name="   \n  ",
            character_job="Hero",
            character_level=150,
        )
        == f"`{ROSTER_INDEX_PAD_CHAR}1` *No character registered*\n"
        f"{INDENT_2}<@300>"
    )
    assert (
        format_character_roster_row(
            user_id=301,
            character_name="Line1\nLine2",
            character_job="Hero",
            character_level=150,
        )
        == f"`{ROSTER_INDEX_PAD_CHAR}1` **Line1 Line2** • Hero Lv. 150\n"
        f"{INDENT_2}<@301>"
    )

    assert (
        format_character_roster_details(
            character_job="Wizard [Ice/Lightning]*",
            character_level=88,
            escape_markdown=False,
        )
        == "Wizard [Ice/Lightning]* Lv. 88"
    )
    plain_long_details = format_character_roster_details(
        character_job="*" * 80,
        character_level=99,
        escape_markdown=False,
    )
    assert plain_long_details is not None
    plain_long_job = plain_long_details.rsplit(" Lv. 99", 1)[0]
    assert len(plain_long_job) == CLASSICRANK_TEXT_FIELD_MAX_LENGTH
    assert plain_long_job.endswith("…")
    assert "\\" not in plain_long_job

    long_job_row = format_character_roster_row(
        user_id=400,
        character_name="LongJobChar",
        character_job="*" * 80,
        character_level=99,
    )
    long_job_part = long_job_row.split(f"`{ROSTER_INDEX_PAD_CHAR}1` **LongJobChar** • ", 1)[1].rsplit(" Lv. 99\n", 1)[0]
    assert len(long_job_part) <= CLASSICRANK_TEXT_FIELD_MAX_LENGTH
    assert long_job_part.endswith("…")

    assert has_character_roster_details(entries=()) is False
    assert (
        has_character_roster_details(
            entries=(
                CharacterRosterEntry(
                    user_id=1,
                    display_name="A",
                    character_name="   ",
                    character_job="Hero",
                    character_level=100,
                ),
                CharacterRosterEntry(
                    user_id=2,
                    display_name="B",
                    character_name=None,
                    character_job="Hero",
                    character_level=100,
                ),
                CharacterRosterEntry(
                    user_id=3,
                    display_name="C",
                    character_name="NoStats",
                    character_job="   ",
                    character_level=None,
                ),
            )
        )
        is False
    )
    assert (
        has_character_roster_details(
            entries=(
                CharacterRosterEntry(
                    user_id=4,
                    display_name="D",
                    character_name="JobOnly",
                    character_job="Cleric",
                    character_level=None,
                ),
            )
        )
        is True
    )
    assert (
        has_character_roster_details(
            entries=(
                CharacterRosterEntry(
                    user_id=5,
                    display_name="E",
                    character_name="LevelOnly",
                    character_job=None,
                    character_level=50,
                ),
            )
        )
        is True
    )

    for bad_index in (0, -1, True):
        with pytest.raises(ValueError, match="index must be a positive integer"):
            format_character_roster_row(
                user_id=100,
                character_name="Hero",
                index=bad_index,
            )
        with pytest.raises(ValueError, match="index_width must be a positive integer"):
            format_character_roster_row(
                user_id=100,
                character_name="Hero",
                index_width=bad_index,
            )
        with pytest.raises(ValueError, match="start_index must be a positive integer"):
            format_character_roster_entries(
                entries=(),
                empty_text="*Empty*",
                start_index=bad_index,
            )

    # Single-digit pages still pad to minimum width 2; 2-digit and 3-digit pages pad to 2 and 3.
    single_digit_entries = format_character_roster_entries(
        entries=(
            CharacterRosterEntry(user_id=1, display_name="A", character_name="Char1"),
            CharacterRosterEntry(user_id=2, display_name="B", character_name="Char2"),
        ),
        empty_text="*Empty*",
        start_index=1,
    )
    assert single_digit_entries == (
        f"`{ROSTER_INDEX_PAD_CHAR}1` **Char1**\n{INDENT_2}<@1>\n`{ROSTER_INDEX_PAD_CHAR}2` **Char2**\n{INDENT_2}<@2>"
    )

    two_digit_entries = format_character_roster_entries(
        entries=(
            CharacterRosterEntry(user_id=1, display_name="A", character_name="CharA"),
            CharacterRosterEntry(user_id=2, display_name="B", character_name="CharB"),
        ),
        empty_text="*Empty*",
        start_index=9,
    )
    assert two_digit_entries == (
        f"`{ROSTER_INDEX_PAD_CHAR}9` **CharA**\n{INDENT_2}<@1>\n`10` **CharB**\n{INDENT_2}<@2>"
    )

    three_digit_entries = format_character_roster_entries(
        entries=(
            CharacterRosterEntry(user_id=1, display_name="A", character_name="Char99"),
            CharacterRosterEntry(user_id=2, display_name="B", character_name="Char100"),
        ),
        empty_text="*Empty*",
        start_index=99,
    )
    assert three_digit_entries == (
        f"`{ROSTER_INDEX_PAD_CHAR}99` **Char99**\n{INDENT_3}<@1>\n`100` **Char100**\n{INDENT_3}<@2>"
    )

    empty_with_heading = format_character_roster_entries(
        entries=(),
        empty_text="*Empty*",
        heading="### Roster",
    )
    assert empty_with_heading == "### Roster\n*Empty*"
    assert "\u2014" not in empty_with_heading


def test_compute_and_format_roster_index_helpers() -> None:
    assert compute_roster_index_width(start_index=1, count=0) == 2
    assert compute_roster_index_width(start_index=1, count=-5) == 2
    assert compute_roster_index_width(start_index=1, count=True) == 2
    assert compute_roster_index_width(start_index=100, count=0) == 3
    assert compute_roster_index_width(start_index=1, count=9) == 2
    assert compute_roster_index_width(start_index=1, count=25) == 2
    assert compute_roster_index_width(start_index=76, count=25) == 3
    assert compute_roster_index_width(start_index=101, count=25) == 3

    assert format_roster_index_code(index=1) == f"`{ROSTER_INDEX_PAD_CHAR}1`"
    assert format_roster_index_code(index=1, index_width=1) == "`1`"
    assert format_roster_index_code(index=10, index_width=2) == "`10`"
    assert format_roster_index_code(index=100, index_width=2) == "`100`"
    assert format_roster_index_code(index=99, index_width=3) == f"`{ROSTER_INDEX_PAD_CHAR}99`"

    for bad_value in (0, -1, True):
        with pytest.raises(ValueError, match="start_index must be a positive integer"):
            compute_roster_index_width(start_index=bad_value, count=10)
        with pytest.raises(ValueError, match="index must be a positive integer"):
            format_roster_index_code(index=bad_value)
        with pytest.raises(ValueError, match="index_width must be a positive integer"):
            format_roster_index_code(index=1, index_width=bad_value)


def test_roster_select_option_and_builder() -> None:
    opt = format_character_roster_select_option(
        entry=CharacterRosterEntry(
            user_id=100,
            display_name="brandon | Gyubee",
            character_name="[Hero]*",
            character_job="Wizard (Ice/Lightning)",
            character_level=180,
            badge="Leader",
        ),
        row_index=1,
    )
    # Plain text without markdown backslash escaping.
    assert opt.label == "#1 [Hero]* • Wizard (Ice/Lightning) Lv. 180"
    assert opt.description == "brandon | Gyubee (Leader)"
    assert opt.value == "0"
    assert "\u2014" not in opt.label

    long_opt = format_character_roster_select_option(
        entry=CharacterRosterEntry(
            user_id=300,
            display_name="D" * 150,
            character_name="C" * 150,
            character_job="J" * 80,
            character_level=200,
        ),
        row_index=100,
    )
    assert len(long_opt.label) == ROSTER_SELECT_TEXT_MAX_LENGTH
    assert long_opt.label.endswith("…")
    assert len(long_opt.description or "") == ROSTER_SELECT_TEXT_MAX_LENGTH
    assert (long_opt.description or "").endswith("…")
    assert long_opt.value == "99"

    for bad_row_index in (0, -1, True):
        with pytest.raises(ValueError, match="row_index must be a positive integer"):
            format_character_roster_select_option(
                entry=CharacterRosterEntry(user_id=1, display_name="Alice", character_name="CharA"),
                row_index=bad_row_index,
            )

    # Builder skips entries with None/blank character_name while keeping #row_index aligned.
    mixed = (
        CharacterRosterEntry(
            user_id=1, display_name="Alice", character_name="CharA", character_level=180, badge="Leader"
        ),
        CharacterRosterEntry(user_id=2, display_name="Bob", character_name=None),
        CharacterRosterEntry(user_id=3, display_name="Cara", character_name="   "),
        CharacterRosterEntry(user_id=4, display_name="Dan", character_name="CharD", character_job="Hero"),
    )
    options, name_map = build_character_roster_select_options(entries=mixed, start_index=16)
    assert [o.label for o in options] == ["#16 CharA • Lv. 180", "#19 CharD • Hero"]
    assert [o.description for o in options] == ["Alice (Leader)", "Dan"]
    assert [o.value for o in options] == ["15", "18"]
    assert name_map == {"15": "CharA", "18": "CharD"}

    # Builder caps at 25 options.
    many = tuple(CharacterRosterEntry(user_id=i, display_name=f"U{i}", character_name=f"C{i}") for i in range(30))
    capped_opts, capped_map = build_character_roster_select_options(entries=many)
    assert len(capped_opts) == MAX_ROSTER_SELECT_OPTIONS
    assert len(capped_map) == MAX_ROSTER_SELECT_OPTIONS


async def test_character_roster_view_validation_empty_single_and_worst_case() -> None:
    view_ctx = ViewContext(author_id=100, embed_color=0x336699)

    for bad_size in (0, -1, True):
        with pytest.raises(ValueError, match="page_size must be a positive integer"):
            CharacterRosterView(
                view_ctx=view_ctx,
                header_text="## Server Characters",
                entries=(),
                empty_text="Empty",
                page_size=bad_size,
            )

    empty_view = CharacterRosterView(
        view_ctx=view_ctx,
        header_text="## Server Characters",
        entries=(),
        empty_text="No characters yet.",
    )
    assert empty_view.total_count == 0
    assert empty_view.total_pages == 1
    assert empty_view.is_finished() is True
    assert empty_view.container.accent_color == 0x336699
    assert _collect_action_buttons(empty_view.container) == []
    empty_text = _collect_text(empty_view.container)
    assert "## Server Characters" in empty_text
    assert "No characters yet." in empty_text
    assert "character" not in empty_text.split("No characters yet.")[1]

    single_view = CharacterRosterView(
        view_ctx=view_ctx,
        header_text="## Server Characters",
        entries=_make_entries(count=DEFAULT_ROSTER_PAGE_SIZE),
        empty_text="No characters yet.",
    )
    assert single_view.total_count == DEFAULT_ROSTER_PAGE_SIZE
    assert single_view.total_pages == 1
    assert single_view.is_finished() is True
    assert _collect_action_buttons(single_view.container) == []
    single_text = _collect_text(single_view.container)
    assert f"{DEFAULT_ROSTER_PAGE_SIZE} characters" in single_text
    assert "<@1001>" in single_text and "<@1015>" in single_text
    assert single_view.content_length() < 4000
    assert "\u2014" not in single_text

    worst_entries = tuple(
        CharacterRosterEntry(
            user_id=100_000_000_000_000_000 + i,
            display_name="*" * 32,
            character_name="*" * 25,
            character_job="*" * 80,
            character_level=200,
            badge="Leader",
        )
        for i in range(DEFAULT_ROSTER_PAGE_SIZE)
    )
    worst_view = CharacterRosterView(
        view_ctx=view_ctx,
        header_text="## Server Characters",
        entries=worst_entries,
        empty_text="No characters yet.",
    )
    assert worst_view.content_length() < 4000


async def test_character_roster_view_pagination_guards_and_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view_ctx = ViewContext(author_id=100, embed_color=0xABCDEF)
    view = CharacterRosterView(
        view_ctx=view_ctx,
        header_text="## Server Characters",
        entries=_make_entries(count=31),
        empty_text="No characters yet.",
        page_size=15,
    )
    try:
        assert view.total_pages == 3
        assert view.page == 0
        assert view.is_finished() is False
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is False
        assert _collect_action_buttons(view.container) == [view.prev_button, view.next_button]

        page0_text = _collect_text(view.container)
        assert "Page 1 of 3 • 31 characters" in page0_text
        assert f"`{ROSTER_INDEX_PAD_CHAR}1` **Char1** • Hero Lv. 199\n{INDENT_2}<@1001>" in page0_text
        assert f"`15` **Char15** • Hero Lv. 185\n{INDENT_2}<@1015>" in page0_text
        assert "Char16" not in page0_text

        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))

        # Non-caller rejected.
        other_inter = _make_interaction(user_id=999)
        await view.next_button.callback(other_inter)  # type: ignore[arg-type]
        other_inter.response.send_message.assert_awaited_once_with(CALLER_ONLY_USER_CONTROL_ERROR, ephemeral=True)
        assert view.page == 0

        # Blocked role & timeout restrictions rejected.
        monkeypatch.setattr(
            interaction_auth,
            "check_user_restriction",
            AsyncMock(return_value=BlockedRoleRestriction()),
        )
        blocked_inter = _make_interaction(user_id=100)
        await view.next_button.callback(blocked_inter)  # type: ignore[arg-type]
        blocked_inter.followup.send.assert_awaited_once_with(BOT_ACCESS_DENIED_ERROR, ephemeral=True)

        expires_at = datetime(2026, 12, 16, 18, 0, tzinfo=UTC) + timedelta(hours=2)
        monkeypatch.setattr(
            interaction_auth,
            "check_user_restriction",
            AsyncMock(return_value=TimeoutRestriction(expires_at=expires_at)),
        )
        timeout_inter = _make_interaction(user_id=100)
        await view.next_button.callback(timeout_inter)  # type: ignore[arg-type]
        timeout_inter.followup.send.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )

        # Allowed caller navigation.
        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(return_value=None))

        noop_inter = _make_interaction(user_id=100)
        await view.prev_button.callback(noop_inter)  # type: ignore[arg-type]
        noop_inter.response.defer.assert_awaited_once()
        noop_inter.edit_original_response.assert_not_awaited()
        assert view.page == 0

        msg_obj = SimpleNamespace(id=555, edit=AsyncMock())
        next_inter_1 = _make_interaction(user_id=100, message=msg_obj)
        await view.next_button.callback(next_inter_1)  # type: ignore[arg-type]
        assert view.message is msg_obj
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is False
        assert "Page 2 of 3 • 31 characters" in _collect_text(view.container)
        page1_text = _collect_text(view.container)
        assert f"`16` **Char16** • Hero Lv. 184\n{INDENT_2}<@1016>" in page1_text
        assert f"`30` **Char30** • Hero Lv. 170\n{INDENT_2}<@1030>" in page1_text

        next_inter_2 = _make_interaction(user_id=100)
        await view.next_button.callback(next_inter_2)  # type: ignore[arg-type]
        assert view.page == 2
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        assert "Page 3 of 3 • 31 characters" in _collect_text(view.container)
        assert f"`31` **Char31** • Hero Lv. 169\n{INDENT_2}<@1031>" in _collect_text(view.container)

        prev_inter = _make_interaction(user_id=100)
        await view.prev_button.callback(prev_inter)  # type: ignore[arg-type]
        assert view.page == 1

        # Timeout race during async authorization does not flip pages or edit the disabled view.
        async def _timeout_during_auth(*_args: object, **_kwargs: object) -> None:
            view.disable_all()
            return None

        monkeypatch.setattr(interaction_auth, "check_user_restriction", AsyncMock(side_effect=_timeout_during_auth))
        race_inter = _make_interaction(user_id=100)
        await view.next_button.callback(race_inter)  # type: ignore[arg-type]
        assert view.page == 1
        race_inter.edit_original_response.assert_not_awaited()

        await view.on_timeout()
        assert view.prev_button.disabled is True
        assert view.next_button.disabled is True
        msg_obj.edit.assert_awaited_once()
    finally:
        view.stop()

    eph_inter = _make_interaction(user_id=100)
    eph_view = CharacterRosterView(
        view_ctx=view_ctx,
        header_text="## Server Characters",
        entries=_make_entries(count=16),
        empty_text="No characters yet.",
        is_ephemeral=True,
        interaction=eph_inter,  # type: ignore[arg-type]
    )
    try:
        await eph_view.on_timeout()
        eph_inter.edit_original_response.assert_awaited_once()
    finally:
        eph_view.stop()


def test_character_roster_view_set_entries_recomputes_pagination_and_text() -> None:
    view_ctx = ViewContext(author_id=100, embed_color=0x112233)
    view = CharacterRosterView(
        view_ctx=view_ctx,
        header_text="## Initial Header",
        entries=_make_entries(count=6),
        empty_text="Initial empty.",
        page_size=2,
    )
    try:
        assert view.total_count == 6
        assert view.total_pages == 3
        view.set_page(page=2)
        assert view.page == 2

        # Replacing with fewer entries clamps requested page and updates header text.
        view.set_entries(
            entries=_make_entries(count=3),
            header_text="## Filtered Header",
            page=5,
        )
        assert view.total_count == 3
        assert view.total_pages == 2
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        filtered_text = _collect_text(view.container)
        assert "## Filtered Header" in filtered_text
        assert "Page 2 of 2 • 3 characters" in filtered_text
        assert "Char3" in filtered_text

        # Replacing with empty entries updates empty_text, resets to page 0, and hides pagination buttons.
        view.set_entries(entries=(), empty_text="Filtered empty.")
        assert view.total_count == 0
        assert view.total_pages == 1
        assert view.page == 0
        assert _collect_action_buttons(view.container) == []
        empty_text = _collect_text(view.container)
        assert "## Filtered Header" in empty_text
        assert "Filtered empty." in empty_text
    finally:
        view.stop()
