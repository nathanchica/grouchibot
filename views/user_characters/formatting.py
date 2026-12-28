import math
from collections.abc import Sequence
from typing import Final, assert_never

import discord

from data.classicrank.constants import CLASSICRANK_URL_MAX_LENGTH
from data.classicrank.types import ClassicRankCharacter
from data.common.validators import normalize_http_url
from data.server_config.constants import DEFAULT_EMBED_COLOR
from data.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH, USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter
from services.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_LIST_SOURCE_FOOTER,
)
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.types import ClassicRankLookupResult
from services.errors import CommonErrorCode
from services.user_characters.errors import (
    UserCharactersError,
    UserCharactersErrorCode,
)
from services.user_characters.types import (
    CharacterOwnerLookupResult,
    FoundCharacterRegistration,
    MissingCharacterRegistration,
    PrepareAddUserCharacterResult,
    RemoveUserCharacterResult,
    ServerCharactersSnapshot,
    UnavailableCharacterRegistration,
    UnregisteredServerMemberEntry,
    UserCharactersSnapshot,
)
from utils.constants import GUILD_ONLY_ERROR
from utils.text import (
    escape_discord_text,
    format_bounded_discord_text,
    format_code_preview,
    normalize_single_line,
)
from views.classicrank.formatting import format_classicrank_source_footer
from views.common import format_user_profile_link, require_positive_int
from views.roster import (
    DEFAULT_ROSTER_PAGE_SIZE,
    ROSTER_VIEW_TIMEOUT_SECONDS,
    CharacterRosterEntry,
    compute_roster_index_width,
    format_roster_index_code,
)

USER_CHARACTERS_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
SERVER_CHARACTERS_LIST_TITLE: Final[str] = "## Server Characters"
SERVER_CHARACTERS_HEADER_NAME_MAX_LENGTH: Final[int] = 100
SERVER_CHARACTERS_EMPTY_MESSAGE: Final[str] = (
    "No characters have been registered in this server yet.\nUse `/characters add <name>` to add one."
)
SERVER_CHARACTERS_PAGE_SIZE: Final[int] = DEFAULT_ROSTER_PAGE_SIZE
UNREGISTERED_MEMBERS_LIST_TITLE: Final[str] = "## Unregistered Members"
UNREGISTERED_MEMBERS_INCOMPLETE_NOTICE: Final[str] = "Member list may be incomplete (showing cached members only)."
UNREGISTERED_MEMBERS_PAGE_SIZE: Final[int] = 25
UNREGISTERED_MEMBER_NAME_MAX_LENGTH: Final[int] = 32
UNREGISTERED_MEMBERS_TIMEOUT_SECONDS: Final[float] = ROSTER_VIEW_TIMEOUT_SECONDS
MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH: Final[int] = 100
CHARACTER_REGISTER_CONFIRM_TIMEOUT_SECONDS: Final[float] = 60.0
CHARACTER_REGISTER_CONFIRM_PROMPT: Final[str] = "Please confirm that this is your character"
CHARACTER_REGISTER_CONFIRMED_MESSAGE: Final[str] = "Character successfully registered"
CHARACTER_REGISTER_CANCELLED_MESSAGE: Final[str] = "Character registration cancelled"
CHARACTER_REGISTER_TIMEOUT_MESSAGE: Final[str] = "Character registration timed out"
CHARACTER_NOT_REGISTERED_MESSAGE: Final[str] = "That character is not registered."


def format_character_autocomplete_label(*, character: UserCharacter) -> str:
    """Formats a slash-command autocomplete label capped at Discord's 100-character limit."""
    name = character.name
    if len(name) <= MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH:
        return name
    return name[: MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH - 3].rstrip() + "..."


def format_character_removed_message(*, result: RemoveUserCharacterResult, target_user_id: int | None = None) -> str:
    """Formats confirmation text after removing a registered character (optionally on behalf of another user)."""
    escaped_name = escape_discord_text(text=result.character.name)
    if target_user_id is not None:
        return f"Removed character **{escaped_name}** from <@{target_user_id}>."
    return f"Removed character **{escaped_name}**."


def format_character_who_message(*, result: CharacterOwnerLookupResult) -> str:
    """Formats the plain-text character owner lookup reply with a non-pinging masked profile link."""
    # Leave escape_brackets=False so line-leading block markdown (#, >, -) and links are escaped.
    escaped_name = escape_discord_text(text=result.character.name)
    profile_link = format_user_profile_link(
        user_id=result.user_id,
        display_name=result.display_name,
        suppress_embeds=True,
    )
    return f"{escaped_name} is {profile_link}"


def format_character_registered_message(*, target_user_id: int | None = None) -> str:
    """Formats the success status after a character registration is confirmed."""
    if target_user_id is not None:
        return f"{CHARACTER_REGISTER_CONFIRMED_MESSAGE} to <@{target_user_id}>"
    return CHARACTER_REGISTER_CONFIRMED_MESSAGE


def format_unverified_character_header(*, character_name: str) -> str:
    """Formats the card heading when no ClassicRank profile was fetched for a character."""
    normalized = normalize_single_line(text=character_name) or "Unknown Character"
    escaped = escape_discord_text(text=normalized, escape_brackets=True)
    return f"## {escaped}"


def format_character_register_prompt(
    *,
    prepared: PrepareAddUserCharacterResult,
    target_user_id: int | None = None,
) -> str:
    """Formats the registration confirmation prompt based on the ClassicRank lookup outcome."""
    escaped_name = escape_discord_text(text=prepared.character_name, escape_brackets=True)
    target = f"<@{target_user_id}>" if target_user_id is not None else None
    confirm_line = (
        f"Are you sure the name is correct and still want to register **{escaped_name}** to {target}?"
        if target is not None
        else f"Are you sure you typed your character name correctly and still want to register **{escaped_name}**?"
    )
    match prepared:
        case FoundCharacterRegistration():
            if target is not None:
                return f"Please confirm that this is {target}'s character"
            return CHARACTER_REGISTER_CONFIRM_PROMPT
        case MissingCharacterRegistration():
            owner_scope = "the character" if target is not None else "your character"
            return (
                f"Character **{escaped_name}** was not found on ClassicRank. "
                f"That character might not have been scanned yet, or {owner_scope} may be in a different world "
                "(only Windia is currently supported).\n"
                f"{confirm_line}"
            )
        case UnavailableCharacterRegistration():
            return f"Could not fetch character info for **{escaped_name}** from ClassicRank right now.\n{confirm_line}"
        case _:
            assert_never(prepared)


def _normalize_profile_url(*, profile_url: str | None) -> str | None:
    if profile_url is None:
        return None
    return normalize_http_url(url=profile_url, max_length=CLASSICRANK_URL_MAX_LENGTH)


def format_user_character_list_entry(
    *,
    index: int,
    character: UserCharacter,
    classicrank_character: ClassicRankCharacter | None = None,
) -> str:
    """Formats a numbered character list line with optional ClassicRank link, job, and level."""
    escaped_name = escape_discord_text(text=character.name, escape_brackets=True)
    if classicrank_character is None:
        return f"**{index}.** {escaped_name}"

    profile_url = _normalize_profile_url(profile_url=classicrank_character.profile_url)
    name_display = f"[{escaped_name}]({profile_url})" if profile_url is not None else escaped_name

    raw_job = normalize_single_line(text=classicrank_character.job) if classicrank_character.job is not None else None
    if raw_job is not None:
        job_display = escape_discord_text(text=raw_job, escape_brackets=True)
        details = f"{job_display} Lv. {classicrank_character.level}"
    else:
        details = f"Lv. {classicrank_character.level}"

    return f"**{index}.** {name_display} ({details})"


def build_user_characters_list_embed(
    *,
    snapshot: UserCharactersSnapshot,
    target: discord.Member | discord.User,
    is_self: bool = False,
    embed_color: int = USER_CHARACTERS_EMBED_COLOR,
) -> discord.Embed:
    """Builds a themed Embed listing a user's registered characters in oldest-first insert order."""
    raw_name = getattr(target, "display_name", None)
    display_name = normalize_single_line(text=raw_name) if isinstance(raw_name, str) else None
    if display_name is None:
        display_name = f"User {snapshot.user_id}"

    avatar = getattr(target, "display_avatar", None)
    raw_url = getattr(avatar, "url", None) if avatar is not None else None
    icon_url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None

    if not snapshot.characters:
        if is_self:
            description = "You haven't registered any characters yet.\nUse `/characters add <name>` to add one."
        else:
            description = f"<@{snapshot.user_id}> hasn't registered any characters yet."
    else:
        resolved_entries = [(char, snapshot.get_classicrank_character(name=char.name)) for char in snapshot.characters]
        description = "\n".join(
            format_user_character_list_entry(
                index=index,
                character=char,
                classicrank_character=cr_char,
            )
            for index, (char, cr_char) in enumerate(resolved_entries, start=1)
        )
        # Embed footers do not render clickable links, so append ClassicRank attribution to description.
        if any(cr_char is not None for _, cr_char in resolved_entries):
            description = f"{description}\n\n{CLASSICRANK_LIST_SOURCE_FOOTER}"

    embed = discord.Embed(description=description, color=embed_color)
    embed.set_author(name=f"{display_name}'s Characters", icon_url=icon_url)
    embed.set_footer(text=f"{len(snapshot.characters)}/{snapshot.max_characters} characters")
    return embed


def _normalize_job_family_label(*, job_family: str | None) -> str | None:
    if job_family is None:
        return None
    normalized = normalize_single_line(text=job_family)
    if normalized is None:
        return None
    return escape_discord_text(text=normalized, escape_brackets=True)


def format_server_characters_filtered_header(
    *,
    base_header: str,
    role_id: int | None = None,
    job_family: str | None = None,
) -> str:
    """Appends active role and/or job family filter subtext to a server characters list heading."""
    parts: list[str] = []
    if role_id is not None:
        parts.append(f"Role: <@&{role_id}>")
    escaped_job = _normalize_job_family_label(job_family=job_family)
    if escaped_job is not None:
        parts.append(f"Job: {escaped_job}")
    if not parts:
        return base_header
    return f"{base_header}\n-# {' • '.join(parts)}"


def format_server_characters_list_header(
    *,
    guild: discord.Guild | None,
    role_id: int | None = None,
    job_family: str | None = None,
) -> str:
    """Formats the server characters list heading using the guild name, falling back to `Server Characters`."""
    raw_name = getattr(guild, "name", None) if guild is not None else None
    normalized = normalize_single_line(text=raw_name) if isinstance(raw_name, str) else None
    if normalized is None:
        base_header = SERVER_CHARACTERS_LIST_TITLE
    else:
        escaped = format_bounded_discord_text(
            text=normalized,
            max_length=SERVER_CHARACTERS_HEADER_NAME_MAX_LENGTH,
            escape_brackets=True,
        )
        base_header = f"## {escaped}" if escaped else SERVER_CHARACTERS_LIST_TITLE
    return format_server_characters_filtered_header(
        base_header=base_header,
        role_id=role_id,
        job_family=job_family,
    )


def format_server_characters_empty_text(
    *,
    role_id: int | None = None,
    job_family: str | None = None,
) -> str:
    """Formats the empty-state message for the server characters list with optional role and job filters."""
    escaped_job = _normalize_job_family_label(job_family=job_family)
    if role_id is None and escaped_job is None:
        return SERVER_CHARACTERS_EMPTY_MESSAGE
    if role_id is not None and escaped_job is None:
        return f"No registered characters were found for members with <@&{role_id}>."
    if role_id is None and escaped_job is not None:
        return f"No registered **{escaped_job}** characters were found in this server."
    return f"No registered **{escaped_job}** characters were found for members with <@&{role_id}>."


def build_server_characters_roster_entries(
    *,
    snapshot: ServerCharactersSnapshot,
) -> list[CharacterRosterEntry]:
    """Converts a `ServerCharactersSnapshot` into `CharacterRosterEntry` rows for roster rendering."""
    return [
        CharacterRosterEntry(
            user_id=entry.user_id,
            display_name=entry.display_name,
            character_name=entry.character_name,
            character_job=entry.character_job,
            character_level=entry.character_level,
            character_job_family=entry.character_job_family,
        )
        for entry in snapshot.entries
    ]


def format_unregistered_members_header(
    *,
    role_id: int | None = None,
    member_cache_incomplete: bool = False,
) -> str:
    """Formats the unregistered members heading with optional role filter and partial-cache subtext lines."""
    lines = [UNREGISTERED_MEMBERS_LIST_TITLE]
    if role_id is not None:
        lines.append(f"-# Role: <@&{role_id}>")
    if member_cache_incomplete:
        lines.append(f"-# Note: {UNREGISTERED_MEMBERS_INCOMPLETE_NOTICE}")
    return "\n".join(lines)


def format_unregistered_members_empty_text(
    *,
    role_id: int | None = None,
    eligible_member_count: int = 0,
    member_cache_incomplete: bool = False,
) -> str:
    """Formats the empty-state message distinguishing no matching members from everyone registered."""
    if member_cache_incomplete:
        if eligible_member_count <= 0:
            if role_id is not None:
                return f"No cached members with <@&{role_id}> were found."
            return "Could not load the server member list right now. Please try again shortly."
        if role_id is not None:
            return f"All cached members with <@&{role_id}> have registered a character."
        return "All cached server members have registered a character."

    if eligible_member_count <= 0:
        if role_id is not None:
            return f"No members with <@&{role_id}> were found."
        return "No members were found in this server."
    if role_id is not None:
        return f"All members with <@&{role_id}> have registered a character."
    return "All server members have registered a character."


def format_unregistered_member_row(
    *,
    user_id: int,
    display_name: str | None = None,
    index: int = 1,
    index_width: int | None = None,
    max_name_length: int = UNREGISTERED_MEMBER_NAME_MAX_LENGTH,
) -> str:
    """Formats one code-numbered unregistered member line with a clickable masked profile link."""
    index_code = format_roster_index_code(index=index, index_width=index_width)
    # Use a masked profile link so members uncached on the viewer's client never render as @unknown-user.
    profile_link = format_user_profile_link(
        user_id=user_id,
        display_name=display_name,
        max_length=max_name_length,
    )
    return f"{index_code} {profile_link}"


def format_unregistered_members_body(
    *,
    entries: Sequence[UnregisteredServerMemberEntry],
    empty_text: str,
    start_index: int = 1,
) -> str:
    """Formats a page of unregistered server members with uniform code-block number alignment."""
    resolved_start = require_positive_int(value=start_index, name="start_index")
    if not entries:
        return empty_text
    index_width = compute_roster_index_width(start_index=resolved_start, count=len(entries))
    return "\n".join(
        format_unregistered_member_row(
            user_id=entry.user_id,
            display_name=entry.display_name,
            index=row_index,
            index_width=index_width,
        )
        for row_index, entry in enumerate(entries, start=resolved_start)
    )


def _format_classicrank_world_label(*, world: str) -> str:
    cleaned = world.strip().replace("_", " ").replace("-", " ")
    if not cleaned:
        return CLASSICRANK_DEFAULT_WORLD.title()
    return cleaned.title()


def format_character_view_header(*, character: ClassicRankCharacter) -> str:
    """Formats the character heading (linked to ClassicRank when `profile_url` is set)."""
    raw_display = (
        normalize_single_line(text=character.display_name)
        or normalize_single_line(text=character.name)
        or "Unknown Character"
    )
    profile_url = _normalize_profile_url(profile_url=character.profile_url)
    escaped_display = escape_discord_text(text=raw_display, escape_brackets=True)
    if profile_url is not None:
        return f"## [{escaped_display}]({profile_url})"
    return f"## {escaped_display}"


def format_character_view_details(*, character: ClassicRankCharacter) -> str:
    """Formats the stacked Job, Level, Guild, and In-Game Fame lines for `CharacterView`."""
    raw_job = normalize_single_line(text=character.job) if character.job is not None else None
    job_display = escape_discord_text(text=raw_job, escape_brackets=True) if raw_job is not None else "Unknown"
    raw_guild = normalize_single_line(text=character.guild_name) if character.guild_name is not None else None
    guild_display = escape_discord_text(text=raw_guild, escape_brackets=True) if raw_guild is not None else "N/A"
    return "\n".join(
        (
            f"- **Job:** {job_display}",
            f"- **Level:** {character.level}",
            f"- **Guild:** {guild_display}",
            f"- **In-Game Fame:** {character.fame}",
        )
    )


def format_character_view_footer(*, result: ClassicRankLookupResult) -> str:
    """Formats the clickable ClassicRank source and UTC timestamp footer subtext."""
    return format_classicrank_source_footer(timestamp=result.fetched_at)


def format_classicrank_error_message(*, error: ClassicRankError) -> str:
    """Formats a user-facing error message for ClassicRank lookup validation and API failures."""
    ctx = error.context
    match error.code:
        case ClassicRankErrorCode.INVALID_NAME:
            if ctx.reason in {"empty", "not_a_string"}:
                return "Please provide a character name to view."
            if ctx.reason == "whitespace":
                return "Invalid character name: character names cannot contain spaces."
            if ctx.reason == "too_long":
                return f"Character name must be {CLASSICRANK_CHARACTER_NAME_MAX_LENGTH} characters or fewer."
            if ctx.reason in {"unsafe_chars", "invalid_chars"}:
                return "Invalid character name. Please check the spelling and remove any special characters."
            if ctx.name:
                return f"Invalid character name **{escape_discord_text(text=ctx.name)}**."
            return "Invalid character name."
        case ClassicRankErrorCode.NOT_FOUND:
            world_label = _format_classicrank_world_label(world=ctx.world or CLASSICRANK_DEFAULT_WORLD)
            if ctx.name:
                escaped_name = escape_discord_text(text=ctx.name)
                return f"Could not find character **{escaped_name}** in {world_label} on ClassicRank."
            return "Could not find that character on ClassicRank."
        case ClassicRankErrorCode.RATE_LIMITED:
            if ctx.retry_after_seconds is not None and 0 < ctx.retry_after_seconds <= 120:
                secs = max(1, math.ceil(ctx.retry_after_seconds))
                unit = "second" if secs == 1 else "seconds"
                return f"ClassicRank is currently rate-limiting requests. Please try again in about {secs} {unit}."
            return "ClassicRank is currently rate-limiting requests. Please try again later."
        case ClassicRankErrorCode.AUTH_FAILED:
            return "ClassicRank lookups are temporarily unavailable. Please try again later."
        case ClassicRankErrorCode.UPSTREAM_UNAVAILABLE:
            return "ClassicRank is currently unreachable. Please try again later."
        case ClassicRankErrorCode.INVALID_RESPONSE:
            return "Received an unexpected response from ClassicRank. Please try again later."
        case _:
            assert_never(error.code)


def format_user_characters_error_message(*, error: UserCharactersError, target_user_id: int | None = None) -> str:
    """Formats a user-facing error message for expected user characters domain and validation rejections."""
    if error.code is CommonErrorCode.GUILD_ONLY:
        return GUILD_ONLY_ERROR

    ctx = error.context
    target = f"<@{target_user_id}>" if target_user_id is not None else None
    is_admin_action = ctx.action is not None and ctx.action.startswith("admin")
    match error.code:
        case UserCharactersErrorCode.NAME_MISSING:
            if ctx.action == "admin_add":
                return "Please provide a character name to add (Usage: `characters @user add <character_name>`)."
            if ctx.action == "admin_remove":
                return "Please provide a character name to remove (Usage: `characters @user remove <character_name>`)."
            if is_admin_action:
                return "Please provide a character name (Usage: `characters @user add|remove <character_name>`)."
            if ctx.action == "add":
                return "Please provide a character name to add (Usage: `characters add <character_name>`)."
            if ctx.action == "remove":
                return "Please provide a character name to remove (Usage: `characters remove <character_name>`)."
            if ctx.action == "view":
                return "Please provide a character name to view (Usage: `characters view <character_name>`)."
            if ctx.action == "who":
                return "Please provide a character name to look up (Usage: `who <character_name>`)."
            return "Character name cannot be empty."
        case UserCharactersErrorCode.NAME_TOO_LONG:
            max_len = ctx.limit if ctx.limit is not None else USER_CHARACTER_NAME_MAX_LENGTH
            return f"Character name must be {max_len} characters or fewer."
        case UserCharactersErrorCode.ALREADY_EXISTS:
            if target is not None and ctx.name:
                return f"{target} has already registered character **{escape_discord_text(text=ctx.name)}**."
            if target is not None:
                return f"{target} has already registered that character."
            if ctx.name:
                return f"You have already registered character **{escape_discord_text(text=ctx.name)}**."
            return "You have already registered that character."
        case UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER:
            if target is not None and ctx.name and ctx.user_id:
                return (
                    f"Character **{escape_discord_text(text=ctx.name)}** is already registered by "
                    f"<@{ctx.user_id}>. Remove it from their list first."
                )
            if ctx.name:
                return f"Character **{escape_discord_text(text=ctx.name)}** is already registered by another user."
            return "That character is already registered by another user."
        case UserCharactersErrorCode.CAPACITY_REACHED:
            max_chars = ctx.limit if ctx.limit is not None else USER_MAX_CHARACTERS
            if target is not None:
                return f"{target} already has the maximum of {max_chars} characters. Remove one before adding another."
            return f"You can register at most {max_chars} characters. Remove one before adding another."
        case UserCharactersErrorCode.CHARACTER_NOT_FOUND:
            if target is not None and ctx.name:
                return f"{target} doesn't have a registered character named **{escape_discord_text(text=ctx.name)}**."
            if ctx.name:
                return f"You don't have a registered character named **{escape_discord_text(text=ctx.name)}**."
            return "Could not find that registered character."
        case UserCharactersErrorCode.CHARACTER_NOT_REGISTERED:
            return CHARACTER_NOT_REGISTERED_MESSAGE
        case UserCharactersErrorCode.MEMBER_NOT_FOUND:
            if ctx.user_id:
                return f"Could not find server member <@{ctx.user_id}>."
            return "Could not find that server member."
        case UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS:
            if ctx.action == "help":
                return "Usage: `characters help`"
            return "Unexpected extra arguments. Run `characters` for usage."
        case UserCharactersErrorCode.PARSE_UNKNOWN_ACTION:
            safe_token = format_code_preview(text=ctx.token or "")
            return f"Unknown characters subcommand `{safe_token}`. Run `characters` for usage."
        case UserCharactersErrorCode.BOT_TARGET:
            return "Bots cannot have registered characters."
        case UserCharactersErrorCode.PARSE_ADMIN_USAGE:
            return "Usage: `characters @user add <character_name>` or `characters @user remove <character_name>`"
        case UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS:
            if is_admin_action:
                return "Please mention only one user (Usage: `characters @user add|remove <character_name>`)."
            return "Please mention only one user (Usage: `characters list [@user]`)."
        case UserCharactersErrorCode.PARSE_ROLE_TARGET:
            return "You cannot list characters for a role. Mention a server member instead."
        case UserCharactersErrorCode.PARSE_MASS_MENTION_TARGET:
            return "You cannot list characters for `@everyone` or `@here`. Mention a server member instead."
        case UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE:
            return "Usage: `characters list [@user]`"
        case _:
            assert_never(error.code)
