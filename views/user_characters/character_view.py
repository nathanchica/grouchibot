import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Final

import discord

from services.classicrank.actions import lookup_classicrank_character
from services.classicrank.client import normalize_classicrank_lookup_name
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.types import ClassicRankLookupResult
from utils.constants import GENERIC_ERROR
from utils.interactions import DeferredNoticeMode, send_ephemeral_followup_notice
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContextMixin,
    defer_and_authorize_caller_interaction,
)
from views.roster import (
    ROSTER_SELECT_PLACEHOLDER,
    CharacterRosterEntry,
    build_character_roster_select_options,
)
from views.user_characters.formatting import (
    USER_CHARACTERS_EMBED_COLOR,
    format_character_view_details,
    format_character_view_footer,
    format_character_view_header,
    format_classicrank_error_message,
)

logger = logging.getLogger(__name__)

_SILENT_CLASSICRANK_ERROR_CODES: Final[frozenset[ClassicRankErrorCode]] = frozenset(
    {
        ClassicRankErrorCode.INVALID_NAME,
        ClassicRankErrorCode.NOT_FOUND,
        ClassicRankErrorCode.AUTH_FAILED,
    }
)


@dataclass(frozen=True, slots=True)
class CharacterProfileItems:
    """Reusable Components V2 items for a ClassicRank character profile card."""

    items: tuple[discord.ui.Item, ...]
    profile_section: discord.ui.Section | None
    thumbnail: discord.ui.Thumbnail | None


class CharacterRosterSelect(discord.ui.Select[discord.ui.LayoutView]):
    """Caller-only character select dropdown that opens a `CharacterView` card for the chosen roster entry."""

    def __init__(
        self,
        *,
        on_capture_message: Callable[[discord.Interaction], None],
        on_reset_selection: Callable[[], Awaitable[None]],
        placeholder: str = ROSTER_SELECT_PLACEHOLDER,
    ) -> None:
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=[],
        )
        self._on_capture_message = on_capture_message
        self._on_reset_selection = on_reset_selection
        self._character_names_by_value: dict[str, str] = {}

    @property
    def has_options(self) -> bool:
        """Returns True when the dropdown currently holds at least one selectable character."""
        return bool(self.options)

    def sync_entries(
        self,
        *,
        entries: Sequence[CharacterRosterEntry],
        start_index: int = 1,
    ) -> None:
        """Rebuilds dropdown options and value-to-character-name mapping for the active roster page."""
        options, names_by_value = build_character_roster_select_options(
            entries=entries,
            start_index=start_index,
        )
        self.options = options
        self._character_names_by_value = names_by_value

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ViewContextMixin):
            return

        # Snapshot the selected option before yielding to async authorization, since a concurrent
        # page turn or mode switch can replace the dropdown's options map while we await.
        selected_value = self.values[0] if self.values else None
        character_name = self._character_names_by_value.get(selected_value) if selected_value is not None else None

        self._on_capture_message(interaction)

        # Only the user who invoked the parent roster card can open character profiles from it.
        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            deferred_mode=DeferredNoticeMode.PUBLIC_THINKING,
        ):
            return

        guild_id = getattr(interaction.guild, "id", None) or getattr(view.guild, "id", None)

        # Always clear the dropdown selection on the roster card once authorized, even if lookup or send fails.
        try:
            # Step 1: Verify the snapshotted character name resolved cleanly.
            if character_name is None:
                await send_ephemeral_followup_notice(interaction=interaction, message=GENERIC_ERROR)
                return

            # Step 2: Validate and fetch the ClassicRank profile just like `/characters view`.
            try:
                normalized_name = normalize_classicrank_lookup_name(raw_name=character_name)
                result = await lookup_classicrank_character(name=normalized_name)
            except ClassicRankError as err:
                if err.code not in _SILENT_CLASSICRANK_ERROR_CODES:
                    logger.warning(
                        "ClassicRank lookup failed (%s) for %r in server %s",
                        err.code.value,
                        character_name,
                        guild_id,
                    )
                await send_ephemeral_followup_notice(
                    interaction=interaction,
                    message=format_classicrank_error_message(error=err),
                )
                return
            except Exception:
                logger.exception(
                    "Failed to view ClassicRank character %r from roster select in server %s",
                    character_name,
                    guild_id,
                )
                await send_ephemeral_followup_notice(interaction=interaction, message=GENERIC_ERROR)
                return

            # Step 3: Send the character card publicly.
            character_view = CharacterView(result=result, embed_color=view.embed_color)
            await interaction.followup.send(
                view=character_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        finally:
            await self._on_reset_selection()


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
