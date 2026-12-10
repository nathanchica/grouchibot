from dataclasses import dataclass

import discord

from services.classicrank.types import ClassicRankLookupResult
from views.user_characters.formatting import (
    USER_CHARACTERS_EMBED_COLOR,
    format_character_view_details,
    format_character_view_footer,
    format_character_view_header,
)


@dataclass(frozen=True, slots=True)
class CharacterProfileItems:
    """Reusable Components V2 items for a ClassicRank character profile card."""

    items: tuple[discord.ui.Item, ...]
    profile_section: discord.ui.Section | None
    thumbnail: discord.ui.Thumbnail | None


def build_character_profile_items(*, result: ClassicRankLookupResult) -> CharacterProfileItems:
    """Builds the header/details section (with optional thumbnail), separator, and ClassicRank footer."""
    character = result.character
    body_items: list[discord.ui.TextDisplay] = [
        discord.ui.TextDisplay(format_character_view_header(character=character)),
        discord.ui.TextDisplay(format_character_view_details(character=character)),
    ]
    photo_url = (
        character.photo_url.strip() if isinstance(character.photo_url, str) and character.photo_url.strip() else None
    )

    container_items: list[discord.ui.Item] = []
    if photo_url is not None:
        thumbnail: discord.ui.Thumbnail | None = discord.ui.Thumbnail(photo_url)
        profile_section: discord.ui.Section | None = discord.ui.Section(
            *body_items,
            accessory=thumbnail,
        )
        container_items.append(profile_section)
    else:
        thumbnail = None
        profile_section = None
        container_items.extend(body_items)

    container_items.extend(
        (
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(format_character_view_footer(result=result)),
        )
    )
    return CharacterProfileItems(
        items=tuple(container_items),
        profile_section=profile_section,
        thumbnail=thumbnail,
    )


class CharacterView(discord.ui.LayoutView):
    """Read-only Components V2 card displaying a character's ClassicRank profile and attribution."""

    def __init__(
        self,
        *,
        result: ClassicRankLookupResult,
        embed_color: int = USER_CHARACTERS_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.result = result
        self.embed_color = embed_color
        self.thumbnail: discord.ui.Thumbnail | None = None
        self.profile_section: discord.ui.Section | None = None
        self.container = self._build_container()
        self.add_item(self.container)

    def _build_container(self) -> discord.ui.Container:
        profile = build_character_profile_items(result=self.result)
        self.thumbnail = profile.thumbnail
        self.profile_section = profile.profile_section
        return discord.ui.Container(
            *profile.items,
            accent_color=self.embed_color,
        )
