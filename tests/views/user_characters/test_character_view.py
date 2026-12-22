from datetime import UTC, datetime

import discord

from data.classicrank.types import ClassicRankCharacter
from services.classicrank.constants import CLASSICRANK_SITE_URL
from services.classicrank.types import ClassicRankLookupResult, ClassicRankLookupSource
from views.user_characters.character_view import (
    CharacterProfileItems,
    CharacterView,
    build_character_profile_items,
)
from views.user_characters.formatting import USER_CHARACTERS_EMBED_COLOR


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _has_button(item: object) -> bool:
    if isinstance(item, discord.ui.Button):
        return True
    return any(_has_button(child) for child in getattr(item, "children", ()))


def test_character_view_renders_with_and_without_thumbnail() -> None:
    fetched_at = datetime(2026, 12, 9, 15, 30, 0, tzinfo=UTC)
    full_result = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="Asianeu",
            display_name="Asianeu",
            level=94,
            job="Hunter",
            fame=220,
            photo_url="https://classicrank.com/api/avatar/windia/Asianeu",
            profile_url="https://classicrank.com/user/windia/Asianeu",
        ),
        fetched_at=fetched_at,
        source=ClassicRankLookupSource.API,
    )

    view = CharacterView(result=full_result, embed_color=0xABCDEF)
    assert view.timeout is None
    assert view.embed_color == 0xABCDEF
    assert view.container.accent_color == 0xABCDEF
    assert view.profile_section is not None
    assert view.thumbnail is not None
    assert view.thumbnail.media.url == "https://classicrank.com/api/avatar/windia/Asianeu"
    assert _has_button(view.container) is False

    rendered = _collect_text(view.container)
    assert "## [Asianeu](https://classicrank.com/user/windia/Asianeu)" in rendered
    assert "- **Job:** Hunter" in rendered
    assert "- **Level:** 94" in rendered
    assert "- **Guild:** N/A" in rendered
    assert "- **In-Game Fame:** 220" in rendered
    assert f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-09 15:30 UTC)" in rendered
    assert view.content_length() < 4000

    # Missing/blank photo_url omits Section/Thumbnail and stale fallback still renders timestamp footer without 'cached'
    stale_result = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="NoPhoto",
            display_name="NoPhoto",
            level=70,
            job=None,
            fame=-3,
            photo_url="   ",
            profile_url=None,
        ),
        fetched_at=datetime(2026, 12, 9, 14, 0, 0, tzinfo=UTC),
        source=ClassicRankLookupSource.STALE_FALLBACK,
    )
    stale_view = CharacterView(result=stale_result)
    assert stale_view.embed_color == USER_CHARACTERS_EMBED_COLOR
    assert stale_view.container.accent_color == USER_CHARACTERS_EMBED_COLOR
    assert stale_view.profile_section is None
    assert stale_view.thumbnail is None
    assert _has_button(stale_view.container) is False

    stale_rendered = _collect_text(stale_view.container)
    assert "## NoPhoto" in stale_rendered
    assert "- **Job:** Unknown" in stale_rendered
    assert "- **Level:** 70" in stale_rendered
    assert "- **Guild:** N/A" in stale_rendered
    assert "- **In-Game Fame:** -3" in stale_rendered
    assert f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-09 14:00 UTC)" in stale_rendered
    assert stale_view.content_length() < 4000


def test_build_character_profile_items_with_and_without_thumbnail() -> None:
    fetched_at = datetime(2026, 12, 9, 15, 30, 0, tzinfo=UTC)
    with_photo = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="Asianeu",
            display_name="Asianeu",
            level=94,
            job="Hunter",
            fame=220,
            photo_url="https://classicrank.com/api/avatar/windia/Asianeu",
            profile_url="https://classicrank.com/user/windia/Asianeu",
        ),
        fetched_at=fetched_at,
        source=ClassicRankLookupSource.API,
    )
    items_with_photo = build_character_profile_items(result=with_photo)
    assert isinstance(items_with_photo, CharacterProfileItems)
    assert items_with_photo.profile_section is not None
    assert items_with_photo.thumbnail is not None
    assert items_with_photo.thumbnail.media.url == "https://classicrank.com/api/avatar/windia/Asianeu"
    assert isinstance(items_with_photo.items[0], discord.ui.Section)
    assert isinstance(items_with_photo.items[1], discord.ui.Separator)
    assert isinstance(items_with_photo.items[2], discord.ui.TextDisplay)

    without_photo = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="NoPhoto",
            display_name="NoPhoto",
            level=70,
            job=None,
            fame=0,
            photo_url=None,
            profile_url=None,
        ),
        fetched_at=fetched_at,
        source=ClassicRankLookupSource.CACHE,
    )
    items_without_photo = build_character_profile_items(result=without_photo)
    assert items_without_photo.profile_section is None
    assert items_without_photo.thumbnail is None
    assert isinstance(items_without_photo.items[0], discord.ui.TextDisplay)
    assert isinstance(items_without_photo.items[1], discord.ui.TextDisplay)
    assert isinstance(items_without_photo.items[2], discord.ui.Separator)
    assert isinstance(items_without_photo.items[3], discord.ui.TextDisplay)
