import re
from dataclasses import dataclass
from typing import Final, Literal

import discord
from discord.ext import commands

from services.fame.common import validate_fame_message
from services.fame.errors import FameError, FameErrorCode
from utils.constants import MAX_FAME_MESSAGE_LENGTH
from utils.user import (
    UserMentionErrorReason,
    UserMentionParseError,
    extract_user_mentions,
    is_bot_or_system_user,
    resolve_guild_member,
)

MAX_FAME_TARGETS: Final[int] = 50
FameAction = Literal["raise", "drop"]

_VALID_ACTIONS: Final[frozenset[str]] = frozenset({"raise", "drop"})
_MESSAGE_MENTION_RE: Final[re.Pattern[str]] = re.compile(r"<(@[!&]?|#)([0-9]{15,22})>")
_FAME_TARGET_ERROR_CODES: Final[dict[UserMentionErrorReason, FameErrorCode]] = {
    "missing": FameErrorCode.PARSE_MISSING_TARGETS,
    "role": FameErrorCode.PARSE_ROLE_TARGET,
    "mass_mention": FameErrorCode.PARSE_MASS_MENTION_TARGET,
    "too_many": FameErrorCode.PARSE_TOO_MANY_TARGETS,
}
_FAME_CHECK_ERROR_CODES: Final[dict[UserMentionErrorReason, FameErrorCode]] = {
    "missing": FameErrorCode.PARSE_MISSING_CHECK_TARGET,
    "role": FameErrorCode.PARSE_ROLE_TARGET,
    "mass_mention": FameErrorCode.PARSE_MASS_MENTION_TARGET,
    "multiple": FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS,
    "invalid_trailing": FameErrorCode.PARSE_INVALID_CHECK_USAGE,
}


@dataclass(frozen=True, slots=True)
class FameMentionParseResult:
    """Validated targets, party self-inclusion flag, and optional quote for a fame mention command."""

    targets: tuple[discord.Member, ...] = ()
    all_targets: tuple[discord.Member, ...] = ()
    include_actor: bool = False
    message: str | None = None
    error: FameError | None = None

    @property
    def success(self) -> bool:
        """Returns True when parsing succeeded and at least one initial target was resolved."""
        return self.error is None and bool(self.targets)


@dataclass(frozen=True, slots=True)
class FameCheckParseResult:
    """Validated target member for a `@bot fame check @user` mention command."""

    target: discord.Member | None = None
    error: FameError | None = None

    @property
    def success(self) -> bool:
        """Returns True when parsing succeeded and a target member was resolved."""
        return self.error is None and self.target is not None


def _validate_action(*, action: str) -> None:
    if action not in _VALID_ACTIONS:
        raise ValueError(f"Unsupported fame action: {action!r}")


def extract_leading_fame_targets(
    *,
    args: str | None,
    action: FameAction = "raise",
) -> tuple[list[int], str]:
    """Greedily extracts leading `<@id>` / `<@!id>` target IDs and the trailing raw message.

    Raises `FameError` when no valid leading user mentions exist, a role or
    `@everyone`/`@here` mention appears before plain text, or more than `MAX_FAME_TARGETS`
    unique targets are provided.
    """
    _validate_action(action=action)
    try:
        extracted = extract_user_mentions(
            text=args,
            max_targets=MAX_FAME_TARGETS,
            allow_trailing=True,
        )
    except UserMentionParseError as err:
        raise FameError.parse(
            code=_FAME_TARGET_ERROR_CODES[err.reason],
            action=action,
            max_targets=err.max_targets,
        ) from err
    return list(extracted.user_ids), extracted.trailing_text


def extract_fame_check_target_id(*, args: str | None) -> int:
    """Extracts a single explicit `<@id>` / `<@!id>` target user ID for `@bot fame check @user`.

    Raises `FameError` when the mention is missing/non-mention, targets a role or
    `@everyone`/`@here`, mentions multiple users, or includes extra trailing arguments.
    """
    try:
        extracted = extract_user_mentions(
            text=args,
            max_targets=1,
            allow_trailing=False,
        )
    except UserMentionParseError as err:
        raise FameError.parse(
            code=_FAME_CHECK_ERROR_CODES[err.reason],
            action="check",
        ) from err
    return extracted.user_ids[0]


def _has_nonempty_str(obj: object, *, attr: str) -> bool:
    if obj is None:
        return False
    value = getattr(obj, attr, None)
    return isinstance(value, str) and bool(value.strip())


def resolve_message_mentions(*, message: str, context: commands.Context) -> str:
    """Converts `<@id>`, `<@&id>`, and `<#id>` tokens in `message` to readable text using local caches."""
    guild = getattr(context, "guild", None)
    bot = getattr(context, "bot", None)
    raw_msg = getattr(context, "message", None)
    user_mentions = getattr(raw_msg, "mentions", ()) or ()
    role_mentions = getattr(raw_msg, "role_mentions", ()) or ()
    channel_mentions = getattr(raw_msg, "channel_mentions", ()) or ()

    def _resolve_user_label(user_id: int) -> str:
        user_obj = guild.get_member(user_id) if guild is not None else None
        if not _has_nonempty_str(user_obj, attr="display_name"):
            user_obj = discord.utils.get(user_mentions, id=user_id)
        if not _has_nonempty_str(user_obj, attr="display_name") and bot is not None:
            user_obj = bot.get_user(user_id)
        if _has_nonempty_str(user_obj, attr="display_name"):
            return f"@{user_obj.display_name}"
        return "@unknown-user"

    def _resolve_role_label(role_id: int) -> str:
        role_obj = guild.get_role(role_id) if guild is not None else None
        if not _has_nonempty_str(role_obj, attr="name"):
            role_obj = discord.utils.get(role_mentions, id=role_id)
        if _has_nonempty_str(role_obj, attr="name"):
            return f"@{role_obj.name}"
        return "@unknown-role"

    def _resolve_channel_label(channel_id: int) -> str:
        channel_obj = (
            guild.get_channel_or_thread(channel_id)
            if guild is not None and hasattr(guild, "get_channel_or_thread")
            else None
        )
        if not _has_nonempty_str(channel_obj, attr="name"):
            channel_obj = discord.utils.get(channel_mentions, id=channel_id)
        if _has_nonempty_str(channel_obj, attr="name"):
            return f"#{channel_obj.name}"
        return "#unknown-channel"

    def _replace_match(match: re.Match[str]) -> str:
        prefix = match.group(1)
        snowflake_id = int(match.group(2))
        if prefix in {"@", "@!"}:
            return _resolve_user_label(snowflake_id)
        if prefix == "@&":
            return _resolve_role_label(snowflake_id)
        return _resolve_channel_label(snowflake_id)

    return _MESSAGE_MENTION_RE.sub(_replace_match, message)


async def _resolve_target_member(
    *,
    context: commands.Context,
    actor: object,
    user_id: int,
) -> discord.Member | None:
    """Resolves a target member without REST calls when present in context.author, guild cache, or message.mentions."""
    if isinstance(actor, discord.Member) and actor.id == user_id:
        return actor
    return await resolve_guild_member(context=context, token=f"<@{user_id}>")


async def parse_fame_mention_args(
    *,
    context: commands.Context,
    args: str | None,
    action: FameAction = "raise",
) -> FameMentionParseResult:
    """Parses and validates target user mentions and an optional message for `@bot fame` / `@bot defame`."""
    _validate_action(action=action)

    guild = getattr(context, "guild", None)
    if guild is None:
        return FameMentionParseResult(error=FameError.guild_only())

    actor = getattr(context, "author", None)
    if actor is None:
        raise ValueError("context.author is required")

    try:
        target_ids, raw_message = extract_leading_fame_targets(args=args, action=action)
    except FameError as err:
        return FameMentionParseResult(error=err)

    actor_id = actor.id
    if action == "drop" and actor_id in target_ids:
        return FameMentionParseResult(error=FameError.self_fame(action=action))
    if action == "raise" and len(target_ids) == 1 and target_ids[0] == actor_id:
        return FameMentionParseResult(error=FameError.self_fame(action=action))

    resolved_members: list[discord.Member] = []
    for user_id in target_ids:
        member = await _resolve_target_member(context=context, actor=actor, user_id=user_id)
        if member is None:
            return FameMentionParseResult(error=FameError.member_not_found(user_id=user_id))
        if is_bot_or_system_user(member):
            is_system = getattr(member, "system", False) is True and getattr(member, "bot", False) is not True
            return FameMentionParseResult(error=FameError.bot_target(action=action, is_system=is_system))
        resolved_members.append(member)

    initial_targets = tuple(member for member in resolved_members if member.id != actor_id)
    if not initial_targets:
        return FameMentionParseResult(error=FameError.self_fame(action=action))

    include_actor = action == "raise" and any(member.id == actor_id for member in resolved_members)

    normalized_message: str | None = None
    if raw_message.strip():
        resolved_text = resolve_message_mentions(message=raw_message, context=context)
        try:
            normalized_message = validate_fame_message(
                message=resolved_text,
                max_length=MAX_FAME_MESSAGE_LENGTH,
            )
        except FameError as err:
            return FameMentionParseResult(error=err)

    return FameMentionParseResult(
        targets=initial_targets,
        all_targets=tuple(resolved_members),
        include_actor=include_actor,
        message=normalized_message,
    )


async def parse_fame_check_args(
    *,
    context: commands.Context,
    args: str | None,
) -> FameCheckParseResult:
    """Parses and resolves a single `@user` target for `@bot fame check @user`."""
    guild = getattr(context, "guild", None)
    if guild is None:
        return FameCheckParseResult(error=FameError.guild_only())

    try:
        target_id = extract_fame_check_target_id(args=args)
    except FameError as err:
        return FameCheckParseResult(error=err)

    actor = getattr(context, "author", None)
    member = await _resolve_target_member(context=context, actor=actor, user_id=target_id)
    if member is None:
        return FameCheckParseResult(error=FameError.member_not_found(user_id=target_id))

    return FameCheckParseResult(target=member)
