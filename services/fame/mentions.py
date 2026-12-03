import asyncio
import logging
from dataclasses import dataclass
from typing import Literal

import discord
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import FameSource
from db.errors import DuplicateRecordError, is_database_error
from db.fame import (
    FameBoardPage,
    get_server_fame_board_page,
    has_mention_command_executed,
    modify_users_fame,
)
from services.common import get_embed_color
from services.fame.common import FameProfileSummary, create_fame_card_safely, get_user_fame_summary
from services.fame.errors import (
    DuplicateFameActionError,
    FameError,
    FameGuildOnlyError,
    FameParseError,
    SelfFameError,
)
from services.fame.parser import (
    FameAction,
    FameMentionParseResult,
    parse_fame_check_args,
    parse_fame_mention_args,
)
from utils.avatars import build_group_avatar_file
from utils.lock import KeyedAsyncLock
from utils.user import resolve_display_names

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MentionFameResult:
    """Outcome of processing a `@bot fame` or `@bot defame` mention command."""

    status: Literal["already_executed", "show_usage", "rejected", "error", "success"]
    error: FameError | None = None
    parsed: FameMentionParseResult | None = None
    embed_color: int | None = None
    card_id: str | None = None
    avatar_file: discord.File | None = None


@dataclass(frozen=True, slots=True)
class MentionFameCheckResult:
    """Outcome of processing a `@bot fame check @user` mention command."""

    status: Literal["rejected", "error", "success"]
    error: FameError | None = None
    target: discord.Member | None = None
    summary: FameProfileSummary | None = None


@dataclass(frozen=True, slots=True)
class MentionFameBoardResult:
    """Outcome of processing a `@bot fame board` mention command."""

    status: Literal["rejected", "error", "success"]
    error: FameError | None = None
    page: FameBoardPage | None = None
    display_names: dict[str, str] | None = None
    embed_color: int | None = None


async def prepare_mention_reply_assets(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    action: FameAction,
    actor_id: str,
    all_targets: tuple[discord.Member, ...],
) -> tuple[int, str | None, discord.File | None]:
    """Concurrently resolves embed color, optional FameCard ID, and optional group avatar banner."""
    card_target_ids = [str(member.id) for member in all_targets]

    async def _maybe_create_card() -> str | None:
        if action != "raise":
            return None
        return await create_fame_card_safely(
            db=db,
            server_id=str(guild_id),
            actor_id=actor_id,
            target_ids=card_target_ids,
        )

    async def _maybe_build_avatars() -> discord.File | None:
        if len(all_targets) < 2:
            return None
        try:
            return await build_group_avatar_file(members=all_targets)
        except Exception:
            logger.warning("Failed to build group avatar banner in server %s", guild_id, exc_info=True)
            return None

    embed_color, card_id, avatar_file = await asyncio.gather(
        get_embed_color(db=db, guild_id=guild_id),
        _maybe_create_card(),
        _maybe_build_avatars(),
    )
    return embed_color, card_id, avatar_file


async def execute_mention_fame(
    *,
    db: AsyncIOMotorDatabase,
    mention_locks: KeyedAsyncLock[tuple[str, str]],
    context: commands.Context,
    args: str | None,
    action: FameAction,
    delta: int,
    source: FameSource,
) -> MentionFameResult:
    """Runs idempotency locking, argument parsing, batch fame mutation, and asset prep."""
    server_id = str(context.guild.id)
    source_message_id = str(context.message.id)

    async with mention_locks.acquire((server_id, source_message_id)):
        if await has_mention_command_executed(
            db=db,
            server_id=server_id,
            message_id=source_message_id,
        ):
            return MentionFameResult(status="already_executed")

        if args is None or not args.strip():
            return MentionFameResult(status="show_usage")

        parsed = await parse_fame_mention_args(context=context, args=args, action=action)
        if not parsed.success:
            return MentionFameResult(status="rejected", error=parsed.error)

        actor_id = str(context.author.id)
        receiver_ids = [str(member.id) for member in parsed.targets]
        if actor_id in receiver_ids:
            return MentionFameResult(status="rejected", error=SelfFameError(action=action))

        try:
            await modify_users_fame(
                db=db,
                server_id=server_id,
                giver_id=actor_id,
                receiver_ids=receiver_ids,
                amount=delta,
                source=source,
                source_id=source_message_id,
            )
        except (DuplicateRecordError, DuplicateFameActionError):
            return MentionFameResult(status="already_executed")
        except FameError as err:
            return MentionFameResult(status="rejected", error=err)
        except Exception as err:
            if is_database_error(exc=err):
                raise
            logger.exception("Failed to %s fame for targets %s via mention command", action, receiver_ids)
            return MentionFameResult(status="error")

        embed_color, card_id, avatar_file = await prepare_mention_reply_assets(
            db=db,
            guild_id=context.guild.id,
            action=action,
            actor_id=actor_id,
            all_targets=parsed.all_targets,
        )
        return MentionFameResult(
            status="success",
            parsed=parsed,
            embed_color=embed_color,
            card_id=card_id,
            avatar_file=avatar_file,
        )


async def execute_mention_fame_check(
    *,
    db: AsyncIOMotorDatabase | None,
    context: commands.Context,
    args: str | None,
) -> MentionFameCheckResult:
    """Validates target mention and loads the member's fame summary for `@bot fame check`."""
    parsed = await parse_fame_check_args(context=context, args=args)
    if not parsed.success or parsed.target is None:
        return MentionFameCheckResult(status="rejected", error=parsed.error)

    if db is None:
        logger.error("Database handle is unavailable for fame check in server %s", context.guild.id)
        return MentionFameCheckResult(status="error")

    try:
        summary = await get_user_fame_summary(
            db=db,
            guild_id=context.guild.id,
            user_id=parsed.target.id,
        )
    except Exception as err:
        if is_database_error(exc=err):
            raise
        logger.exception("Failed to check fame for user %s via mention command", parsed.target.id)
        return MentionFameCheckResult(status="error")

    return MentionFameCheckResult(
        status="success",
        target=parsed.target,
        summary=summary,
    )


async def execute_mention_fame_board(
    *,
    db: AsyncIOMotorDatabase | None,
    context: commands.Context,
    extra: str | None = None,
    page_size: int = 25,
) -> MentionFameBoardResult:
    """Validates arguments, loads server fame board entries, and resolves page 1 display names."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")

    guild = getattr(context, "guild", None)
    if guild is None:
        return MentionFameBoardResult(status="rejected", error=FameGuildOnlyError())

    if extra is not None and extra.strip():
        return MentionFameBoardResult(
            status="rejected",
            error=FameParseError(reason="invalid_board_usage", action="board"),
        )

    if db is None:
        logger.error("Database handle is unavailable for fame board in server %s", guild.id)
        return MentionFameBoardResult(status="error")

    try:
        board_page, embed_color = await asyncio.gather(
            get_server_fame_board_page(db=db, server_id=str(guild.id), page=0, page_size=page_size),
            get_embed_color(db=db, guild_id=guild.id),
        )
    except Exception as err:
        if is_database_error(exc=err):
            raise
        logger.exception("Failed to load fame board in server %s", guild.id)
        return MentionFameBoardResult(status="error")

    first_page_ids = [entry.user_id for entry in board_page.entries]
    display_names = await resolve_display_names(
        guild=guild,
        bot=getattr(context, "bot", None),
        user_ids=first_page_ids,
    )
    return MentionFameBoardResult(
        status="success",
        page=board_page,
        display_names=display_names,
        embed_color=embed_color,
    )
