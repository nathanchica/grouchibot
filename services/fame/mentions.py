import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import discord
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorDatabase

from data.common.errors import DuplicateRecordError as PgDuplicateRecordError
from data.fame.mutations import (
    decrement_users_fame as pg_decrement_users_fame,
)
from data.fame.mutations import (
    increment_users_fame as pg_increment_users_fame,
)
from data.fame.queries import has_fame_transaction as pg_has_fame_transaction
from db.errors import DuplicateRecordError
from db.fame import (
    FameBoardPage,
    build_mention_idempotency_key,
    get_server_fame_board_page,
    has_mention_command_executed,
    modify_users_fame,
)
from db.validators import ensure_utc_datetime
from services.common import get_embed_color
from services.context import GuildContext
from services.errors import is_database_error
from services.fame.common import (
    FameActionSpec,
    FameProfileSummary,
    create_fame_card_safely,
    get_user_fame_summary,
    load_server_fame_board_page,
)
from services.fame.errors import FameError, FameErrorCode
from services.fame.parser import (
    FameMentionParseResult,
    parse_fame_check_args,
    parse_fame_mention_args,
)
from utils.avatars import build_group_avatar_file
from utils.experimentation import FeatureFlag, is_feature_enabled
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
    ctx: GuildContext,
    spec: FameActionSpec,
    actor_id: str,
    all_targets: tuple[discord.Member, ...],
) -> tuple[int, str | None, discord.File | None]:
    """Concurrently resolves embed color, optional FameCard ID, and optional group avatar banner."""
    card_target_ids = [str(member.id) for member in all_targets]

    async def _maybe_create_card() -> str | None:
        if not spec.include_join_in_button:
            return None
        return await create_fame_card_safely(
            ctx=ctx,
            actor_id=actor_id,
            target_ids=card_target_ids,
        )

    async def _maybe_build_avatars() -> discord.File | None:
        if len(all_targets) < 2:
            return None
        try:
            return await build_group_avatar_file(members=all_targets)
        except Exception:
            logger.warning("Failed to build group avatar banner in server %s", ctx.guild_id, exc_info=True)
            return None

    embed_color, card_id, avatar_file = await asyncio.gather(
        get_embed_color(db=ctx.db, guild_id=ctx.guild_id),
        _maybe_create_card(),
        _maybe_build_avatars(),
    )
    return embed_color, card_id, avatar_file


async def execute_mention_fame(
    *,
    db: AsyncIOMotorDatabase | None,
    mention_locks: KeyedAsyncLock[tuple[str, str]],
    context: commands.Context,
    args: str | None,
    spec: FameActionSpec,
) -> MentionFameResult:
    """Runs idempotency locking, argument parsing, batch fame mutation, and asset prep."""
    ctx = GuildContext.from_command(context=context, db=db)
    source_message_id = str(context.message.id)

    async with mention_locks.acquire((ctx.server_id, source_message_id)):
        use_postgres = is_feature_enabled(FeatureFlag.USE_POSTGRES)
        if use_postgres:
            already_executed = await pg_has_fame_transaction(
                server_id=ctx.server_id,
                idempotency_key=build_mention_idempotency_key(message_id=source_message_id),
            )
        else:
            already_executed = await has_mention_command_executed(
                db=ctx.db,
                server_id=ctx.server_id,
                message_id=source_message_id,
            )
        if already_executed:
            return MentionFameResult(status="already_executed")

        if args is None or not args.strip():
            return MentionFameResult(status="show_usage")

        parsed = await parse_fame_mention_args(context=context, args=args, action=spec.action)
        if not parsed.success:
            return MentionFameResult(status="rejected", error=parsed.error)

        actor_id = str(context.author.id)
        receiver_ids = [str(member.id) for member in parsed.targets]
        if actor_id in receiver_ids:
            return MentionFameResult(status="rejected", error=FameError.self_fame(action=spec.action))

        try:
            if use_postgres:
                curr_time = datetime.now(UTC) if ctx.now is None else ensure_utc_datetime(ctx.now)
                if spec.delta >= 0:
                    await pg_increment_users_fame(
                        server_id=ctx.server_id,
                        giver_id=actor_id,
                        receiver_ids=receiver_ids,
                        source=spec.source.value,
                        curr_time=curr_time,
                        amount=spec.delta,
                        source_id=source_message_id,
                    )
                else:
                    await pg_decrement_users_fame(
                        server_id=ctx.server_id,
                        giver_id=actor_id,
                        receiver_ids=receiver_ids,
                        source=spec.source.value,
                        curr_time=curr_time,
                        amount=-spec.delta,
                        source_id=source_message_id,
                    )
            else:
                await modify_users_fame(
                    db=ctx.db,
                    server_id=ctx.server_id,
                    giver_id=actor_id,
                    receiver_ids=receiver_ids,
                    amount=spec.delta,
                    source=spec.source,
                    source_id=source_message_id,
                )
        except (DuplicateRecordError, PgDuplicateRecordError):
            return MentionFameResult(status="already_executed")
        except FameError as err:
            if err.code is FameErrorCode.DUPLICATE_ACTION:
                return MentionFameResult(status="already_executed")
            return MentionFameResult(status="rejected", error=err)
        except Exception as err:
            if is_database_error(exc=err):
                raise
            logger.exception("Failed to %s fame for targets %s via mention command", spec.action, receiver_ids)
            return MentionFameResult(status="error")

        embed_color, card_id, avatar_file = await prepare_mention_reply_assets(
            ctx=ctx,
            spec=spec,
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

    ctx = GuildContext.from_command(context=context, db=db)
    try:
        summary = await get_user_fame_summary(
            ctx=ctx,
            user=parsed.target,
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

    if getattr(context, "guild", None) is None:
        return MentionFameBoardResult(status="rejected", error=FameError.guild_only())

    if extra is not None and extra.strip():
        return MentionFameBoardResult(
            status="rejected",
            error=FameError.parse(code=FameErrorCode.PARSE_INVALID_BOARD_USAGE, action="board"),
        )

    ctx = GuildContext.from_command(context=context, db=db)
    board_lookup = (
        load_server_fame_board_page(
            db=ctx.db,
            server_id=ctx.server_id,
            page=0,
            page_size=page_size,
            curr_time=ctx.now,
        )
        if is_feature_enabled(FeatureFlag.USE_POSTGRES)
        else get_server_fame_board_page(db=ctx.db, server_id=ctx.server_id, page=0, page_size=page_size)
    )
    try:
        board_page, embed_color = await asyncio.gather(
            board_lookup,
            get_embed_color(db=ctx.db, guild_id=ctx.guild_id),
        )
    except Exception as err:
        if is_database_error(exc=err):
            raise
        logger.exception("Failed to load fame board in server %s", ctx.guild_id)
        return MentionFameBoardResult(status="error")

    first_page_ids = [entry.user_id for entry in board_page.entries]
    display_names = await resolve_display_names(
        guild=ctx.guild,
        bot=ctx.bot,
        user_ids=first_page_ids,
    )
    return MentionFameBoardResult(
        status="success",
        page=board_page,
        display_names=display_names,
        embed_color=embed_color,
    )
