import re
from dataclasses import dataclass
from typing import Final, Literal

import discord
from discord.ext import commands

from services.user_characters.actions import validate_character_name
from services.user_characters.errors import UserCharactersError, UserCharactersErrorCode
from utils.user import (
    UserMentionErrorReason,
    UserMentionParseError,
    extract_leading_user_mention_id,
    extract_user_mentions,
    is_bot_or_system_user,
    resolve_guild_member_by_id,
)

UserCharactersMentionAction = Literal["help", "list", "add", "remove", "view", "who", "admin_add", "admin_remove"]

_CANONICAL_USER_CHARACTERS_MENTION_ACTIONS: Final[dict[str, UserCharactersMentionAction]] = {
    "help": "help",
    "list": "list",
    "add": "add",
    "remove": "remove",
    "view": "view",
    "who": "who",
    "admin_add": "admin_add",
    "admin_remove": "admin_remove",
}

_ADMIN_ACTIONS: Final[frozenset[str]] = frozenset({"admin_add", "admin_remove"})

_HEAD_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^(\S+)(?:\s+([\s\S]*))?$")

_LIST_MENTION_ERROR_CODES: Final[dict[UserMentionErrorReason, UserCharactersErrorCode]] = {
    "missing": UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE,
    "role": UserCharactersErrorCode.PARSE_ROLE_TARGET,
    "mass_mention": UserCharactersErrorCode.PARSE_MASS_MENTION_TARGET,
    "multiple": UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS,
    "too_many": UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS,
    "invalid_trailing": UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE,
}


@dataclass(frozen=True, slots=True)
class ParsedUserCharactersSyntax:
    """Syntactically parsed `@grouchibot characters ...` command tokens prior to member resolution."""

    action: UserCharactersMentionAction
    character_name: str | None = None
    target_user_id: int | None = None

    @property
    def is_admin_action(self) -> bool:
        """Returns True when the parsed action targets another user as an admin command."""
        return self.action in _ADMIN_ACTIONS


@dataclass(frozen=True, slots=True)
class ParsedUserCharactersMentionCommand:
    """Validated and target-resolved `@grouchibot characters ...` command payload."""

    action: UserCharactersMentionAction
    character_name: str | None = None
    target_member: discord.Member | None = None

    @property
    def is_admin_action(self) -> bool:
        """Returns True when the resolved command targets another user as an admin action."""
        return self.action in _ADMIN_ACTIONS


def _split_head(*, text: str) -> tuple[str, str]:
    stripped = text.lstrip()
    match = _HEAD_TOKEN_RE.match(stripped)
    if match is None:
        return "", ""
    return match.group(1), match.group(2) or ""


def is_admin_target_syntax(*, args: str | None) -> bool:
    """Returns True when `args` starts with a `<@id>` / `<@!id>` user mention."""
    return extract_leading_user_mention_id(text=args) is not None


def _parse_admin_target_syntax(*, args: str, author_id: int | None = None) -> ParsedUserCharactersSyntax:
    try:
        extracted = extract_user_mentions(text=args, max_targets=1, allow_trailing=True)
    except UserMentionParseError as err:
        code = (
            UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS
            if err.reason in ("multiple", "too_many")
            else UserCharactersErrorCode.PARSE_ADMIN_USAGE
        )
        raise UserCharactersError.parse(code=code, action="admin") from err

    sub_token, rest = _split_head(text=extracted.trailing_text)
    sub = sub_token.lower()
    if sub not in {"add", "remove"}:
        raise UserCharactersError.parse(code=UserCharactersErrorCode.PARSE_ADMIN_USAGE, action="admin")

    target_user_id = extracted.user_ids[0]
    if author_id is not None and target_user_id == author_id:
        self_action: UserCharactersMentionAction = "add" if sub == "add" else "remove"
        name = validate_character_name(raw_name=rest, action=self_action)
        return ParsedUserCharactersSyntax(action=self_action, character_name=name)

    admin_action: UserCharactersMentionAction = "admin_add" if sub == "add" else "admin_remove"
    name = validate_character_name(raw_name=rest, action=admin_action)
    return ParsedUserCharactersSyntax(
        action=admin_action,
        character_name=name,
        target_user_id=target_user_id,
    )


def parse_user_characters_command_syntax(
    *,
    args: str | None,
    author_id: int | None = None,
) -> ParsedUserCharactersSyntax:
    """Parses `@grouchibot characters ...` subcommand routing and raw arguments."""
    if args is None or not args.strip():
        return ParsedUserCharactersSyntax(action="help")

    first_token, rest0 = _split_head(text=args)
    cmd0 = first_token.lower()

    if is_admin_target_syntax(args=args):
        return _parse_admin_target_syntax(args=args, author_id=author_id)

    if cmd0 == "help":
        if rest0.strip():
            raise UserCharactersError.parse(
                code=UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS,
                action="help",
            )
        return ParsedUserCharactersSyntax(action="help")

    if cmd0 in {"add", "remove"}:
        action: UserCharactersMentionAction = "add" if cmd0 == "add" else "remove"
        name = validate_character_name(raw_name=rest0, action=action)
        return ParsedUserCharactersSyntax(action=action, character_name=name)

    if cmd0 == "view":
        raw_name = rest0.strip()
        if not raw_name:
            raise UserCharactersError.name_missing(action="view")
        return ParsedUserCharactersSyntax(action="view", character_name=raw_name)

    if cmd0 == "who":
        name = validate_character_name(raw_name=rest0, action="who")
        return ParsedUserCharactersSyntax(action="who", character_name=name)

    if cmd0 == "list":
        if not rest0.strip():
            return ParsedUserCharactersSyntax(action="list")
        try:
            extracted = extract_user_mentions(
                text=rest0,
                max_targets=1,
                allow_trailing=False,
            )
        except UserMentionParseError as err:
            raise UserCharactersError.parse(
                code=_LIST_MENTION_ERROR_CODES[err.reason],
                action="list",
            ) from err
        return ParsedUserCharactersSyntax(action="list", target_user_id=extracted.user_ids[0])

    raise UserCharactersError.parse(
        code=UserCharactersErrorCode.PARSE_UNKNOWN_ACTION,
        action=cmd0,
        token=first_token,
    )


def resolve_mention_error_action(*, error: UserCharactersError) -> UserCharactersMentionAction | None:
    """Returns the canonical mention subcommand action for a parse/validation error when known."""
    if error.code is UserCharactersErrorCode.PARSE_UNKNOWN_ACTION:
        return None
    err_action = error.context.action
    if err_action is not None:
        return _CANONICAL_USER_CHARACTERS_MENTION_ACTIONS.get(err_action)
    return None


def is_admin_parse_error(*, error: UserCharactersError) -> bool:
    """Returns True when a `UserCharactersError` originated from admin target syntax."""
    err_action = error.context.action
    return err_action == "admin" or err_action in _ADMIN_ACTIONS


async def resolve_user_characters_mention_command(
    *,
    context: commands.Context,
    syntax: ParsedUserCharactersSyntax,
) -> ParsedUserCharactersMentionCommand:
    """Resolves guild target members for a syntactically parsed `@grouchibot characters ...` command."""
    if getattr(context, "guild", None) is None:
        raise UserCharactersError.guild_only()

    author = getattr(context, "author", None)
    if author is None:
        raise ValueError("context.author is required")

    if syntax.is_admin_action and syntax.target_user_id is not None:
        if syntax.target_user_id == author.id:
            self_action: UserCharactersMentionAction = "add" if syntax.action == "admin_add" else "remove"
            return ParsedUserCharactersMentionCommand(
                action=self_action,
                character_name=syntax.character_name,
            )
        member = await resolve_guild_member_by_id(context=context, user_id=syntax.target_user_id)
        if member is None:
            raise UserCharactersError.member_not_found(user_id=syntax.target_user_id, action=syntax.action)
        if is_bot_or_system_user(member):
            raise UserCharactersError.bot_target(user_id=member.id, action=syntax.action)
        return ParsedUserCharactersMentionCommand(
            action=syntax.action,
            character_name=syntax.character_name,
            target_member=member,
        )

    if syntax.action == "list" and syntax.target_user_id is not None:
        member = await resolve_guild_member_by_id(
            context=context,
            user_id=syntax.target_user_id,
        )
        if member is None:
            raise UserCharactersError.member_not_found(user_id=syntax.target_user_id, action="list")
        return ParsedUserCharactersMentionCommand(
            action="list",
            target_member=member,
        )

    return ParsedUserCharactersMentionCommand(
        action=syntax.action,
        character_name=syntax.character_name,
    )
