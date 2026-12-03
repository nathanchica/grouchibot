import re
from dataclasses import dataclass
from typing import Final, Literal

import discord
from discord.ext import commands

from services.fame.common import validate_fame_message
from services.fame.errors import (
    BotTargetError,
    FameError,
    FameGuildOnlyError,
    FameMemberNotFoundError,
    FameParseError,
    SelfFameError,
)
from utils.constants import MAX_FAME_MESSAGE_LENGTH
from utils.user import is_bot_or_system_user, resolve_guild_member

MAX_FAME_TARGETS: Final[int] = 50
FameAction = Literal["raise", "drop"]

_VALID_ACTIONS: Final[frozenset[str]] = frozenset({"raise", "drop"})
_LEADING_USER_MENTION_RE: Final[re.Pattern[str]] = re.compile(r"<@!?([0-9]{15,22})>")
_LEADING_MENTION_SEPARATOR_RE: Final[re.Pattern[str]] = re.compile(r"[\s,]*")
_LEADING_ROLE_MENTION_RE: Final[re.Pattern[str]] = re.compile(r"<@&[0-9]{15,22}>")
_LEADING_MASS_MENTION_RE: Final[re.Pattern[str]] = re.compile(r"@(?:everyone|here)\b", re.IGNORECASE)
_MESSAGE_MENTION_RE: Final[re.Pattern[str]] = re.compile(r"<(@[!&]?|#)([0-9]{15,22})>")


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


def _raise_if_role_or_mass_mention(
    *,
    text: str,
    pos: int = 0,
    action: str,
) -> None:
    """Raises `FameParseError` if a role or `@everyone`/`@here` mention starts at `pos`."""
    if _LEADING_ROLE_MENTION_RE.match(text, pos) is not None:
        raise FameParseError(reason="role_target", action=action)
    if _LEADING_MASS_MENTION_RE.match(text, pos) is not None:
        raise FameParseError(reason="mass_mention_target", action=action)


def _has_nonempty_str(obj: object, *, attr: str) -> bool:
    if obj is None:
        return False
    value = getattr(obj, attr, None)
    return isinstance(value, str) and bool(value.strip())


def extract_leading_fame_targets(
    *,
    args: str | None,
    action: FameAction = "raise",
) -> tuple[list[int], str]:
    """Greedily extracts leading `<@id>` / `<@!id>` target IDs and the trailing raw message.

    Raises `FameParseError` when no valid leading user mentions exist, a role or
    `@everyone`/`@here` mention appears before plain text, or more than `MAX_FAME_TARGETS`
    unique targets are provided.
    """
    _validate_action(action=action)

    text = (args or "").lstrip()
    if not text:
        raise FameParseError(reason="missing_targets", action=action)

    raw_ids: list[int] = []
    pos = 0
    while pos < len(text):
        mention_match = _LEADING_USER_MENTION_RE.match(text, pos)
        if mention_match is None:
            break
        raw_ids.append(int(mention_match.group(1)))
        pos = mention_match.end()
        sep_match = _LEADING_MENTION_SEPARATOR_RE.match(text, pos)
        if sep_match is not None:
            pos = sep_match.end()

    if pos < len(text):
        _raise_if_role_or_mass_mention(text=text, pos=pos, action=action)

    if not raw_ids:
        raise FameParseError(reason="missing_targets", action=action)

    deduped_ids = list(dict.fromkeys(raw_ids))
    if len(deduped_ids) > MAX_FAME_TARGETS:
        raise FameParseError(reason="too_many_targets", action=action, max_targets=MAX_FAME_TARGETS)

    return deduped_ids, text[pos:]


def extract_fame_check_target_id(*, args: str | None) -> int:
    """Extracts a single explicit `<@id>` / `<@!id>` target user ID for `@bot fame check @user`.

    Raises `FameParseError` when the mention is missing/non-mention, targets a role or
    `@everyone`/`@here`, mentions multiple users, or includes extra trailing arguments.
    """
    text = (args or "").strip()
    if not text:
        raise FameParseError(reason="missing_check_target", action="check")

    _raise_if_role_or_mass_mention(text=text, pos=0, action="check")

    mention_match = _LEADING_USER_MENTION_RE.match(text)
    if mention_match is None:
        raise FameParseError(reason="missing_check_target", action="check")

    remainder = text[mention_match.end() :]
    if remainder:
        sep_match = _LEADING_MENTION_SEPARATOR_RE.match(remainder)
        after_sep_pos = sep_match.end() if sep_match is not None else 0
        if after_sep_pos < len(remainder):
            _raise_if_role_or_mass_mention(text=remainder, pos=after_sep_pos, action="check")
            if _LEADING_USER_MENTION_RE.match(remainder, after_sep_pos) is not None:
                raise FameParseError(reason="multiple_check_targets", action="check")
        raise FameParseError(reason="invalid_check_usage", action="check")

    return int(mention_match.group(1))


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
        return FameMentionParseResult(error=FameGuildOnlyError())

    actor = getattr(context, "author", None)
    if actor is None:
        raise ValueError("context.author is required")

    try:
        target_ids, raw_message = extract_leading_fame_targets(args=args, action=action)
    except FameParseError as err:
        return FameMentionParseResult(error=err)

    actor_id = actor.id
    if action == "drop" and actor_id in target_ids:
        return FameMentionParseResult(error=SelfFameError(action=action))
    if action == "raise" and len(target_ids) == 1 and target_ids[0] == actor_id:
        return FameMentionParseResult(error=SelfFameError(action=action))

    resolved_members: list[discord.Member] = []
    for user_id in target_ids:
        member = await _resolve_target_member(context=context, actor=actor, user_id=user_id)
        if member is None:
            return FameMentionParseResult(error=FameMemberNotFoundError(user_id=user_id))
        if is_bot_or_system_user(member):
            is_system = getattr(member, "system", False) is True and getattr(member, "bot", False) is not True
            return FameMentionParseResult(error=BotTargetError(action=action, is_system=is_system))
        resolved_members.append(member)

    initial_targets = tuple(member for member in resolved_members if member.id != actor_id)
    if not initial_targets:
        return FameMentionParseResult(error=SelfFameError(action=action))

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
        return FameCheckParseResult(error=FameGuildOnlyError())

    try:
        target_id = extract_fame_check_target_id(args=args)
    except FameParseError as err:
        return FameCheckParseResult(error=err)

    actor = getattr(context, "author", None)
    member = await _resolve_target_member(context=context, actor=actor, user_id=target_id)
    if member is None:
        return FameCheckParseResult(error=FameMemberNotFoundError(user_id=target_id))

    return FameCheckParseResult(target=member)
