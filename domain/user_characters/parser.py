"""Pure mention-command syntax parsing for `@grouchibot characters ...`."""

import re
from dataclasses import dataclass
from typing import Final, Literal

from domain.user_characters.errors import UserCharactersError, UserCharactersErrorCode
from domain.user_characters.rules import normalize_character_name, require_character_name
from utils.mentions import (
    UserMentionErrorReason,
    UserMentionParseError,
    extract_leading_user_mention_id,
    extract_user_mentions,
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


def _split_head(*, text: str) -> tuple[str, str]:
    stripped = text.lstrip()
    match = _HEAD_TOKEN_RE.match(stripped)
    if match is None:
        return "", ""
    return match.group(1), match.group(2) or ""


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

    subcommand_token, remaining_args = _split_head(text=extracted.trailing_text)
    subcommand = subcommand_token.lower()
    if subcommand not in {"add", "remove"}:
        raise UserCharactersError.parse(code=UserCharactersErrorCode.PARSE_ADMIN_USAGE, action="admin")

    target_user_id = extracted.user_ids[0]
    if author_id is not None and target_user_id == author_id:
        self_action: UserCharactersMentionAction = "add" if subcommand == "add" else "remove"
        name = require_character_name(raw_name=remaining_args, action=self_action)
        return ParsedUserCharactersSyntax(action=self_action, character_name=name)

    admin_action: UserCharactersMentionAction = "admin_add" if subcommand == "add" else "admin_remove"
    name = require_character_name(raw_name=remaining_args, action=admin_action)
    return ParsedUserCharactersSyntax(
        action=admin_action,
        character_name=name,
        target_user_id=target_user_id,
    )


def is_admin_target_syntax(*, args: str | None) -> bool:
    """Returns True when `args` starts with a `<@id>` / `<@!id>` user mention."""
    return extract_leading_user_mention_id(text=args) is not None


def parse_who_character_name(*, raw_args: str | None) -> str:
    """Extracts and validates the character name for mention `who [is] <character_name>` commands."""
    if raw_args is None:
        return require_character_name(raw_name=None, action="who")

    # Normalize first so invisible characters or extra whitespace do not hide a leading "is" token.
    normalized = normalize_character_name(name=raw_args)
    if normalized is None:
        return require_character_name(raw_name="", action="who")

    # Strip a single standalone leading "is" token before length validation so names like "isabel" stay intact
    # and a 25-character name after "is " still passes.
    first_token, rest = _split_head(text=normalized)
    candidate = rest if first_token.lower() == "is" else normalized
    return require_character_name(raw_name=candidate, action="who")


def parse_user_characters_command_syntax(
    *,
    args: str | None,
    author_id: int | None = None,
) -> ParsedUserCharactersSyntax:
    """Parses `@grouchibot characters ...` subcommand routing and raw arguments."""
    if args is None or not args.strip():
        return ParsedUserCharactersSyntax(action="help")

    first_token, remaining_args = _split_head(text=args)
    subcommand = first_token.lower()

    if is_admin_target_syntax(args=args):
        return _parse_admin_target_syntax(args=args, author_id=author_id)

    if subcommand == "help":
        if remaining_args.strip():
            raise UserCharactersError.parse(
                code=UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS,
                action="help",
            )
        return ParsedUserCharactersSyntax(action="help")

    if subcommand in {"add", "remove"}:
        action: UserCharactersMentionAction = "add" if subcommand == "add" else "remove"
        name = require_character_name(raw_name=remaining_args, action=action)
        return ParsedUserCharactersSyntax(action=action, character_name=name)

    if subcommand == "view":
        raw_name = remaining_args.strip()
        if not raw_name:
            raise UserCharactersError.name_missing(action="view")
        return ParsedUserCharactersSyntax(action="view", character_name=raw_name)

    if subcommand == "who":
        name = parse_who_character_name(raw_args=remaining_args)
        return ParsedUserCharactersSyntax(action="who", character_name=name)

    if subcommand == "list":
        if not remaining_args.strip():
            return ParsedUserCharactersSyntax(action="list")
        try:
            extracted = extract_user_mentions(
                text=remaining_args,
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
        action=subcommand,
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
