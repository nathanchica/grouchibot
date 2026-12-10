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
    extract_user_mentions,
    resolve_guild_member_by_id,
)

UserCharactersMentionAction = Literal["help", "list", "add", "remove", "view"]

_CANONICAL_USER_CHARACTERS_MENTION_ACTIONS: Final[dict[str, UserCharactersMentionAction]] = {
    "help": "help",
    "list": "list",
    "add": "add",
    "remove": "remove",
    "view": "view",
}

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


@dataclass(frozen=True, slots=True)
class ParsedUserCharactersMentionCommand:
    """Validated and target-resolved `@grouchibot characters ...` command payload."""

    action: UserCharactersMentionAction
    character_name: str | None = None
    target_member: discord.Member | None = None


@dataclass(frozen=True, slots=True)
class UserCharactersMentionParseResult:
    """Outcome of parsing and resolving a `@grouchibot characters ...` mention command."""

    command: ParsedUserCharactersMentionCommand | None = None
    error: UserCharactersError | None = None
    action: UserCharactersMentionAction | None = None

    @property
    def success(self) -> bool:
        """Returns True when parsing and resolution succeeded without errors."""
        return self.error is None and self.command is not None

    @property
    def resolved_action(self) -> UserCharactersMentionAction | None:
        """Returns the canonical characters subcommand action when known (even on parse rejection)."""
        return self.command.action if self.command is not None else self.action


def _split_head(*, text: str) -> tuple[str, str]:
    stripped = text.lstrip()
    match = _HEAD_TOKEN_RE.match(stripped)
    if match is None:
        return "", ""
    return match.group(1), match.group(2) or ""


def parse_user_characters_command_syntax(*, args: str | None) -> ParsedUserCharactersSyntax:
    """Parses `@grouchibot characters ...` subcommand routing and raw arguments."""
    if args is None or not args.strip():
        return ParsedUserCharactersSyntax(action="help")

    first_token, rest0 = _split_head(text=args)
    cmd0 = first_token.lower()

    if cmd0 == "help":
        if rest0.strip():
            raise UserCharactersError.parse(
                code=UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS,
                action="help",
            )
        return ParsedUserCharactersSyntax(action="help")

    if cmd0 in {"add", "remove"}:
        name = validate_character_name(raw_name=rest0, action=cmd0)
        return ParsedUserCharactersSyntax(action=cmd0, character_name=name)

    if cmd0 == "view":
        raw_name = rest0.strip()
        if not raw_name:
            raise UserCharactersError.name_missing(action="view")
        return ParsedUserCharactersSyntax(action="view", character_name=raw_name)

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


async def parse_user_characters_mention_args(
    *,
    context: commands.Context,
    args: str | None,
) -> UserCharactersMentionParseResult:
    """Parses `@grouchibot characters ...` mention arguments and resolves any list target member."""
    guild = getattr(context, "guild", None)
    if guild is None:
        return UserCharactersMentionParseResult(error=UserCharactersError.guild_only())

    if getattr(context, "author", None) is None:
        raise ValueError("context.author is required")

    try:
        syntax = parse_user_characters_command_syntax(args=args)
    except UserCharactersError as err:
        resolved_action: UserCharactersMentionAction | None = None
        if err.code is not UserCharactersErrorCode.PARSE_UNKNOWN_ACTION:
            err_action = getattr(err.context, "action", None)
            if isinstance(err_action, str):
                resolved_action = _CANONICAL_USER_CHARACTERS_MENTION_ACTIONS.get(err_action)
        return UserCharactersMentionParseResult(error=err, action=resolved_action)

    if syntax.action == "list" and syntax.target_user_id is not None:
        member = await resolve_guild_member_by_id(
            context=context,
            user_id=syntax.target_user_id,
        )
        if member is None:
            return UserCharactersMentionParseResult(
                error=UserCharactersError.member_not_found(user_id=syntax.target_user_id, action="list"),
                action="list",
            )
        return UserCharactersMentionParseResult(
            command=ParsedUserCharactersMentionCommand(
                action="list",
                target_member=member,
            ),
            action="list",
        )

    return UserCharactersMentionParseResult(
        command=ParsedUserCharactersMentionCommand(
            action=syntax.action,
            character_name=syntax.character_name,
        ),
        action=syntax.action,
    )
