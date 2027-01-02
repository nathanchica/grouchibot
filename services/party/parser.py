import re
from dataclasses import dataclass
from typing import Final, Literal

import discord
from discord.ext import commands

from data.party.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS
from services.party.errors import PartyError, PartyErrorCode
from services.party.validation import validate_party_alias
from utils.mentions import UserMentionErrorReason, UserMentionParseError, extract_user_mentions
from utils.user import is_bot_or_system_user, resolve_guild_member_by_id

PartyMentionAction = Literal[
    "help",
    "create",
    "list",
    "view",
    "join",
    "leave",
    "self",
    "availability",
    "add",
    "remove",
    "move",
    "edit",
    "promote",
    "demote",
    "delete",
]

_CANONICAL_PARTY_MENTION_ACTIONS: Final[dict[str, PartyMentionAction]] = {
    "help": "help",
    "create": "create",
    "list": "list",
    "view": "view",
    "join": "join",
    "leave": "leave",
    "self": "self",
    "availability": "availability",
    "add": "add",
    "remove": "remove",
    "move": "move",
    "edit": "edit",
    "promote": "promote",
    "demote": "demote",
    "delete": "delete",
}

_HEAD_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^(\S+)(?:\s+([\s\S]*))?$")

_PARTY_USER_MENTION_ERROR_CODES: Final[dict[UserMentionErrorReason, PartyErrorCode]] = {
    "missing": PartyErrorCode.PARSE_MISSING_TARGETS,
    "role": PartyErrorCode.PARSE_ROLE_TARGET,
    "mass_mention": PartyErrorCode.PARSE_MASS_MENTION_TARGET,
    "multiple": PartyErrorCode.PARSE_MULTIPLE_TARGETS,
    "too_many": PartyErrorCode.PARSE_TOO_MANY_TARGETS,
    "invalid_trailing": PartyErrorCode.PARSE_INVALID_TARGET_USAGE,
}


@dataclass(frozen=True, slots=True)
class ParsedPartySyntax:
    """Syntactically parsed `@grouchibot party ...` command tokens prior to member resolution."""

    action: PartyMentionAction
    alias: str | None = None
    from_alias: str | None = None
    to_alias: str | None = None
    target_user_ids: tuple[int, ...] = ()
    raw_when: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedPartyMentionCommand:
    """Validated and target-resolved `@grouchibot party ...` command payload."""

    action: PartyMentionAction
    alias: str | None = None
    from_alias: str | None = None
    to_alias: str | None = None
    targets: tuple[discord.Member, ...] = ()
    target_user_id: int | None = None
    target_user_ids: tuple[int, ...] = ()
    raw_when: str | None = None


@dataclass(frozen=True, slots=True)
class PartyMentionParseResult:
    """Outcome of parsing and resolving a `@grouchibot party ...` mention command."""

    command: ParsedPartyMentionCommand | None = None
    error: PartyError | None = None
    action: PartyMentionAction | None = None

    @property
    def success(self) -> bool:
        """Returns True when parsing and resolution succeeded without errors."""
        return self.error is None and self.command is not None

    @property
    def resolved_action(self) -> PartyMentionAction | None:
        """Returns the canonical party subcommand action when known (even on parse rejection)."""
        return self.command.action if self.command is not None else self.action


def _split_head(*, text: str) -> tuple[str, str]:
    stripped = text.lstrip()
    match = _HEAD_TOKEN_RE.match(stripped)
    if match is None:
        return "", ""
    return match.group(1), match.group(2) or ""


def extract_party_target_ids(
    *,
    args: str | None,
    action: Literal["add", "promote", "demote"],
    alias: str,
    max_targets: int = PARTY_MAX_MEMBERS,
) -> list[int]:
    """Extracts 1+ deduplicated explicit `<@id>` / `<@!id>` target IDs for multi-target party actions."""
    try:
        extracted = extract_user_mentions(
            text=args,
            max_targets=max_targets,
            allow_trailing=False,
        )
    except UserMentionParseError as err:
        raise PartyError.parse(
            code=_PARTY_USER_MENTION_ERROR_CODES[err.reason],
            action=action,
            alias=alias,
            max_targets=err.max_targets,
        ) from err
    return list(extracted.user_ids)


def extract_party_add_target_ids(*, args: str | None, alias: str) -> list[int]:
    """Extracts 1+ deduplicated explicit `<@id>` / `<@!id>` target IDs for `party <alias> add`."""
    return extract_party_target_ids(
        args=args,
        action="add",
        alias=alias,
        max_targets=PARTY_MAX_MEMBERS,
    )


def extract_single_party_target_id(
    *,
    args: str | None,
    action: Literal["remove"],
    alias: str,
) -> int:
    """Extracts exactly one explicit `<@id>` / `<@!id>` target ID for `remove`/`kick`."""
    try:
        extracted = extract_user_mentions(
            text=args,
            max_targets=1,
            allow_trailing=False,
        )
    except UserMentionParseError as err:
        raise PartyError.parse(
            code=_PARTY_USER_MENTION_ERROR_CODES[err.reason],
            action=action,
            alias=alias,
        ) from err
    return extracted.user_ids[0]


def _parse_move_syntax(*, rest: str) -> ParsedPartySyntax:
    if not rest.strip():
        raise PartyError.parse(code=PartyErrorCode.PARSE_MISSING_TARGETS, action="move")

    target_token, after_target = _split_head(text=rest)
    try:
        extracted = extract_user_mentions(
            text=target_token,
            max_targets=1,
            allow_trailing=False,
        )
    except UserMentionParseError as err:
        raise PartyError.parse(
            code=_PARTY_USER_MENTION_ERROR_CODES[err.reason],
            action="move",
        ) from err
    target_id = extracted.user_ids[0]

    if not after_target.strip():
        raise PartyError.parse(code=PartyErrorCode.PARSE_MISSING_ALIAS, action="move")

    from_token, after_from = _split_head(text=after_target)
    try:
        extract_user_mentions(
            text=from_token,
            max_targets=1,
            allow_trailing=True,
        )
    except UserMentionParseError as err:
        if err.reason in {"multiple", "role", "mass_mention"}:
            raise PartyError.parse(
                code=_PARTY_USER_MENTION_ERROR_CODES[err.reason],
                action="move",
            ) from err
    else:
        raise PartyError.parse(code=PartyErrorCode.PARSE_MULTIPLE_TARGETS, action="move")

    if not after_from.strip():
        raise PartyError.parse(code=PartyErrorCode.PARSE_MISSING_ALIAS, action="move")

    to_token, trailing = _split_head(text=after_from)
    if trailing.strip():
        raise PartyError.parse(code=PartyErrorCode.PARSE_UNEXPECTED_ARGS, action="move")

    from_alias = validate_party_alias(alias=from_token)
    to_alias = validate_party_alias(alias=to_token)
    return ParsedPartySyntax(
        action="move",
        from_alias=from_alias,
        to_alias=to_alias,
        target_user_ids=(target_id,),
    )


def parse_party_command_syntax(*, args: str | None) -> ParsedPartySyntax:
    """Parses `@grouchibot party ...` subcommand/alias routing and raw arguments."""
    if args is None or not args.strip():
        return ParsedPartySyntax(action="help")

    first_token, rest0 = _split_head(text=args)
    cmd0 = first_token.lower()

    # Step 1: Handle prefix-form commands (`party help`, `party view <alias>`, `party move ...`)
    # and reject alias-first verbs used without a leading alias.
    match cmd0:
        case "help" | "create" | "list":
            if rest0.strip():
                raise PartyError.parse(code=PartyErrorCode.PARSE_UNEXPECTED_ARGS, action=cmd0)
            return ParsedPartySyntax(action=cmd0)
        case "view" | "join" | "leave":
            if not rest0.strip():
                raise PartyError.parse(code=PartyErrorCode.PARSE_MISSING_ALIAS, action=cmd0)
            alias_token, rest1 = _split_head(text=rest0)
            if rest1.strip():
                raise PartyError.parse(code=PartyErrorCode.PARSE_UNEXPECTED_ARGS, action=cmd0)
            alias = validate_party_alias(alias=alias_token)
            return ParsedPartySyntax(action=cmd0, alias=alias)
        case "move" | "mv":
            return _parse_move_syntax(rest=rest0)
        case "self" | "availability" | "avail" | "add" | "remove" | "kick" | "edit" | "promote" | "demote" | "delete":
            if cmd0 == "kick":
                normalized_verb = "remove"
            elif cmd0 == "avail":
                normalized_verb = "availability"
            else:
                normalized_verb = cmd0
            raise PartyError.parse(
                code=PartyErrorCode.PARSE_ALIAS_FIRST_USAGE,
                action=normalized_verb,
                token=cmd0,
            )
        case _:
            pass

    # Step 2: Otherwise treat the first token as a party alias and dispatch its optional subcommand.
    alias = validate_party_alias(alias=first_token)
    if not rest0.strip():
        return ParsedPartySyntax(action="view", alias=alias)

    second_token, rest1 = _split_head(text=rest0)
    cmd1 = second_token.lower()

    match cmd1:
        case "availability" | "avail":
            cleaned_when = rest1.strip()
            return ParsedPartySyntax(
                action="availability",
                alias=alias,
                raw_when=cleaned_when or None,
            )
        case "view" | "join" | "leave" | "self" | "edit" | "delete":
            if rest1.strip():
                raise PartyError.parse(
                    code=PartyErrorCode.PARSE_UNEXPECTED_ARGS,
                    action=cmd1,
                    alias=alias,
                )
            return ParsedPartySyntax(action=cmd1, alias=alias)
        case "add":
            if not rest1.strip():
                return ParsedPartySyntax(action="add", alias=alias)
            target_ids = extract_party_target_ids(
                args=rest1,
                action="add",
                alias=alias,
                max_targets=PARTY_MAX_MEMBERS,
            )
            return ParsedPartySyntax(action="add", alias=alias, target_user_ids=tuple(target_ids))
        case "remove" | "kick":
            target_id = extract_single_party_target_id(args=rest1, action="remove", alias=alias)
            return ParsedPartySyntax(action="remove", alias=alias, target_user_ids=(target_id,))
        case "promote" | "demote":
            target_ids = extract_party_target_ids(
                args=rest1,
                action=cmd1,
                alias=alias,
                max_targets=PARTY_MAX_LEADERS,
            )
            return ParsedPartySyntax(action=cmd1, alias=alias, target_user_ids=tuple(target_ids))
        case _:
            raise PartyError.parse(
                code=PartyErrorCode.PARSE_UNKNOWN_ACTION,
                action=cmd1,
                alias=alias,
                token=second_token,
            )


def _find_local_user_object(*, context: commands.Context, user_id: int) -> object | None:
    """Looks up a user locally without network calls so departed members are not blocked on `remove`."""
    actor = getattr(context, "author", None)
    if actor is not None and getattr(actor, "id", None) == user_id:
        return actor
    guild = getattr(context, "guild", None)
    if guild is not None:
        member = guild.get_member(user_id)
        if member is not None:
            return member
    mentions = getattr(getattr(context, "message", None), "mentions", ()) or ()
    mentioned = discord.utils.get(mentions, id=user_id)
    if mentioned is not None:
        return mentioned
    bot = getattr(context, "bot", None)
    if bot is not None:
        return bot.get_user(user_id)
    return None


async def parse_party_mention_args(
    *,
    context: commands.Context,
    args: str | None,
) -> PartyMentionParseResult:
    """Parses `@grouchibot party ...` mention arguments and resolves target members."""
    guild = getattr(context, "guild", None)
    if guild is None:
        return PartyMentionParseResult(error=PartyError.guild_only())

    if getattr(context, "author", None) is None:
        raise ValueError("context.author is required")

    try:
        syntax = parse_party_command_syntax(args=args)
    except PartyError as err:
        resolved_action: PartyMentionAction | None = None
        if err.code is not PartyErrorCode.PARSE_UNKNOWN_ACTION:
            err_action = getattr(err.context, "action", None)
            if isinstance(err_action, str):
                resolved_action = _CANONICAL_PARTY_MENTION_ACTIONS.get(err_action)
        return PartyMentionParseResult(error=err, action=resolved_action)

    if syntax.action in {"add", "promote"}:
        resolved_members: list[discord.Member] = []
        for user_id in syntax.target_user_ids:
            member = await resolve_guild_member_by_id(context=context, user_id=user_id)
            if member is None:
                return PartyMentionParseResult(
                    error=PartyError.member_not_found(user_id=user_id),
                    action=syntax.action,
                )
            if is_bot_or_system_user(member):
                return PartyMentionParseResult(
                    error=PartyError.bot_target(user=member, action=syntax.action),
                    action=syntax.action,
                )
            resolved_members.append(member)
        return PartyMentionParseResult(
            command=ParsedPartyMentionCommand(
                action=syntax.action,
                alias=syntax.alias,
                targets=tuple(resolved_members),
            ),
            action=syntax.action,
        )

    if syntax.action == "move":
        target_id = syntax.target_user_ids[0]
        member = await resolve_guild_member_by_id(context=context, user_id=target_id)
        if member is None:
            return PartyMentionParseResult(
                error=PartyError.member_not_found(user_id=target_id),
                action="move",
            )
        if is_bot_or_system_user(member):
            return PartyMentionParseResult(
                error=PartyError.bot_target(user=member, action="move"),
                action="move",
            )
        return PartyMentionParseResult(
            command=ParsedPartyMentionCommand(
                action="move",
                from_alias=syntax.from_alias,
                to_alias=syntax.to_alias,
                targets=(member,),
            ),
            action="move",
        )

    if syntax.action == "demote":
        for user_id in syntax.target_user_ids:
            local_user = _find_local_user_object(context=context, user_id=user_id)
            if local_user is not None and is_bot_or_system_user(local_user):
                return PartyMentionParseResult(
                    error=PartyError.bot_target(user=local_user, action="demote"),
                    action="demote",
                )
        return PartyMentionParseResult(
            command=ParsedPartyMentionCommand(
                action="demote",
                alias=syntax.alias,
                target_user_ids=syntax.target_user_ids,
            ),
            action="demote",
        )

    if syntax.action == "remove":
        target_id = syntax.target_user_ids[0]
        local_user = _find_local_user_object(context=context, user_id=target_id)
        if local_user is not None and is_bot_or_system_user(local_user):
            return PartyMentionParseResult(
                error=PartyError.bot_target(user=local_user, action="remove"),
                action="remove",
            )
        return PartyMentionParseResult(
            command=ParsedPartyMentionCommand(
                action="remove",
                alias=syntax.alias,
                target_user_id=target_id,
            ),
            action="remove",
        )

    return PartyMentionParseResult(
        command=ParsedPartyMentionCommand(
            action=syntax.action,
            alias=syntax.alias,
            raw_when=syntax.raw_when,
        ),
        action=syntax.action,
    )
