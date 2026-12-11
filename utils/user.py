import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

import discord
from async_lru import alru_cache
from discord.ext import commands

logger = logging.getLogger(__name__)

USER_BOT_CACHE_MAXSIZE: Final[int] = 4096
USER_BOT_CACHE_TTL_SECONDS: Final[int] = 3600
DISPLAY_NAME_CACHE_MAXSIZE: Final[int] = 4096
DISPLAY_NAME_CACHE_TTL_SECONDS: Final[int] = 600
DISPLAY_NAME_FETCH_CONCURRENCY: Final[int] = 5
GUILD_MEMBER_CACHE_MAXSIZE: Final[int] = 4096
GUILD_MEMBER_CACHE_TTL_SECONDS: Final[int] = 600
_USER_MENTION_OR_ID_RE: Final[re.Pattern[str]] = re.compile(r"^(?:<@!?([0-9]{15,22})>|([0-9]{15,22}))$")
_USER_MENTION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"<@!?([0-9]{15,22})>")
_ROLE_MENTION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"<@&[0-9]{15,22}>")
_MASS_MENTION_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"@(?:everyone|here)\b", re.IGNORECASE)
_MENTION_SEPARATOR_RE: Final[re.Pattern[str]] = re.compile(r"\s*(?:,\s*)?")

UserMentionErrorReason = Literal[
    "missing",
    "role",
    "mass_mention",
    "multiple",
    "too_many",
    "invalid_trailing",
]


class UserMentionParseError(ValueError):
    """Raised when extracting explicit `<@id>` / `<@!id>` user mentions from text fails."""

    def __init__(
        self,
        *,
        reason: UserMentionErrorReason,
        max_targets: int | None = None,
    ) -> None:
        self.reason = reason
        self.max_targets = max_targets
        super().__init__(f"Invalid user mention input ({reason})")


@dataclass(frozen=True, slots=True)
class ExtractedUserMentions:
    """Extracted deduplicated Discord user IDs and any unconsumed trailing text."""

    user_ids: tuple[int, ...]
    trailing_text: str = ""


def _raise_if_role_or_mass_mention(*, text: str, pos: int) -> None:
    if _ROLE_MENTION_PREFIX_RE.match(text, pos) is not None:
        raise UserMentionParseError(reason="role")
    if _MASS_MENTION_PREFIX_RE.match(text, pos) is not None:
        raise UserMentionParseError(reason="mass_mention")


def extract_user_id(*, token: str) -> int | None:
    """Extracts a numeric Discord user ID from a raw snowflake ID or `<@id>` / `<@!id>` mention token."""
    match = _USER_MENTION_OR_ID_RE.fullmatch(token.strip())
    if match is None:
        return None
    raw_id = match.group(1) or match.group(2)
    return int(raw_id)


def extract_user_mentions(
    *,
    text: str | None,
    max_targets: int | None = None,
    allow_trailing: bool = False,
) -> ExtractedUserMentions:
    """Extracts 1+ explicit `<@id>` / `<@!id>` user mentions from `text`.

    When `allow_trailing` is False, any trailing text or separator not followed by
    another mention raises `UserMentionParseError(reason="invalid_trailing")`.
    When `allow_trailing` is True, extracts leading mentions and returns the rest in
    `trailing_text`. When `max_targets == 1`, duplicate mentions such as `<@1> <@1>`
    are rejected with `reason="multiple"`; otherwise IDs are deduplicated before
    enforcing `max_targets`.
    """
    if max_targets is not None and max_targets <= 0:
        raise ValueError("max_targets must be positive")

    source = (text or "").lstrip() if allow_trailing else (text or "").strip()
    if not source:
        raise UserMentionParseError(reason="missing")

    raw_ids: list[int] = []
    pos = 0
    while pos < len(source):
        mention_match = _USER_MENTION_PREFIX_RE.match(source, pos)
        if mention_match is None:
            if not raw_ids:
                _raise_if_role_or_mass_mention(text=source, pos=pos)
                raise UserMentionParseError(reason="missing")
            break

        raw_ids.append(int(mention_match.group(1)))
        pos = mention_match.end()

        sep_match = _MENTION_SEPARATOR_RE.match(source, pos)
        after_sep = sep_match.end() if sep_match is not None else pos

        if after_sep >= len(source):
            if after_sep > pos and not allow_trailing:
                raise UserMentionParseError(reason="invalid_trailing")
            pos = after_sep
            break

        if _USER_MENTION_PREFIX_RE.match(source, after_sep) is not None:
            if max_targets == 1:
                raise UserMentionParseError(reason="multiple", max_targets=1)
            pos = after_sep
            continue

        _raise_if_role_or_mass_mention(text=source, pos=after_sep)
        if not allow_trailing:
            raise UserMentionParseError(reason="invalid_trailing")
        pos = after_sep
        break

    deduped_ids = tuple(dict.fromkeys(raw_ids))
    if max_targets is not None and len(deduped_ids) > max_targets:
        raise UserMentionParseError(reason="too_many", max_targets=max_targets)

    return ExtractedUserMentions(user_ids=deduped_ids, trailing_text=source[pos:])


async def _resolve_member_by_id(
    *,
    context: commands.Context,
    guild: discord.Guild,
    user_id: int,
) -> discord.Member | None:
    actor = getattr(context, "author", None)
    if isinstance(actor, discord.Member) and actor.id == user_id:
        return actor

    member = guild.get_member(user_id)
    if isinstance(member, discord.Member):
        return member

    mentions = getattr(getattr(context, "message", None), "mentions", ()) or ()
    mentioned = discord.utils.get(mentions, id=user_id)
    if isinstance(mentioned, discord.Member):
        return mentioned

    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound:
        return None
    except discord.HTTPException:
        logger.warning("Failed to fetch member %s in server %s", user_id, guild.id, exc_info=True)
        return None


async def _resolve_member_by_name(
    *,
    context: commands.Context,
    guild: discord.Guild,
    name: str,
) -> discord.Member | None:
    named_member = guild.get_member_named(name)
    if isinstance(named_member, discord.Member):
        return named_member

    bot = getattr(context, "bot", None)
    if getattr(getattr(bot, "intents", None), "members", False) is not True:
        return None

    try:
        return await commands.MemberConverter().convert(context, name)
    except (commands.BadArgument, TimeoutError):
        return None


async def resolve_guild_member_by_id(*, context: commands.Context, user_id: int) -> discord.Member | None:
    """Resolves a guild member by ID from `context.author`, local caches, or `guild.fetch_member`."""
    guild = getattr(context, "guild", None)
    if guild is None:
        return None
    return await _resolve_member_by_id(context=context, guild=guild, user_id=user_id)


async def resolve_guild_member(*, context: commands.Context, token: str) -> discord.Member | None:
    """Resolves a guild member from a command token without hanging on gateway queries when `intents.members` is off."""
    guild = getattr(context, "guild", None)
    if guild is None or not token.strip():
        return None

    user_id = extract_user_id(token=token)
    if user_id is not None:
        return await _resolve_member_by_id(context=context, guild=guild, user_id=user_id)
    return await _resolve_member_by_name(context=context, guild=guild, name=token)


async def resolve_user_id(*, context: commands.Context, token: str) -> int | None:
    """Resolves a Discord user ID from a mention, raw ID, guild member name, or cached user name."""
    if not token.strip():
        return None

    user_id = extract_user_id(token=token)
    if user_id is not None:
        return user_id

    guild = getattr(context, "guild", None)
    if guild is not None:
        member = await _resolve_member_by_name(context=context, guild=guild, name=token)
        if member is not None:
            return member.id

    try:
        user = await commands.UserConverter().convert(context, token)
        return user.id
    except commands.BadArgument:
        return None


def is_bot_or_system_user(user: object) -> bool:
    """Returns True when a Discord user/member object is marked as a bot or official system account."""
    return getattr(user, "bot", False) is True or getattr(user, "system", False) is True


@alru_cache(maxsize=USER_BOT_CACHE_MAXSIZE, ttl=USER_BOT_CACHE_TTL_SECONDS)
async def _fetch_is_bot_or_not_found(*, bot: discord.Client, user_id: int) -> bool:
    """Fetches a Discord user and returns True for bots, system accounts, or unknown/webhook IDs (404).

    Transient HTTPException errors are intentionally left uncached so subsequent checks can retry.
    """
    try:
        user = await bot.fetch_user(user_id)
    except discord.NotFound:
        return True
    return is_bot_or_system_user(user)


def clear_user_bot_cache() -> None:
    """Clears all cached Discord user bot-check entries."""
    _fetch_is_bot_or_not_found.cache_clear()


def _extract_nonempty_display_name(user: object) -> str | None:
    """Returns a stripped non-empty display name from a Discord member/user object, or None."""
    raw = getattr(user, "display_name", None)
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped:
            return stripped
    return None


def _lookup_local_display_name(
    *,
    guild: discord.Guild | None,
    bot: discord.Client | None,
    user_id: int,
) -> str | None:
    """Checks guild member cache and bot user cache for a display name without REST calls."""
    if guild is not None:
        member_name = _extract_nonempty_display_name(guild.get_member(user_id))
        if member_name is not None:
            return member_name
    if bot is not None:
        user_name = _extract_nonempty_display_name(bot.get_user(user_id))
        if user_name is not None:
            return user_name
    return None


@alru_cache(maxsize=DISPLAY_NAME_CACHE_MAXSIZE, ttl=DISPLAY_NAME_CACHE_TTL_SECONDS)
async def _fetch_cached_display_name(
    *,
    guild: discord.Guild | None,
    bot: discord.Client | None,
    user_id: int,
) -> str | None:
    """Fetches and caches a user's display name via guild.fetch_member then bot.fetch_user.

    Transient HTTPException errors are left uncached so subsequent requests can retry.
    """
    if guild is not None:
        try:
            member = await guild.fetch_member(user_id)
            member_name = _extract_nonempty_display_name(member)
            if member_name is not None:
                return member_name
        except discord.NotFound:
            pass

    if bot is not None:
        try:
            user = await bot.fetch_user(user_id)
            return _extract_nonempty_display_name(user)
        except discord.NotFound:
            return None

    return None


def clear_display_name_cache() -> None:
    """Clears all cached Discord display name fetch entries."""
    _fetch_cached_display_name.cache_clear()


def resolve_cached_display_names(
    *,
    guild: discord.Guild | None,
    bot: discord.Client | None,
    user_ids: Sequence[int | str],
    existing: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Resolves display names available locally and returns `(resolved_map, uncached_user_ids)`."""
    resolved: dict[str, str] = {}
    uncached: list[str] = []
    seen: set[str] = set()

    for raw_id in user_ids:
        user_id_str = str(raw_id)
        if user_id_str in seen:
            continue
        seen.add(user_id_str)

        if existing is not None and user_id_str in existing:
            resolved[user_id_str] = existing[user_id_str]
            continue

        if not user_id_str.isdigit():
            resolved[user_id_str] = f"User {user_id_str}"
            continue

        local_name = _lookup_local_display_name(guild=guild, bot=bot, user_id=int(user_id_str))
        if local_name is not None:
            resolved[user_id_str] = local_name
        else:
            uncached.append(user_id_str)

    return resolved, uncached


async def resolve_display_names(
    *,
    guild: discord.Guild | None,
    bot: discord.Client | None,
    user_ids: Sequence[int | str],
    existing: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Resolves display names for `user_ids` from caches first, fetching uncached IDs concurrently."""
    resolved, uncached = resolve_cached_display_names(
        guild=guild,
        bot=bot,
        user_ids=user_ids,
        existing=existing,
    )
    if not uncached:
        return resolved

    if guild is None and bot is None:
        for user_id_str in uncached:
            resolved[user_id_str] = f"User {user_id_str}"
        return resolved

    semaphore = asyncio.Semaphore(DISPLAY_NAME_FETCH_CONCURRENCY)
    rate_limited = False

    async def _resolve_one(user_id_str: str) -> tuple[str, str]:
        nonlocal rate_limited
        if rate_limited:
            return user_id_str, f"User {user_id_str}"
        try:
            async with semaphore:
                if rate_limited:
                    return user_id_str, f"User {user_id_str}"
                name = await _fetch_cached_display_name(
                    guild=guild,
                    bot=bot,
                    user_id=int(user_id_str),
                )
        except discord.HTTPException as err:
            if err.status == 429:
                rate_limited = True
            logger.warning(
                "Failed to fetch display name for user %s in server %s (status=%s)",
                user_id_str,
                getattr(guild, "id", None),
                err.status,
            )
            return user_id_str, f"User {user_id_str}"

        return user_id_str, name if name is not None else f"User {user_id_str}"

    fetched = await asyncio.gather(*(_resolve_one(user_id_str) for user_id_str in uncached))
    for user_id_str, display_name in fetched:
        resolved[user_id_str] = display_name
    return resolved


@alru_cache(maxsize=GUILD_MEMBER_CACHE_MAXSIZE, ttl=GUILD_MEMBER_CACHE_TTL_SECONDS)
async def _fetch_cached_guild_member_display_name(
    *,
    guild: discord.Guild,
    user_id: int,
) -> str | None:
    """Fetches a guild member via REST and caches their display name, or `None` if absent/bot.

    Transient `discord.HTTPException` errors (other than `NotFound`) are left uncached so
    subsequent requests can retry.
    """
    try:
        member = await guild.fetch_member(user_id)
    except discord.NotFound:
        return None
    if is_bot_or_system_user(member):
        return None
    return _extract_nonempty_display_name(member) or f"User {user_id}"


def clear_guild_member_cache() -> None:
    """Clears all cached guild membership / display-name fetch entries."""
    _fetch_cached_guild_member_display_name.cache_clear()


async def resolve_guild_member_display_names(
    *,
    guild: discord.Guild | None,
    user_ids: Sequence[int],
    known_members: Mapping[int, discord.Member] | None = None,
) -> dict[int, str]:
    """Filters `user_ids` to verified non-bot current guild members mapped to their display names."""
    if guild is None or not user_ids:
        return {}

    resolved: dict[int, str] = {}
    uncached: list[int] = []
    seen: set[int] = set()
    is_chunked = getattr(guild, "chunked", False) is True

    for uid in user_ids:
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0 or uid in seen:
            continue
        seen.add(uid)

        if known_members is not None and uid in known_members:
            member = known_members[uid]
            if not is_bot_or_system_user(member):
                resolved[uid] = _extract_nonempty_display_name(member) or f"User {uid}"
            continue

        cached_member = guild.get_member(uid)
        if cached_member is not None:
            if not is_bot_or_system_user(cached_member):
                resolved[uid] = _extract_nonempty_display_name(cached_member) or f"User {uid}"
            continue

        if is_chunked:
            continue

        uncached.append(uid)

    if not uncached:
        return resolved

    semaphore = asyncio.Semaphore(DISPLAY_NAME_FETCH_CONCURRENCY)
    rate_limited = False

    async def _resolve_one(uid: int) -> tuple[int, str | None]:
        nonlocal rate_limited
        if rate_limited:
            return uid, None
        try:
            async with semaphore:
                if rate_limited:
                    return uid, None
                name = await _fetch_cached_guild_member_display_name(
                    guild=guild,
                    user_id=uid,
                )
        except discord.HTTPException as err:
            if err.status == 429:
                rate_limited = True
            logger.warning(
                "Failed to verify guild member %s in server %s (status=%s)",
                uid,
                getattr(guild, "id", None),
                err.status,
            )
            return uid, None
        return uid, name

    fetched = await asyncio.gather(*(_resolve_one(uid) for uid in uncached))
    for uid, display_name in fetched:
        if display_name is not None:
            resolved[uid] = display_name
    return resolved


def _get_cached_message(*, bot: discord.Client, message_id: int) -> discord.Message | None:
    """Returns a message from the bot's local message cache if available."""
    cached_messages = getattr(bot, "cached_messages", None)
    if not isinstance(cached_messages, Sequence) or isinstance(cached_messages, str | bytes):
        return None
    return next((msg for msg in reversed(cached_messages) if msg.id == message_id), None)


def _extract_eligible_author_id(*, message: discord.Message, reactor_user_id: int) -> int | None:
    """Returns the message author's ID when the message is from an eligible non-self, non-bot, non-webhook user."""
    if message.webhook_id is not None or is_bot_or_system_user(message.author) or message.author.id == reactor_user_id:
        return None
    return message.author.id


async def is_bot_or_unresolvable(
    *,
    bot: discord.Client,
    user_id: int,
    guild: discord.Guild | None = None,
) -> bool:
    """Returns True when the user is a bot, system account, or cannot be verified as a regular Discord user."""
    user: discord.User | discord.Member | None = guild.get_member(user_id) if guild is not None else None
    if user is None:
        user = bot.get_user(user_id)
    if user is not None:
        return is_bot_or_system_user(user)

    try:
        return await _fetch_is_bot_or_not_found(bot=bot, user_id=user_id)
    except discord.HTTPException as err:
        logger.warning(
            "Failed to fetch user %s for bot check (status=%s)",
            user_id,
            err.status,
        )
        return True


async def resolve_reaction_author_id(
    *,
    bot: discord.Client,
    payload: discord.RawReactionActionEvent,
    guild: discord.Guild | None = None,
) -> int | None:
    """Resolves the reacted message author's user ID if they are an eligible non-self, non-bot user."""
    cached_message = _get_cached_message(bot=bot, message_id=payload.message_id)
    if cached_message is not None:
        return _extract_eligible_author_id(message=cached_message, reactor_user_id=payload.user_id)

    resolved_guild = (
        guild if guild is not None else (bot.get_guild(payload.guild_id) if payload.guild_id is not None else None)
    )

    if payload.message_author_id is not None:
        if payload.message_author_id == payload.user_id:
            return None
        if await is_bot_or_unresolvable(bot=bot, guild=resolved_guild, user_id=payload.message_author_id):
            return None
        return payload.message_author_id

    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        channel = bot.get_partial_messageable(payload.channel_id, guild_id=payload.guild_id)
    if not hasattr(channel, "fetch_message"):
        return None

    try:
        message = await channel.fetch_message(payload.message_id)
    except (discord.NotFound, discord.Forbidden):
        return None
    except discord.HTTPException as err:
        logger.warning(
            "Failed to fetch message %s for reaction author check (status=%s)",
            payload.message_id,
            err.status,
        )
        return None

    return _extract_eligible_author_id(message=message, reactor_user_id=payload.user_id)
