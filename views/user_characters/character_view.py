import discord

from services.classicrank.types import ClassicRankLookupResult
from views.user_characters.formatting import (
    USER_CHARACTERS_EMBED_COLOR,
    format_character_view_details,
    format_character_view_footer,
    format_character_view_header,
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
        character = self.result.character
        body_items: list[discord.ui.TextDisplay] = [
            discord.ui.TextDisplay(format_character_view_header(character=character)),
            discord.ui.TextDisplay(format_character_view_details(character=character)),
        ]
        photo_url = (
            character.photo_url.strip()
            if isinstance(character.photo_url, str) and character.photo_url.strip()
            else None
        )

        container_items: list[discord.ui.Item] = []
        if photo_url is not None:
            self.thumbnail = discord.ui.Thumbnail(photo_url)
            self.profile_section = discord.ui.Section(
                *body_items,
                accessory=self.thumbnail,
            )
            container_items.append(self.profile_section)
        else:
            self.thumbnail = None
            self.profile_section = None
            container_items.extend(body_items)

        container_items.extend(
            (
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                discord.ui.TextDisplay(format_character_view_footer(result=self.result)),
            )
        )
        return discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
