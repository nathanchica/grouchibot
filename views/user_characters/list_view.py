from services.user_characters.types import ServerCharactersSnapshot
from views.common import ViewContext
from views.roster import CharacterRosterView
from views.user_characters.formatting import (
    SERVER_CHARACTERS_EMPTY_MESSAGE,
    SERVER_CHARACTERS_PAGE_SIZE,
    build_server_characters_roster_entries,
    format_server_characters_list_header,
)


def build_server_characters_list_view(
    *,
    view_ctx: ViewContext,
    snapshot: ServerCharactersSnapshot,
    page_size: int = SERVER_CHARACTERS_PAGE_SIZE,
) -> CharacterRosterView:
    """Builds a paginated `CharacterRosterView` listing all registered characters in a server."""
    return CharacterRosterView(
        view_ctx=view_ctx,
        header_text=format_server_characters_list_header(guild=view_ctx.guild),
        entries=build_server_characters_roster_entries(snapshot=snapshot),
        empty_text=SERVER_CHARACTERS_EMPTY_MESSAGE,
        singular="character",
        plural="characters",
        page_size=page_size,
        context_label="server characters list",
    )
