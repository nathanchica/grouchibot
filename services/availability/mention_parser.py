from dataclasses import dataclass
from typing import Final, Literal

import discord
from discord.ext import commands

from services.availability.errors import AvailabilityError, AvailabilityErrorCode
from utils.user import (
    UserMentionErrorReason,
    UserMentionParseError,
    extract_user_mentions,
    is_bot_or_system_user,
    resolve_guild_member_by_id,
)

AvailabilityMentionAction = Literal["help", "view", "edit", "special", "clear", "pause", "unpause"]

_CANONICAL_AVAILABILITY_MENTION_ACTIONS: Final[dict[str, AvailabilityMentionAction]] = {
    "help": "help",
    "view": "view",
    "edit": "edit",
    "special": "special",
    "clear": "clear",
    "pause": "pause",
    "unpause": "unpause",
}

_REDIRECT_AVAILABILITY_ACTIONS: Final[dict[str, AvailabilityMentionAction]] = {
    "edit": "edit",
    "special": "special",
    "clear": "clear",
    "pause": "pause",
    "unpause": "unpause",
}

_VIEW_MENTION_ERROR_CODES: Final[dict[UserMentionErrorReason, AvailabilityErrorCode]] = {
    "missing": AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE,
    "role": AvailabilityErrorCode.PARSE_ROLE_TARGET,
    "mass_mention": AvailabilityErrorCode.PARSE_MASS_MENTION_TARGET,
    "multiple": AvailabilityErrorCode.PARSE_MULTIPLE_TARGETS,
    "too_many": AvailabilityErrorCode.PARSE_MULTIPLE_TARGETS,
    "invalid_trailing": AvailabilityErrorCode.PARSE_INVALID_TARGET_USAGE,
}


@dataclass(frozen=True, slots=True)
class ParsedAvailabilitySyntax:
    """Syntactically parsed `@grouchibot avail ...` command tokens prior to member resolution."""

    action: AvailabilityMentionAction
    target_user_id: int | None = None


@dataclass(frozen=True, slots=True)
class ParsedAvailabilityMentionCommand:
    """Validated and target-resolved `@grouchibot avail ...` command payload."""

    action: AvailabilityMentionAction
    target_member: discord.Member | None = None


@dataclass(frozen=True, slots=True)
class AvailabilityMentionParseResult:
    """Outcome of parsing and resolving an `@grouchibot avail ...` mention command."""

    command: ParsedAvailabilityMentionCommand | None = None
    error: AvailabilityError | None = None
    action: AvailabilityMentionAction | None = None

    @property
    def success(self) -> bool:
        """Returns True when parsing and resolution succeeded without errors."""
        return self.error is None and self.command is not None

    @property
    def resolved_action(self) -> AvailabilityMentionAction | None:
        """Returns the canonical availability subcommand action when known (even on parse rejection)."""
        return self.command.action if self.command is not None else self.action


def _split_head(*, text: str) -> tuple[str, str]:
    parts = text.lstrip().split(maxsplit=1)
    if not parts:
        return "", ""
    return parts[0], parts[1] if len(parts) > 1 else ""


def _extract_view_target_id(*, text: str, unknown_action_token: str | None = None) -> int:
    try:
        extracted = extract_user_mentions(
            text=text,
            max_targets=1,
            allow_trailing=False,
        )
    except UserMentionParseError as err:
        if err.reason == "missing" and unknown_action_token is not None:
            raise AvailabilityError.parse(
                code=AvailabilityErrorCode.PARSE_UNKNOWN_ACTION,
                action=unknown_action_token.lower(),
                token=unknown_action_token,
            ) from err
        raise AvailabilityError.parse(
            code=_VIEW_MENTION_ERROR_CODES[err.reason],
            action="view",
        ) from err
    return extracted.user_ids[0]


def parse_availability_command_syntax(*, args: str | None) -> ParsedAvailabilitySyntax:
    """Parses `@grouchibot avail ...` subcommand routing and target mention tokens."""
    if args is None or not args.strip():
        return ParsedAvailabilitySyntax(action="view")

    first_token, rest0 = _split_head(text=args)
    cmd0 = first_token.lower()

    if cmd0 == "help":
        if rest0.strip():
            raise AvailabilityError.parse(
                code=AvailabilityErrorCode.PARSE_UNEXPECTED_ARGS,
                action="help",
            )
        return ParsedAvailabilitySyntax(action="help")

    if (redirect_action := _REDIRECT_AVAILABILITY_ACTIONS.get(cmd0)) is not None:
        return ParsedAvailabilitySyntax(action=redirect_action)

    if cmd0 == "view":
        if not rest0.strip():
            return ParsedAvailabilitySyntax(action="view")
        return ParsedAvailabilitySyntax(action="view", target_user_id=_extract_view_target_id(text=rest0))

    return ParsedAvailabilitySyntax(
        action="view",
        target_user_id=_extract_view_target_id(text=args, unknown_action_token=first_token),
    )


async def parse_availability_mention_args(
    *,
    context: commands.Context,
    args: str | None,
) -> AvailabilityMentionParseResult:
    """Parses `@grouchibot avail ...` mention arguments and resolves any view target member."""
    guild = getattr(context, "guild", None)
    if guild is None:
        return AvailabilityMentionParseResult(error=AvailabilityError.guild_only())

    if getattr(context, "author", None) is None:
        raise ValueError("context.author is required")

    try:
        syntax = parse_availability_command_syntax(args=args)
    except AvailabilityError as err:
        resolved_action: AvailabilityMentionAction | None = None
        if err.code is not AvailabilityErrorCode.PARSE_UNKNOWN_ACTION:
            err_action = getattr(err.context, "action", None)
            if isinstance(err_action, str):
                resolved_action = _CANONICAL_AVAILABILITY_MENTION_ACTIONS.get(err_action)
        return AvailabilityMentionParseResult(error=err, action=resolved_action)

    if syntax.action == "view" and syntax.target_user_id is not None:
        member = await resolve_guild_member_by_id(
            context=context,
            user_id=syntax.target_user_id,
        )
        if member is None:
            return AvailabilityMentionParseResult(
                error=AvailabilityError.member_not_found(user_id=syntax.target_user_id, action="view"),
                action="view",
            )
        if is_bot_or_system_user(member):
            return AvailabilityMentionParseResult(
                error=AvailabilityError.bot_target(user=member, action="view"),
                action="view",
            )
        return AvailabilityMentionParseResult(
            command=ParsedAvailabilityMentionCommand(
                action="view",
                target_member=member,
            ),
            action="view",
        )

    return AvailabilityMentionParseResult(
        command=ParsedAvailabilityMentionCommand(action=syntax.action),
        action=syntax.action,
    )
