from datetime import UTC, datetime
from types import SimpleNamespace

import discord

from data.classicrank.types import ClassicRankCharacter
from data.user_characters.models import UserCharacter
from services.user_characters.types import ServerCharacterEntry, ServerCharactersSnapshot
from views.common import ViewContext
from views.roster import CharacterRosterView
from views.user_characters.formatting import SERVER_CHARACTERS_EMPTY_MESSAGE, SERVER_CHARACTERS_LIST_TITLE
from views.user_characters.list_view import build_server_characters_list_view


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


async def test_build_server_characters_list_view_empty_populated_and_paginated() -> None:
    view_ctx = ViewContext(author_id=222, embed_color=0x336699)
    empty_view = build_server_characters_list_view(
        view_ctx=view_ctx,
        snapshot=ServerCharactersSnapshot(server_id=111, entries=()),
    )
    assert isinstance(empty_view, CharacterRosterView)
    assert empty_view.is_finished() is True
    assert empty_view.container.accent_color == 0x336699
    empty_text = _collect_text(empty_view.container)
    assert SERVER_CHARACTERS_LIST_TITLE in empty_text
    assert SERVER_CHARACTERS_EMPTY_MESSAGE in empty_text
    assert "\u2014" not in empty_text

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
        page0_text = _collect_text(populated_view.container)
        assert "## \\[Windia\\]\\* Guild" in page0_text
        assert SERVER_CHARACTERS_LIST_TITLE not in page0_text
        assert (
            "**1.** [Alice](https://discord.com/users/100)\n"
            "\u2002HeroMain • Hero Lv. 180\n"
            "**2.** [Bob](https://discord.com/users/200)\n"
            "\u2002BishopMain • Bishop Lv. 150"
        ) in page0_text
        assert "Page 1 of 2 • 4 characters" in page0_text
        assert "\u2014" not in page0_text

        populated_view.set_page(page=1)
        page1_text = _collect_text(populated_view.container)
        assert "## \\[Windia\\]\\* Guild" in page1_text
        assert (
            "**3.** [Alice](https://discord.com/users/100)\n"
            "\u2002PriestAlt • Priest Lv. 120\n"
            "**4.** [Cara](https://discord.com/users/300)\n"
            "\u2002Unscanned"
        ) in page1_text
        assert "Page 2 of 2 • 4 characters" in page1_text
        assert "\u2014" not in page1_text
    finally:
        populated_view.stop()
