from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from data.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH, USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter
from services.user_characters.errors import (
    UserCharactersError,
    UserCharactersErrorCode,
    UserCharactersErrorContext,
)
from services.user_characters.types import (
    AddUserCharacterResult,
    RemoveUserCharacterResult,
    UserCharactersSnapshot,
)
from utils.constants import GUILD_ONLY_ERROR
from views.user_characters.formatting import (
    MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH,
    USER_CHARACTERS_EMBED_COLOR,
    build_user_characters_list_embed,
    format_character_added_message,
    format_character_autocomplete_label,
    format_character_removed_message,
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


def test_format_character_added_and_removed_messages() -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    added = AddUserCharacterResult(
        character=UserCharacter(id=1, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=t0),
    )
    assert format_character_added_message(result=added) == "Added character **Dark Knight**."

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
    assert populated.footer.text == "3/10 characters"

    blank_target = _make_target(user_id=999, display_name="   ", avatar_url=None)
    fallback_embed = build_user_characters_list_embed(
        snapshot=UserCharactersSnapshot(user_id=999, characters=(), max_characters=USER_MAX_CHARACTERS),
        target=blank_target,  # type: ignore[arg-type]
    )
    assert fallback_embed.author.name == "User 999's Characters"
    assert fallback_embed.author.icon_url is None


def test_format_user_characters_error_message_exhaustive_and_type_checks() -> None:
    assert format_user_characters_error_message(error=UserCharactersError.guild_only()) == GUILD_ONLY_ERROR

    assert (
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="add"))
        == "Please provide a character name to add (Usage: `characters add <character_name>`)."
    )
    assert (
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="remove"))
        == "Please provide a character name to remove (Usage: `characters remove <character_name>`)."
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

    with pytest.raises(TypeError, match="Unsupported user characters error"):
        format_user_characters_error_message(error=ValueError("nope"))  # type: ignore[arg-type]

    bad_guild_ctx = UserCharactersError(
        code=UserCharactersError.guild_only().code,
        context="bad",  # type: ignore[arg-type]
    )
    with pytest.raises(TypeError, match="Unsupported user characters error"):
        format_user_characters_error_message(error=bad_guild_ctx)

    bad_domain_ctx = UserCharactersError(
        code=UserCharactersErrorCode.NAME_MISSING,
        context="bad",  # type: ignore[arg-type]
    )
    with pytest.raises(TypeError, match="Unsupported user characters error"):
        format_user_characters_error_message(error=bad_domain_ctx)
