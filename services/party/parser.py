import re
from dataclasses import dataclass
from typing import Final, Literal

import discord
from discord.ext import commands

from db.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS
from services.party.errors import (
    PartyBotTargetError,
    PartyGuildOnlyError,
    PartyMemberNotFoundError,
    PartyParseError,
    PartyParseReason,
    PartyServiceError,
)
from services.party.validation import validate_party_alias, validate_party_announcement
from utils.user import (
    UserMentionErrorReason,
    UserMentionParseError,
    extract_user_mentions,
    is_bot_or_system_user,
    resolve_guild_member,
)

PartyMentionAction = Literal[
    "help",
    "create",
    "list",
    "view",
    "join",
    "leave",
    "self",
    "add",
    "remove",
    "edit",
    "promote",
    "demote",
    "delete",
    "announce",
]

_HEAD_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^(\S+)(?:\s+([\s\S]*))?$")

_PARTY_USER_MENTION_ERROR_REASONS: Final[dict[UserMentionErrorReason, PartyParseReason]] = {
    "missing": "missing_targets",
    "role": "role_target",
    "mass_mention": "mass_mention_target",
    "multiple": "multiple_targets",
    "too_many": "too_many_targets",
    "invalid_trailing": "invalid_target_usage",
}

_ALIAS_REQUIRED_PREFIX_ACTIONS: Final[frozenset[str]] = frozenset({"view", "join", "leave"})
_ALIAS_FIRST_ACTIONS: Final[frozenset[str]] = frozenset(
    {"self", "add", "remove", "kick", "edit", "promote", "demote", "delete", "announce"}
)
_NO_EXTRA_ALIAS_SUBACTIONS: Final[frozenset[str]] = frozenset({"view", "join", "leave", "self", "edit", "delete"})


@dataclass(frozen=True, slots=True)
class ParsedPartySyntax:
    """Syntactically parsed `@grouchibot party ...` command tokens prior to member resolution."""

    action: PartyMentionAction
    alias: str | None = None
    target_user_ids: tuple[int, ...] = ()
    raw_announcement: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedPartyMentionCommand:
    """Validated and target-resolved `@grouchibot party ...` command payload."""

    action: PartyMentionAction
    alias: str | None = None
    targets: tuple[discord.Member, ...] = ()
    target_user_id: int | None = None
    target_user_ids: tuple[int, ...] = ()
    announcement: str | None = None


@dataclass(frozen=True, slots=True)
class PartyMentionParseResult:
    """Outcome of parsing and resolving a `@grouchibot party ...` mention command."""

    command: ParsedPartyMentionCommand | None = None
    error: PartyServiceError | None = None

    @property
    def success(self) -> bool:
        """Returns True when parsing and resolution succeeded without errors."""
        return self.error is None and self.command is not None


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
        raise PartyParseError(
            reason=_PARTY_USER_MENTION_ERROR_REASONS[err.reason],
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
        raise PartyParseError(
            reason=_PARTY_USER_MENTION_ERROR_REASONS[err.reason],
            action=action,
            alias=alias,
        ) from err
    return extracted.user_ids[0]


def parse_party_command_syntax(*, args: str | None) -> ParsedPartySyntax:
    """Parses `@grouchibot party ...` subcommand/alias routing and raw arguments."""
    if args is None or not args.strip():
        return ParsedPartySyntax(action="help")

    first_token, rest0 = _split_head(text=args)
    cmd0 = first_token.lower()

    if cmd0 in {"help", "create", "list"}:
        if rest0.strip():
            raise PartyParseError(reason="unexpected_args", action=cmd0)
        return ParsedPartySyntax(action=cmd0)

    if cmd0 in _ALIAS_REQUIRED_PREFIX_ACTIONS:
        if not rest0.strip():
            raise PartyParseError(reason="missing_alias", action=cmd0)
        alias_token, rest1 = _split_head(text=rest0)
        if rest1.strip():
            raise PartyParseError(reason="unexpected_args", action=cmd0)
        alias = validate_party_alias(alias=alias_token)
        return ParsedPartySyntax(action=cmd0, alias=alias)

    if cmd0 in _ALIAS_FIRST_ACTIONS:
        normalized_verb = "remove" if cmd0 == "kick" else cmd0
        raise PartyParseError(reason="alias_first_usage", action=normalized_verb, token=cmd0)

    alias = validate_party_alias(alias=first_token)
    if not rest0.strip():
        return ParsedPartySyntax(action="view", alias=alias)

    second_token, rest1 = _split_head(text=rest0)
    cmd1 = second_token.lower()

    if cmd1 in _NO_EXTRA_ALIAS_SUBACTIONS:
        if rest1.strip():
            raise PartyParseError(reason="unexpected_args", action=cmd1, alias=alias)
        return ParsedPartySyntax(action=cmd1, alias=alias)

    if cmd1 == "add":
        target_ids = extract_party_target_ids(
            args=rest1,
            action="add",
            alias=alias,
            max_targets=PARTY_MAX_MEMBERS,
        )
        return ParsedPartySyntax(action="add", alias=alias, target_user_ids=tuple(target_ids))

    if cmd1 in {"remove", "kick"}:
        target_id = extract_single_party_target_id(args=rest1, action="remove", alias=alias)
        return ParsedPartySyntax(action="remove", alias=alias, target_user_ids=(target_id,))

    if cmd1 in {"promote", "demote"}:
        target_ids = extract_party_target_ids(
            args=rest1,
            action=cmd1,
            alias=alias,
            max_targets=PARTY_MAX_LEADERS,
        )
        return ParsedPartySyntax(action=cmd1, alias=alias, target_user_ids=tuple(target_ids))

    if cmd1 == "announce":
        if not rest1.strip():
            raise PartyParseError(reason="missing_announcement", action="announce", alias=alias)
        return ParsedPartySyntax(action="announce", alias=alias, raw_announcement=rest1)

    raise PartyParseError(reason="unknown_action", action=cmd1, alias=alias, token=second_token)


async def _resolve_target_member(
    *,
    context: commands.Context,
    actor: object,
    user_id: int,
) -> discord.Member | None:
    """Resolves a target member without REST calls when matching `context.author` or local caches."""
    if isinstance(actor, discord.Member) and actor.id == user_id:
        return actor
    return await resolve_guild_member(context=context, token=f"<@{user_id}>")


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
    """Parses `@grouchibot party ...` mention arguments and resolves target members/announcements."""
    guild = getattr(context, "guild", None)
    if guild is None:
        return PartyMentionParseResult(error=PartyGuildOnlyError())

    actor = getattr(context, "author", None)
    if actor is None:
        raise ValueError("context.author is required")

    try:
        syntax = parse_party_command_syntax(args=args)
    except PartyServiceError as err:
        return PartyMentionParseResult(error=err)

    if syntax.action in {"add", "promote"}:
        resolved_members: list[discord.Member] = []
        for user_id in syntax.target_user_ids:
            member = await _resolve_target_member(context=context, actor=actor, user_id=user_id)
            if member is None:
                return PartyMentionParseResult(error=PartyMemberNotFoundError(user_id=user_id))
            if is_bot_or_system_user(member):
                return PartyMentionParseResult(error=PartyBotTargetError.from_user(user=member, action=syntax.action))
            resolved_members.append(member)
        return PartyMentionParseResult(
            command=ParsedPartyMentionCommand(
                action=syntax.action,
                alias=syntax.alias,
                targets=tuple(resolved_members),
            )
        )

    if syntax.action == "demote":
        for user_id in syntax.target_user_ids:
            local_user = _find_local_user_object(context=context, user_id=user_id)
            if local_user is not None and is_bot_or_system_user(local_user):
                return PartyMentionParseResult(error=PartyBotTargetError.from_user(user=local_user, action="demote"))
        return PartyMentionParseResult(
            command=ParsedPartyMentionCommand(
                action="demote",
                alias=syntax.alias,
                target_user_ids=syntax.target_user_ids,
            )
        )

    if syntax.action == "remove":
        target_id = syntax.target_user_ids[0]
        local_user = _find_local_user_object(context=context, user_id=target_id)
        if local_user is not None and is_bot_or_system_user(local_user):
            return PartyMentionParseResult(error=PartyBotTargetError.from_user(user=local_user, action="remove"))
        return PartyMentionParseResult(
            command=ParsedPartyMentionCommand(
                action="remove",
                alias=syntax.alias,
                target_user_id=target_id,
            )
        )

    if syntax.action == "announce":
        role_mentions = getattr(getattr(context, "message", None), "role_mentions", ()) or ()
        try:
            sanitized = validate_party_announcement(
                message=syntax.raw_announcement,
                guild=guild,
                role_mentions=role_mentions,
            )
        except PartyServiceError as err:
            return PartyMentionParseResult(error=err)
        return PartyMentionParseResult(
            command=ParsedPartyMentionCommand(
                action="announce",
                alias=syntax.alias,
                announcement=sanitized,
            )
        )

    return PartyMentionParseResult(
        command=ParsedPartyMentionCommand(
            action=syntax.action,
            alias=syntax.alias,
        )
    )
