from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from data.classicrank.types import ClassicRankCharacter
from data.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH, USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter
from services.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_LIST_SOURCE_FOOTER,
    CLASSICRANK_SITE_URL,
)
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode, ClassicRankErrorContext
from services.classicrank.types import (
    ClassicRankBatchLookupResult,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from services.user_characters.errors import (
    UserCharactersError,
    UserCharactersErrorCode,
    UserCharactersErrorContext,
)
from services.user_characters.types import (
    CharacterOwnerLookupResult,
    FoundCharacterRegistration,
    MissingCharacterRegistration,
    RemoveUserCharacterResult,
    ServerCharacterEntry,
    ServerCharactersSnapshot,
    UnavailableCharacterRegistration,
    UnregisteredServerMemberEntry,
    UserCharactersSnapshot,
)
from utils.constants import GUILD_ONLY_ERROR
from views.roster import ROSTER_INDEX_PAD_CHAR, CharacterRosterEntry
from views.user_characters.formatting import (
    CHARACTER_NOT_REGISTERED_MESSAGE,
    CHARACTER_REGISTER_CONFIRM_PROMPT,
    MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH,
    SERVER_CHARACTERS_EMPTY_MESSAGE,
    SERVER_CHARACTERS_HEADER_NAME_MAX_LENGTH,
    SERVER_CHARACTERS_LIST_TITLE,
    UNREGISTERED_MEMBERS_INCOMPLETE_NOTICE,
    UNREGISTERED_MEMBERS_LIST_TITLE,
    USER_CHARACTERS_EMBED_COLOR,
    build_server_characters_roster_entries,
    build_user_characters_list_embed,
    format_character_autocomplete_label,
    format_character_register_prompt,
    format_character_registered_message,
    format_character_removed_message,
    format_character_view_details,
    format_character_view_footer,
    format_character_view_header,
    format_character_who_message,
    format_classicrank_error_message,
    format_server_characters_empty_text,
    format_server_characters_filtered_header,
    format_server_characters_list_header,
    format_unregistered_member_row,
    format_unregistered_members_body,
    format_unregistered_members_empty_text,
    format_unregistered_members_header,
    format_unverified_character_header,
    format_user_character_list_entry,
    format_user_characters_error_message,
)


def _make_target(
    *,
    user_id: int = 222,
    display_name: str = "Alice",
    avatar_url: str | None = "https://cdn.discordapp.com/avatars/222/abc.png",
) -> object:
    avatar = SimpleNamespace(url=avatar_url) if avatar_url is not None else None
    return SimpleNamespace(id=user_id, display_name=display_name, display_avatar=avatar)


def test_format_character_removed_message() -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    removed = RemoveUserCharacterResult(
        character=UserCharacter(
            id=2,
            user_id=222,
            name="*@everyone*",
            normalized_name="*@everyone*",
            created_at=t0,
        ),
    )
    removed_msg = format_character_removed_message(result=removed)
    assert removed_msg == "Removed character **\\*@\u200beveryone\\***."
    assert "@everyone" not in removed_msg
    assert "@\u200beveryone" in removed_msg
    assert "\\*" in removed_msg


def test_format_character_autocomplete_label_normal_and_truncated() -> None:
    short_char = UserCharacter(id=1, user_id=222, name="Bishop", normalized_name="bishop")
    assert format_character_autocomplete_label(character=short_char) == "Bishop"

    long_char = UserCharacter(id=2, user_id=222, name="A" * 120, normalized_name="a" * 120)
    truncated = format_character_autocomplete_label(character=long_char)
    assert len(truncated) == MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH
    assert truncated.endswith("...")


def test_build_user_characters_list_embed_empty_populated_and_fallbacks() -> None:
    target = _make_target(user_id=222, display_name="Alice")

    empty_self = build_user_characters_list_embed(
        snapshot=UserCharactersSnapshot(user_id=222, characters=(), max_characters=USER_MAX_CHARACTERS),
        target=target,  # type: ignore[arg-type]
        is_self=True,
        embed_color=0xABCDEF,
    )
    assert empty_self.color is not None and empty_self.color.value == 0xABCDEF
    assert empty_self.author.name == "Alice's Characters"
    assert empty_self.author.icon_url == "https://cdn.discordapp.com/avatars/222/abc.png"
    assert empty_self.description == (
        "You haven't registered any characters yet.\nUse `/characters add <name>` to add one."
    )
    assert empty_self.footer.text == "0/10 characters"

    empty_other = build_user_characters_list_embed(
        snapshot=UserCharactersSnapshot(user_id=222, characters=(), max_characters=USER_MAX_CHARACTERS),
        target=target,  # type: ignore[arg-type]
        is_self=False,
    )
    assert empty_other.color is not None and empty_other.color.value == USER_CHARACTERS_EMBED_COLOR
    assert empty_other.description == "<@222> hasn't registered any characters yet."
    assert empty_other.footer.text == "0/10 characters"

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    chars = (
        UserCharacter(id=1, user_id=222, name="FirstChar", normalized_name="firstchar", created_at=t0),
        UserCharacter(id=2, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=t0),
        UserCharacter(id=3, user_id=222, name="*Rogue* @here", normalized_name="*rogue* @here", created_at=t0),
    )
    populated = build_user_characters_list_embed(
        snapshot=UserCharactersSnapshot(user_id=222, characters=chars, max_characters=USER_MAX_CHARACTERS),
        target=target,  # type: ignore[arg-type]
        is_self=True,
    )
    assert populated.description is not None
    lines = populated.description.splitlines()
    assert lines[0] == "**1.** FirstChar"
    assert lines[1] == "**2.** Dark Knight"
    assert lines[2].startswith("**3.** \\*Rogue\\*")
    assert "@\u200bhere" in lines[2]
    assert CLASSICRANK_LIST_SOURCE_FOOTER not in populated.description
    assert populated.footer.text == "3/10 characters"

    blank_target = _make_target(user_id=999, display_name="   ", avatar_url=None)
    fallback_embed = build_user_characters_list_embed(
        snapshot=UserCharactersSnapshot(user_id=999, characters=(), max_characters=USER_MAX_CHARACTERS),
        target=blank_target,  # type: ignore[arg-type]
    )
    assert fallback_embed.author.name == "User 999's Characters"
    assert fallback_embed.author.icon_url is None


def test_format_user_character_list_entry_and_enriched_list_embed() -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    target = _make_target(user_id=222, display_name="Alice")

    char_linked = UserCharacter(id=1, user_id=222, name="grouchi", normalized_name="grouchi", created_at=t0)
    char_unlinked = UserCharacter(id=2, user_id=222, name="NoLink", normalized_name="nolink", created_at=t0)
    char_no_job = UserCharacter(id=3, user_id=222, name="Jobless", normalized_name="jobless", created_at=t0)
    char_missing = UserCharacter(id=4, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=t0)
    char_escaped = UserCharacter(
        id=5,
        user_id=222,
        name="[Hero]* @here",
        normalized_name="[hero]* @here",
        created_at=t0,
    )

    cr_linked = ClassicRankCharacter(
        world="windia",
        name="grouchi",
        display_name="Grouchi",
        level=60,
        job="Bandit",
        fame=15,
        profile_url="  https://classicrank.com/user/windia/grouchi  ",
    )
    cr_bad_url = ClassicRankCharacter(
        world="windia",
        name="NoLink",
        display_name="NoLink",
        level=45,
        job="Cleric",
        fame=2,
        profile_url="javascript:alert(1)",
    )
    cr_no_job_linked = ClassicRankCharacter(
        world="windia",
        name="Jobless",
        display_name="Jobless",
        level=12,
        job="   ",
        fame=0,
        profile_url="https://classicrank.com/user/windia/Jobless",
    )
    cr_no_job_unlinked = ClassicRankCharacter(
        world="windia",
        name="Jobless",
        display_name="Jobless",
        level=12,
        job=None,
        fame=0,
        profile_url=None,
    )
    cr_escaped = ClassicRankCharacter(
        world="windia",
        name="[Hero]* @here",
        display_name="[Hero]* @here",
        level=75,
        job="[Crusader]* @everyone",
        fame=99,
        profile_url="https://classicrank.com/user/windia/Hero",
    )

    assert format_user_character_list_entry(index=1, character=char_linked) == "**1.** grouchi"
    assert (
        format_user_character_list_entry(index=1, character=char_linked, classicrank_character=cr_linked)
        == "**1.** [grouchi](https://classicrank.com/user/windia/grouchi) (Bandit Lv. 60)"
    )
    assert (
        format_user_character_list_entry(index=2, character=char_unlinked, classicrank_character=cr_bad_url)
        == "**2.** NoLink (Cleric Lv. 45)"
    )
    assert (
        format_user_character_list_entry(index=3, character=char_no_job, classicrank_character=cr_no_job_linked)
        == "**3.** [Jobless](https://classicrank.com/user/windia/Jobless) (Lv. 12)"
    )
    assert (
        format_user_character_list_entry(index=3, character=char_no_job, classicrank_character=cr_no_job_unlinked)
        == "**3.** Jobless (Lv. 12)"
    )

    escaped_entry = format_user_character_list_entry(index=5, character=char_escaped, classicrank_character=cr_escaped)
    assert escaped_entry == (
        "**5.** [\\[Hero\\]\\* @\u200bhere](https://classicrank.com/user/windia/Hero) "
        "(\\[Crusader\\]\\* @\u200beveryone Lv. 75)"
    )
    assert "@here" not in escaped_entry
    assert "@everyone" not in escaped_entry

    # Batch lookup uses case-insensitive matching against UserCharacter.name and omits missing entries
    batch_lookup = ClassicRankBatchLookupResult(
        results=(
            (
                "GROUCHI",
                ClassicRankLookupResult(character=cr_linked, fetched_at=t0, source=ClassicRankLookupSource.API),
            ),
            (
                "nolink",
                ClassicRankLookupResult(character=cr_bad_url, fetched_at=t0, source=ClassicRankLookupSource.CACHE),
            ),
            (
                "jobless",
                ClassicRankLookupResult(
                    character=cr_no_job_linked,
                    fetched_at=t0,
                    source=ClassicRankLookupSource.STALE_FALLBACK,
                ),
            ),
        ),
        invalid_names=("Dark Knight",),
    )
    enriched_embed = build_user_characters_list_embed(
        snapshot=UserCharactersSnapshot(
            user_id=222,
            characters=(char_linked, char_unlinked, char_no_job, char_missing),
            max_characters=USER_MAX_CHARACTERS,
            classicrank_lookup=batch_lookup,
        ),
        target=target,  # type: ignore[arg-type]
        is_self=True,
    )
    assert enriched_embed.description is not None
    assert enriched_embed.description.splitlines() == [
        "**1.** [grouchi](https://classicrank.com/user/windia/grouchi) (Bandit Lv. 60)",
        "**2.** NoLink (Cleric Lv. 45)",
        "**3.** [Jobless](https://classicrank.com/user/windia/Jobless) (Lv. 12)",
        "**4.** Dark Knight",
        "",
        CLASSICRANK_LIST_SOURCE_FOOTER,
    ]
    assert enriched_embed.footer.text == "4/10 characters"


def test_format_user_characters_error_message_exhaustive() -> None:
    assert format_user_characters_error_message(error=UserCharactersError.guild_only()) == GUILD_ONLY_ERROR

    assert (
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="add"))
        == "Please provide a character name to add (Usage: `characters add <character_name>`)."
    )
    assert (
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="remove"))
        == "Please provide a character name to remove (Usage: `characters remove <character_name>`)."
    )
    assert (
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="view"))
        == "Please provide a character name to view (Usage: `characters view <character_name>`)."
    )
    assert format_user_characters_error_message(error=UserCharactersError.name_missing()) == (
        "Character name cannot be empty."
    )

    assert format_user_characters_error_message(
        error=UserCharactersError.name_too_long(max_length=USER_CHARACTER_NAME_MAX_LENGTH)
    ) == (f"Character name must be {USER_CHARACTER_NAME_MAX_LENGTH} characters or fewer.")
    assert format_user_characters_error_message(error=UserCharactersError.name_too_long(max_length=30)) == (
        "Character name must be 30 characters or fewer."
    )

    exists_named = format_user_characters_error_message(
        error=UserCharactersError.already_exists(name="*Hero* @everyone"),
    )
    assert exists_named.startswith("You have already registered character **\\*Hero\\*")
    assert "@\u200beveryone" in exists_named

    exists_unnamed = format_user_characters_error_message(
        error=UserCharactersError(
            code=UserCharactersErrorCode.ALREADY_EXISTS,
            context=UserCharactersErrorContext(),
        ),
    )
    assert exists_unnamed == "You have already registered that character."

    other_named = format_user_characters_error_message(
        error=UserCharactersError.already_registered_by_other(name="*Hero* @everyone"),
    )
    assert other_named == "Character **\\*Hero\\* @\u200beveryone** is already registered by another user."
    assert "@everyone" not in other_named

    other_unnamed = format_user_characters_error_message(
        error=UserCharactersError(
            code=UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER,
            context=UserCharactersErrorContext(),
        ),
    )
    assert other_unnamed == "That character is already registered by another user."

    assert (
        format_user_characters_error_message(error=UserCharactersError.capacity_reached(max_characters=10))
        == "You can register at most 10 characters. Remove one before adding another."
    )

    not_found_named = format_user_characters_error_message(
        error=UserCharactersError.character_not_found(name="*Ghost*"),
    )
    assert not_found_named == "You don't have a registered character named **\\*Ghost\\***."

    not_found_unnamed = format_user_characters_error_message(
        error=UserCharactersError(
            code=UserCharactersErrorCode.CHARACTER_NOT_FOUND,
            context=UserCharactersErrorContext(),
        ),
    )
    assert not_found_unnamed == "Could not find that registered character."

    assert format_user_characters_error_message(error=UserCharactersError.member_not_found(user_id=222)) == (
        "Could not find server member <@222>."
    )

    assert (
        format_user_characters_error_message(
            error=UserCharactersError.parse(code=UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS, action="help")
        )
        == "Usage: `characters help`"
    )
    assert (
        format_user_characters_error_message(
            error=UserCharactersError.parse(code=UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS, action="other")
        )
        == "Unexpected extra arguments. Run `characters` for usage."
    )

    unknown_msg = format_user_characters_error_message(
        error=UserCharactersError.parse(
            code=UserCharactersErrorCode.PARSE_UNKNOWN_ACTION,
            action="bad",
            token="`@everyone`",
        )
    )
    assert unknown_msg == "Unknown characters subcommand `'@\u200beveryone'`. Run `characters` for usage."

    assert (
        format_user_characters_error_message(
            error=UserCharactersError.parse(code=UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS, action="list")
        )
        == "Please mention only one user (Usage: `characters list [@user]`)."
    )
    assert (
        format_user_characters_error_message(
            error=UserCharactersError.parse(code=UserCharactersErrorCode.PARSE_ROLE_TARGET, action="list")
        )
        == "You cannot list characters for a role. Mention a server member instead."
    )
    assert (
        format_user_characters_error_message(
            error=UserCharactersError.parse(code=UserCharactersErrorCode.PARSE_MASS_MENTION_TARGET, action="list")
        )
        == "You cannot list characters for `@everyone` or `@here`. Mention a server member instead."
    )
    assert (
        format_user_characters_error_message(
            error=UserCharactersError.parse(code=UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE, action="list")
        )
        == "Usage: `characters list [@user]`"
    )


def test_format_character_view_header_details_and_footer() -> None:
    linked_char = ClassicRankCharacter(
        world="windia",
        name="Asianeu",
        display_name="Asianeu",
        level=94,
        job="Hunter",
        fame=-12,
        guild_name="Hive",
        photo_url="https://classicrank.com/api/avatar/windia/Asianeu",
        profile_url="https://classicrank.com/user/windia/Asianeu",
    )
    assert format_character_view_header(character=linked_char) == (
        "## [Asianeu](https://classicrank.com/user/windia/Asianeu)"
    )
    assert format_character_view_details(character=linked_char) == (
        "- **Job:** Hunter\n- **Level:** 94\n- **Guild:** Hive\n- **In-Game Fame:** -12"
    )

    escaped_linked = ClassicRankCharacter(
        world="windia",
        name="TestChar",
        display_name="[Test]*Char* @everyone",
        level=70,
        job=None,
        fame=5,
        guild_name="[Hive]* @here",
        profile_url="  https://classicrank.com/user/windia/TestChar  ",
    )
    header = format_character_view_header(character=escaped_linked)
    assert header.startswith("## [\\[Test\\]\\*Char\\* @\u200beveryone]")
    assert header.endswith("(https://classicrank.com/user/windia/TestChar)")
    assert format_character_view_details(character=escaped_linked) == (
        "- **Job:** Unknown\n- **Level:** 70\n- **Guild:** \\[Hive\\]\\* @\u200bhere\n- **In-Game Fame:** 5"
    )

    unlinked_fallback = ClassicRankCharacter(
        world="windia",
        name="FallbackName",
        display_name="   ",
        level=50,
        job="[Warrior] *Hero* @here",
        fame=0,
        guild_name="   ",
        profile_url="   ",
    )
    assert format_character_view_header(character=unlinked_fallback) == "## FallbackName"
    assert format_character_view_details(character=unlinked_fallback) == (
        "- **Job:** \\[Warrior\\] \\*Hero\\* @\u200bhere\n- **Level:** 50\n- **Guild:** N/A\n- **In-Game Fame:** 0"
    )

    unlinked_markdown = ClassicRankCharacter(
        world="windia",
        name="PlainName",
        display_name="[label](https://example.com)",
        level=25,
        fame=0,
        profile_url=None,
    )
    assert format_character_view_header(character=unlinked_markdown) == "## \\[label\\](https://example.com)"

    blank_both = ClassicRankCharacter(
        world="windia",
        name="   ",
        display_name="   ",
        level=1,
        fame=0,
    )
    assert format_character_view_header(character=blank_both) == "## Unknown Character"

    fetched_at = datetime(2026, 12, 9, 15, 30, 0, tzinfo=UTC)
    fresh_res = ClassicRankLookupResult(
        character=linked_char,
        fetched_at=fetched_at,
        source=ClassicRankLookupSource.API,
    )
    assert format_character_view_footer(result=fresh_res) == (
        f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-09 15:30 UTC)"
    )

    naive_fetched_at = datetime(2026, 12, 9, 14, 0, 0)
    stale_res = ClassicRankLookupResult(
        character=linked_char,
        fetched_at=naive_fetched_at,
        source=ClassicRankLookupSource.STALE_FALLBACK,
    )
    assert format_character_view_footer(result=stale_res) == (
        f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-09 14:00 UTC)"
    )


def test_format_classicrank_error_message_exhaustive() -> None:
    assert (
        format_classicrank_error_message(error=ClassicRankError.invalid_name(reason="empty"))
        == "Please provide a character name to view."
    )
    assert (
        format_classicrank_error_message(error=ClassicRankError.invalid_name(reason="not_a_string"))
        == "Please provide a character name to view."
    )
    assert (
        format_classicrank_error_message(error=ClassicRankError.invalid_name(name="Dark Knight", reason="whitespace"))
        == "Invalid character name: character names cannot contain spaces."
    )
    assert (
        format_classicrank_error_message(error=ClassicRankError.invalid_name(name="x" * 30, reason="too_long"))
        == f"Character name must be {CLASSICRANK_CHARACTER_NAME_MAX_LENGTH} characters or fewer."
    )
    for reason in ("unsafe_chars", "invalid_chars"):
        assert (
            format_classicrank_error_message(error=ClassicRankError.invalid_name(name="bad/name", reason=reason))
            == "Invalid character name. Please check the spelling and remove any special characters."
        )

    fallback_named = format_classicrank_error_message(
        error=ClassicRankError.invalid_name(name="*Bad* @everyone", reason="internal_reason_secret"),
    )
    assert "internal_reason_secret" not in fallback_named
    assert "@\u200beveryone" in fallback_named
    assert "\\*Bad\\*" in fallback_named
    assert format_classicrank_error_message(error=ClassicRankError.invalid_name(reason="other")) == (
        "Invalid character name."
    )

    not_found_named = format_classicrank_error_message(
        error=ClassicRankError.not_found(name="*Ghost* @here", world="windia"),
    )
    assert not_found_named == "Could not find character **\\*Ghost\\* @\u200bhere** in Windia on ClassicRank."
    assert (
        format_classicrank_error_message(
            error=ClassicRankError(code=ClassicRankErrorCode.NOT_FOUND, context=ClassicRankErrorContext())
        )
        == "Could not find that character on ClassicRank."
    )

    assert (
        format_classicrank_error_message(error=ClassicRankError.rate_limited(retry_after_seconds=0.4))
        == "ClassicRank is currently rate-limiting requests. Please try again in about 1 second."
    )
    assert (
        format_classicrank_error_message(error=ClassicRankError.rate_limited(retry_after_seconds=45.2))
        == "ClassicRank is currently rate-limiting requests. Please try again in about 46 seconds."
    )
    for retry_after in (121.0, 0.0, None):
        assert (
            format_classicrank_error_message(error=ClassicRankError.rate_limited(retry_after_seconds=retry_after))
            == "ClassicRank is currently rate-limiting requests. Please try again later."
        )

    assert (
        format_classicrank_error_message(error=ClassicRankError.auth_failed(status_code=401))
        == "ClassicRank lookups are temporarily unavailable. Please try again later."
    )
    assert (
        format_classicrank_error_message(error=ClassicRankError.upstream_unavailable(status_code=503))
        == "ClassicRank is currently unreachable. Please try again later."
    )
    assert (
        format_classicrank_error_message(error=ClassicRankError.invalid_response(reason="bad_json"))
        == "Received an unexpected response from ClassicRank. Please try again later."
    )


def test_format_unverified_character_header_and_register_prompt() -> None:
    assert format_unverified_character_header(character_name="Asianeu") == "## Asianeu"
    assert format_unverified_character_header(character_name="   ") == "## Unknown Character"

    escaped_header = format_unverified_character_header(character_name="[a](https://x.com) *Hero* @everyone")
    assert escaped_header == "## \\[a\\](https://x.com) \\*Hero\\* @\u200beveryone"
    assert "@everyone" not in escaped_header

    lookup_res = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="Asianeu",
            display_name="Asianeu",
            level=94,
            fame=220,
        ),
        fetched_at=datetime(2026, 12, 9, 15, 30, 0, tzinfo=UTC),
        source=ClassicRankLookupSource.API,
    )
    found_prepared = FoundCharacterRegistration(character_name="Asianeu", lookup_result=lookup_res)
    assert format_character_register_prompt(prepared=found_prepared) == CHARACTER_REGISTER_CONFIRM_PROMPT

    not_found_prepared = MissingCharacterRegistration(character_name="[Ghost]* @here")
    not_found_prompt = format_character_register_prompt(prepared=not_found_prepared)
    assert "not found on ClassicRank" in not_found_prompt
    assert "might not have been scanned yet" in not_found_prompt
    assert "only Windia is currently supported" in not_found_prompt
    assert "typed your character name correctly" in not_found_prompt
    assert "**\\[Ghost\\]\\* @\u200bhere**" in not_found_prompt
    assert "@here" not in not_found_prompt

    unavailable_prepared = UnavailableCharacterRegistration(character_name="Dark Knight")
    unavailable_prompt = format_character_register_prompt(prepared=unavailable_prepared)
    assert "Could not fetch character info for **Dark Knight** from ClassicRank right now." in unavailable_prompt
    assert "typed your character name correctly" in unavailable_prompt


def test_admin_target_formatting_variants() -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    removed = RemoveUserCharacterResult(
        character=UserCharacter(id=1, user_id=5, name="Hero", normalized_name="hero", created_at=t0),
    )
    assert format_character_removed_message(result=removed, target_user_id=5) == "Removed character **Hero** from <@5>."
    assert format_character_registered_message() == "Character successfully registered"
    assert format_character_registered_message(target_user_id=5) == "Character successfully registered to <@5>"

    found = FoundCharacterRegistration(
        character_name="Hero",
        lookup_result=ClassicRankLookupResult(
            character=ClassicRankCharacter(world="windia", name="Hero", display_name="Hero", level=1, fame=0),
            fetched_at=t0,
            source=ClassicRankLookupSource.API,
        ),
    )
    assert format_character_register_prompt(prepared=found, target_user_id=5) == (
        "Please confirm that this is <@5>'s character"
    )
    for unverified in (
        MissingCharacterRegistration(character_name="Hero"),
        UnavailableCharacterRegistration(character_name="Hero"),
    ):
        prompt = format_character_register_prompt(prepared=unverified, target_user_id=5)
        assert prompt.endswith("still want to register **Hero** to <@5>?")
        assert "your character" not in prompt

    def err(code: UserCharactersErrorCode, **kw: Any) -> UserCharactersError:
        return UserCharactersError(code=code, context=UserCharactersErrorContext(**kw))

    fmt = format_user_characters_error_message
    assert fmt(error=err(UserCharactersErrorCode.ALREADY_EXISTS, name="Hero"), target_user_id=5) == (
        "<@5> has already registered character **Hero**."
    )
    assert (
        fmt(
            error=err(UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER, name="Hero", user_id="9"),
            target_user_id=5,
        )
        == "Character **Hero** is already registered by <@9>. Remove it from their list first."
    )
    assert "already registered by another user" in fmt(
        error=err(UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER, name="Hero", user_id="9"),
    )
    assert fmt(error=err(UserCharactersErrorCode.CAPACITY_REACHED, limit=10), target_user_id=5) == (
        "<@5> already has the maximum of 10 characters. Remove one before adding another."
    )
    assert fmt(error=err(UserCharactersErrorCode.CHARACTER_NOT_FOUND, name="Hero"), target_user_id=5) == (
        "<@5> doesn't have a registered character named **Hero**."
    )
    assert fmt(error=err(UserCharactersErrorCode.BOT_TARGET, user_id="5", action="admin_add")) == (
        "Bots cannot have registered characters."
    )
    assert fmt(error=err(UserCharactersErrorCode.MEMBER_NOT_FOUND, action="admin_add")) == (
        "Could not find that server member."
    )
    assert "characters @user add <character_name>" in fmt(error=err(UserCharactersErrorCode.PARSE_ADMIN_USAGE))
    assert "@user add <character_name>" in fmt(error=err(UserCharactersErrorCode.NAME_MISSING, action="admin_add"))
    assert "@user remove <character_name>" in fmt(
        error=err(UserCharactersErrorCode.NAME_MISSING, action="admin_remove")
    )
    assert "@user add|remove <character_name>" in fmt(error=err(UserCharactersErrorCode.NAME_MISSING, action="admin"))
    assert "@user add|remove" in fmt(error=err(UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS, action="admin"))


def test_build_server_characters_roster_entries() -> None:
    assert build_server_characters_roster_entries(snapshot=ServerCharactersSnapshot(server_id=111, entries=())) == []

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    snapshot = ServerCharactersSnapshot(
        server_id=111,
        entries=(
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
                    family="Warrior",
                    fame=10,
                ),
            ),
            ServerCharacterEntry(
                user_id=200,
                display_name="Bob",
                character=UserCharacter(
                    id=2, user_id=200, name="Unscanned", normalized_name="unscanned", created_at=t0
                ),
                classicrank_character=None,
            ),
        ),
    )
    assert build_server_characters_roster_entries(snapshot=snapshot) == [
        CharacterRosterEntry(
            user_id=100,
            display_name="Alice",
            character_name="HeroMain",
            character_job="Hero",
            character_level=180,
            character_job_family="Warrior",
        ),
        CharacterRosterEntry(
            user_id=200,
            display_name="Bob",
            character_name="Unscanned",
            character_job=None,
            character_level=None,
            character_job_family=None,
        ),
    ]


def test_format_server_characters_list_header() -> None:
    assert format_server_characters_list_header(guild=None) == SERVER_CHARACTERS_LIST_TITLE
    assert format_server_characters_list_header(guild=SimpleNamespace(name="   ")) == SERVER_CHARACTERS_LIST_TITLE  # type: ignore[arg-type]
    assert format_server_characters_list_header(guild=SimpleNamespace(name=123)) == SERVER_CHARACTERS_LIST_TITLE  # type: ignore[arg-type]
    assert (
        format_server_characters_list_header(guild=SimpleNamespace(name="Windia Guild"))  # type: ignore[arg-type]
        == "## Windia Guild"
    )
    assert (
        format_server_characters_list_header(guild=SimpleNamespace(name="[Windia]*\x07\n@everyone"))  # type: ignore[arg-type]
        == "## \\[Windia\\]\\* @\u200beveryone"
    )

    long_header = format_server_characters_list_header(
        guild=SimpleNamespace(name="*" * 80),  # type: ignore[arg-type]
    )
    assert long_header.startswith("## ")
    long_name_part = long_header.removeprefix("## ")
    assert len(long_name_part) <= SERVER_CHARACTERS_HEADER_NAME_MAX_LENGTH
    assert long_name_part.endswith("…")

    filtered_header = format_server_characters_list_header(
        guild=SimpleNamespace(name="Windia Guild"),  # type: ignore[arg-type]
        role_id=500,
    )
    assert filtered_header == "## Windia Guild\n-# Role: <@&500>"
    assert "\u2014" not in filtered_header

    job_header = format_server_characters_list_header(
        guild=SimpleNamespace(name="Windia Guild"),  # type: ignore[arg-type]
        job_family="Magician",
    )
    assert job_header == "## Windia Guild\n-# Job: Magician"
    assert "\u2014" not in job_header

    combined_header = format_server_characters_list_header(
        guild=SimpleNamespace(name="Windia Guild"),  # type: ignore[arg-type]
        role_id=500,
        job_family="Warrior",
    )
    assert combined_header == "## Windia Guild\n-# Role: <@&500> • Job: Warrior"
    assert "\u2014" not in combined_header

    assert format_server_characters_filtered_header(base_header="## Custom") == "## Custom"
    assert (
        format_server_characters_filtered_header(base_header="## Custom", role_id=777) == "## Custom\n-# Role: <@&777>"
    )
    assert format_server_characters_filtered_header(base_header="## Custom", job_family="   ") == "## Custom"
    assert (
        format_server_characters_filtered_header(base_header="## Custom", job_family="[Thief]*\n@everyone")
        == "## Custom\n-# Job: \\[Thief\\]\\* @\u200beveryone"
    )
    assert (
        format_server_characters_filtered_header(base_header="## Custom", role_id=777, job_family="Thief")
        == "## Custom\n-# Role: <@&777> • Job: Thief"
    )
    assert format_server_characters_empty_text() == SERVER_CHARACTERS_EMPTY_MESSAGE
    filtered_empty = format_server_characters_empty_text(role_id=777)
    assert filtered_empty == "No registered characters were found for members with <@&777>."
    assert "\u2014" not in filtered_empty
    assert format_server_characters_empty_text(job_family="   ") == SERVER_CHARACTERS_EMPTY_MESSAGE
    job_empty = format_server_characters_empty_text(job_family="Bowman")
    assert job_empty == "No registered **Bowman** characters were found in this server."
    assert "\u2014" not in job_empty
    combined_empty = format_server_characters_empty_text(role_id=777, job_family="Bowman")
    assert combined_empty == "No registered **Bowman** characters were found for members with <@&777>."
    assert "\u2014" not in combined_empty
    escaped_empty = format_server_characters_empty_text(job_family="[Pirate]*\n@here")
    assert escaped_empty == "No registered **\\[Pirate\\]\\* @\u200bhere** characters were found in this server."


def test_unregistered_members_formatting_helpers() -> None:
    assert format_unregistered_members_header() == UNREGISTERED_MEMBERS_LIST_TITLE
    assert format_unregistered_members_header(role_id=500) == f"{UNREGISTERED_MEMBERS_LIST_TITLE}\n-# Role: <@&500>"
    assert format_unregistered_members_header(member_cache_incomplete=True) == (
        f"{UNREGISTERED_MEMBERS_LIST_TITLE}\n-# Note: {UNREGISTERED_MEMBERS_INCOMPLETE_NOTICE}"
    )
    incomplete_role_header = format_unregistered_members_header(role_id=500, member_cache_incomplete=True)
    assert incomplete_role_header == (
        f"{UNREGISTERED_MEMBERS_LIST_TITLE}\n-# Role: <@&500>\n-# Note: {UNREGISTERED_MEMBERS_INCOMPLETE_NOTICE}"
    )
    assert "\u2014" not in incomplete_role_header

    assert format_unregistered_members_empty_text(role_id=None, eligible_member_count=0) == (
        "No members were found in this server."
    )
    assert format_unregistered_members_empty_text(role_id=500, eligible_member_count=0) == (
        "No members with <@&500> were found."
    )
    assert format_unregistered_members_empty_text(role_id=None, eligible_member_count=4) == (
        "All server members have registered a character."
    )
    assert format_unregistered_members_empty_text(role_id=500, eligible_member_count=4) == (
        "All members with <@&500> have registered a character."
    )
    for role_id, eligible, expected in (
        (None, 0, "Could not load the server member list right now. Please try again shortly."),
        (500, 0, "No cached members with <@&500> were found."),
        (None, 4, "All cached server members have registered a character."),
        (500, 4, "All cached members with <@&500> have registered a character."),
    ):
        text = format_unregistered_members_empty_text(
            role_id=role_id,
            eligible_member_count=eligible,
            member_cache_incomplete=True,
        )
        assert text == expected
        assert "\u2014" not in text

    assert (
        format_unregistered_member_row(user_id=101, display_name="Alice")
        == f"`{ROSTER_INDEX_PAD_CHAR}1` [Alice](https://discord.com/users/101)"
    )
    assert (
        format_unregistered_member_row(user_id=101)
        == f"`{ROSTER_INDEX_PAD_CHAR}1` [User 101](https://discord.com/users/101)"
    )
    assert (
        format_unregistered_member_row(user_id=101, display_name="   ")
        == f"`{ROSTER_INDEX_PAD_CHAR}1` [User 101](https://discord.com/users/101)"
    )
    assert (
        format_unregistered_member_row(user_id=101, display_name="Alice_Smith")
        == f"`{ROSTER_INDEX_PAD_CHAR}1` [Alice_Smith](https://discord.com/users/101)"
    )
    assert (
        format_unregistered_member_row(user_id=101, display_name="[Alice]* @everyone")
        == f"`{ROSTER_INDEX_PAD_CHAR}1` [\\[Alice\\]\\* @\u200beveryone](https://discord.com/users/101)"
    )
    assert (
        format_unregistered_member_row(user_id=101, display_name="VeryLongDisplayName", max_name_length=8)
        == f"`{ROSTER_INDEX_PAD_CHAR}1` [VeryLon…](https://discord.com/users/101)"
    )
    assert (
        format_unregistered_member_row(user_id=101, display_name="Alice", index=99, index_width=3)
        == f"`{ROSTER_INDEX_PAD_CHAR}99` [Alice](https://discord.com/users/101)"
    )
    assert (
        format_unregistered_member_row(user_id=101, display_name="Alice", index=100, index_width=3)
        == "`100` [Alice](https://discord.com/users/101)"
    )
    for bad_max_len in (0, -1, True):
        with pytest.raises(ValueError, match="max_length must be positive"):
            format_unregistered_member_row(user_id=101, display_name="Alice", max_name_length=bad_max_len)

    assert format_unregistered_members_body(entries=(), empty_text="Empty") == "Empty"

    two_digit_body = format_unregistered_members_body(
        entries=(
            UnregisteredServerMemberEntry(user_id=1, display_name="Alice"),
            UnregisteredServerMemberEntry(user_id=2, display_name="Bob"),
        ),
        empty_text="Empty",
        start_index=9,
    )
    assert (
        two_digit_body
        == f"`{ROSTER_INDEX_PAD_CHAR}9` [Alice](https://discord.com/users/1)\n`10` [Bob](https://discord.com/users/2)"
    )

    three_digit_body = format_unregistered_members_body(
        entries=(
            UnregisteredServerMemberEntry(user_id=1, display_name="Alice"),
            UnregisteredServerMemberEntry(user_id=2, display_name="Bob"),
        ),
        empty_text="Empty",
        start_index=99,
    )
    assert (
        three_digit_body
        == f"`{ROSTER_INDEX_PAD_CHAR}99` [Alice](https://discord.com/users/1)\n`100` [Bob](https://discord.com/users/2)"
    )
    assert "\u2014" not in three_digit_body

    for bad_start in (0, -1, True):
        with pytest.raises(ValueError, match="start_index must be positive"):
            format_unregistered_members_body(entries=(), empty_text="Empty", start_index=bad_start)


def test_format_character_who_message_and_errors() -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    plain_result = CharacterOwnerLookupResult(
        character=UserCharacter(id=1, user_id=101, name="Grouchi", normalized_name="grouchi", created_at=t0),
        user_id=101,
        display_name="Alice_Smith",
    )
    assert (
        format_character_who_message(result=plain_result) == "Grouchi is [Alice_Smith](<https://discord.com/users/101>)"
    )

    tricky_result = CharacterOwnerLookupResult(
        character=UserCharacter(
            id=2,
            user_id=102,
            name="[Hero]* @everyone",
            normalized_name="[hero]* @everyone",
            created_at=t0,
        ),
        user_id=102,
        display_name="[Bob]* @here",
    )
    tricky_msg = format_character_who_message(result=tricky_result)
    assert tricky_msg == "[Hero]\\* @\u200beveryone is [\\[Bob\\]\\* @\u200bhere](<https://discord.com/users/102>)"
    assert "@everyone" not in tricky_msg
    assert "@here" not in tricky_msg

    # Line-leading block markdown and masked links in character names are neutralized.
    for raw_name, expected_prefix in (
        ("# Hero", "\\# Hero"),
        ("> Hero", "\\> Hero"),
        ("- Hero", "\\- Hero"),
        ("-# Hero", "\\-# Hero"),
        ("[Hero](https://ex.com)", "\\[Hero](https://ex.com)"),
    ):
        md_result = CharacterOwnerLookupResult(
            character=UserCharacter(
                id=3,
                user_id=103,
                name=raw_name,
                normalized_name=raw_name.casefold(),
                created_at=t0,
            ),
            user_id=103,
            display_name="Carol",
        )
        assert format_character_who_message(result=md_result) == (
            f"{expected_prefix} is [Carol](<https://discord.com/users/103>)"
        )

    assert (
        format_user_characters_error_message(error=UserCharactersError.character_not_registered())
        == CHARACTER_NOT_REGISTERED_MESSAGE
        == "That character is not registered."
    )
    assert (
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="who"))
        == "Please provide a character name to look up (Usage: `who <character_name>`)."
    )
