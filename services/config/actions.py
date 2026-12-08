import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, NoReturn

import discord

from data.common.errors import RoleOverlapError as PgRoleOverlapError
from data.config.constants import EmbedColor as PgEmbedColor
from data.config.mutations import update_server_config as pg_update_server_config
from data.config.queries import get_server_config as pg_get_server_config
from data.party.queries import get_party_role_ids as pg_get_party_role_ids
from db.constants import DEFAULT_EMBED_COLOR, EmbedColor
from db.errors import RoleOverlapError
from db.models import ServerConfig
from db.parties.queries import get_party_role_ids_in
from db.server_config import (
    get_server_config,
    set_admin_roles,
    set_blocked_roles,
    set_embed_color,
    set_fame_emojis,
    set_party_divider_role,
    upsert_server_config,
)
from db.validators import ensure_utc_datetime, normalize_role_ids, validate_fame_emoji_ids
from services.common import UserRestriction, authorize_server_admin, check_user_restriction
from services.config.common import (
    build_updated_fame_emojis,
    ensure_not_blocking_self,
    ensure_not_self_lockout,
    validate_emoji_input,
    validate_party_divider_role,
)
from services.config.errors import ConfigError, ConfigErrorCode
from services.context import GuildContext
from services.data_adapters import to_server_config
from services.errors import (
    DATABASE_UNAVAILABLE_ERRORS,
    AdminPermissionError,
    RestrictionVerificationError,
    is_database_error,
)
from utils.experimentation import FeatureFlag, is_feature_enabled

logger = logging.getLogger(__name__)

_EMOJI_RETRY_ERROR_CODES: Final[frozenset[ConfigErrorCode]] = frozenset(
    {
        ConfigErrorCode.EMOJI_UNREADABLE,
        ConfigErrorCode.EMOJI_INVALID_FORMAT,
        ConfigErrorCode.EMOJI_EXTERNAL,
        ConfigErrorCode.SAME_FAME_EMOJI,
    }
)


@dataclass(frozen=True, slots=True)
class EmojiPickerReactionOutcome:
    """Outcome of validating and persisting a reaction-picker emoji update."""

    status: Literal["saved", "retry", "restricted", "unauthorized", "load_error", "save_error"]
    config: ServerConfig | None = None
    restriction: UserRestriction | None = None
    error: ConfigError | None = None
    is_db_error: bool = False


def _resolve_curr_time(*, ctx: GuildContext) -> datetime:
    return datetime.now(UTC) if ctx.now is None else ensure_utc_datetime(ctx.now)


async def _load_uncached_server_config(*, ctx: GuildContext) -> ServerConfig:
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        return to_server_config(config=await pg_get_server_config(server_id=ctx.server_id, use_cache=False))
    return await get_server_config(db=ctx.db, server_id=ctx.server_id, use_cache=False)


async def _raise_overlap_from_latest_config(
    *,
    ctx: GuildContext,
    proposed_role_ids: list[str],
    overlap_target: Literal["admin", "blocked"],
    err: RoleOverlapError | PgRoleOverlapError,
) -> NoReturn:
    latest = await _load_uncached_server_config(ctx=ctx)
    existing_ids = set(latest.blocked_role_ids if overlap_target == "admin" else latest.admin_role_ids)
    overlap = [rid for rid in proposed_role_ids if rid in existing_ids]
    if not overlap and not proposed_role_ids:
        raise err
    raise ConfigError.admin_blocked_role_overlap(
        role_ids=overlap or proposed_role_ids,
        overlap_target=overlap_target,
    ) from err


async def update_embed_color(
    *,
    ctx: GuildContext,
    embed_color: EmbedColor | str,
) -> ServerConfig:
    """Persists a new embed color for the server."""
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        color_value = embed_color.value if isinstance(embed_color, EmbedColor) else embed_color
        return to_server_config(
            config=await pg_update_server_config(
                server_id=ctx.server_id,
                curr_time=_resolve_curr_time(ctx=ctx),
                embed_color=color_value,
            )
        )
    return await set_embed_color(
        db=ctx.db,
        server_id=ctx.server_id,
        embed_color=embed_color,
    )


async def update_admin_roles(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> ServerConfig:
    """Validates non-self-lockout and blocklist disjointness, then persists updated admin role IDs."""
    role_ids = normalize_role_ids(proposed_role_ids)
    ensure_not_self_lockout(user=actor, proposed_role_ids=role_ids)
    if role_ids:
        current_config = await _load_uncached_server_config(ctx=ctx)
        blocked_set = set(current_config.blocked_role_ids)
        overlap = [rid for rid in role_ids if rid in blocked_set]
        if overlap:
            raise ConfigError.admin_blocked_role_overlap(role_ids=overlap, overlap_target="admin")

    try:
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            return to_server_config(
                config=await pg_update_server_config(
                    server_id=ctx.server_id,
                    curr_time=_resolve_curr_time(ctx=ctx),
                    admin_role_ids=role_ids,
                )
            )
        return await set_admin_roles(
            db=ctx.db,
            server_id=ctx.server_id,
            role_ids=role_ids,
        )
    except (RoleOverlapError, PgRoleOverlapError) as err:
        await _raise_overlap_from_latest_config(
            ctx=ctx,
            proposed_role_ids=role_ids,
            overlap_target="admin",
            err=err,
        )


async def update_blocked_roles(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> ServerConfig:
    """Validates role blocklist constraints and persists updated blocked role IDs for the server."""
    role_ids = normalize_role_ids(proposed_role_ids)
    if ctx.server_id in role_ids:
        raise ConfigError.blocked_everyone_role(role_id=ctx.server_id)

    ensure_not_blocking_self(user=actor, proposed_role_ids=role_ids)
    if role_ids:
        current_config = await _load_uncached_server_config(ctx=ctx)
        admin_set = set(current_config.admin_role_ids)
        overlap = [rid for rid in role_ids if rid in admin_set]
        if overlap:
            raise ConfigError.admin_blocked_role_overlap(role_ids=overlap, overlap_target="blocked")

        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            pg_party_role_ids = await pg_get_party_role_ids(
                server_id=ctx.server_id,
                role_ids=role_ids,
            )
            party_role_ids = [str(rid) for rid in pg_party_role_ids]
        else:
            party_role_ids = await get_party_role_ids_in(
                db=ctx.db,
                server_id=ctx.server_id,
                role_ids=role_ids,
            )
        if party_role_ids:
            raise ConfigError.blocked_party_role(role_ids=party_role_ids)

    try:
        if is_feature_enabled(FeatureFlag.USE_POSTGRES):
            return to_server_config(
                config=await pg_update_server_config(
                    server_id=ctx.server_id,
                    curr_time=_resolve_curr_time(ctx=ctx),
                    blocked_role_ids=role_ids,
                )
            )
        return await set_blocked_roles(
            db=ctx.db,
            server_id=ctx.server_id,
            role_ids=role_ids,
        )
    except (RoleOverlapError, PgRoleOverlapError) as err:
        await _raise_overlap_from_latest_config(
            ctx=ctx,
            proposed_role_ids=role_ids,
            overlap_target="blocked",
            err=err,
        )


async def update_party_divider_role(
    *,
    ctx: GuildContext,
    role: discord.Role | None,
) -> ServerConfig:
    """Validates hierarchy and persists the party divider role ID for the guild."""
    if ctx.guild is None:
        raise ValueError("GuildContext.guild is required to update party divider role")
    validated_role_id = validate_party_divider_role(role=role, guild=ctx.guild)
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        return to_server_config(
            config=await pg_update_server_config(
                server_id=ctx.server_id,
                curr_time=_resolve_curr_time(ctx=ctx),
                party_divider_role_id=validated_role_id,
            )
        )
    return await set_party_divider_role(
        db=ctx.db,
        server_id=ctx.server_id,
        role_id=validated_role_id,
    )


async def update_fame_emojis(
    *,
    ctx: GuildContext,
    fame_emoji_id: str | None,
    defame_emoji_id: str | None,
) -> ServerConfig:
    """Validates distinctness and persists updated fame/defame reaction emojis for the server."""
    try:
        normalized_fame, normalized_defame = validate_fame_emoji_ids(
            fame_emoji_id=fame_emoji_id,
            defame_emoji_id=defame_emoji_id,
        )
    except ValueError as err:
        raise ConfigError.same_fame_emoji() from err

    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        return to_server_config(
            config=await pg_update_server_config(
                server_id=ctx.server_id,
                curr_time=_resolve_curr_time(ctx=ctx),
                fame_emoji_id=normalized_fame,
                defame_emoji_id=normalized_defame,
            )
        )
    return await set_fame_emojis(
        db=ctx.db,
        server_id=ctx.server_id,
        fame_emoji_id=normalized_fame,
        defame_emoji_id=normalized_defame,
    )


async def clear_fame_emoji(
    *,
    ctx: GuildContext,
    config: ServerConfig,
    field: Literal["fame", "defame"],
) -> ServerConfig:
    """Clears either the fame or defame reaction emoji while preserving the other field."""
    new_fame, new_defame = build_updated_fame_emojis(config=config, field=field, emoji_value=None)
    return await update_fame_emojis(
        ctx=ctx,
        fame_emoji_id=new_fame,
        defame_emoji_id=new_defame,
    )


async def reset_server_config(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
) -> ServerConfig:
    """Validates non-self-lockout and resets all server configuration settings to defaults."""
    ensure_not_self_lockout(user=actor, proposed_role_ids=[])
    if is_feature_enabled(FeatureFlag.USE_POSTGRES):
        return to_server_config(
            config=await pg_update_server_config(
                server_id=ctx.server_id,
                curr_time=_resolve_curr_time(ctx=ctx),
                embed_color=PgEmbedColor(DEFAULT_EMBED_COLOR.value),
                admin_role_ids=(),
                blocked_role_ids=(),
                party_divider_role_id=None,
                fame_emoji_id=None,
                defame_emoji_id=None,
            )
        )
    return await upsert_server_config(
        db=ctx.db,
        server_id=ctx.server_id,
    )


async def process_emoji_picker_reaction(
    *,
    ctx: GuildContext,
    user_id: int,
    actor: discord.Member | None,
    field: Literal["fame", "defame"],
    raw_emoji: str | None,
) -> EmojiPickerReactionOutcome:
    """Validates restriction/admin permissions, validates the reacted emoji, and persists it."""
    if ctx.guild is None:
        raise ValueError("GuildContext.guild is required to process emoji picker reaction")

    try:
        restriction = await check_user_restriction(
            db=ctx.db,
            guild_id=ctx.guild_id,
            user=actor if actor is not None else user_id,
            guild=ctx.guild,
        )
    except (*DATABASE_UNAVAILABLE_ERRORS, RestrictionVerificationError):
        return EmojiPickerReactionOutcome(status="load_error", is_db_error=True)
    if restriction is not None:
        return EmojiPickerReactionOutcome(status="restricted", restriction=restriction)

    if actor is None:
        return EmojiPickerReactionOutcome(status="unauthorized")

    try:
        latest_config = await authorize_server_admin(
            db=ctx.db,
            guild_id=ctx.guild_id,
            user=actor,
        )
    except AdminPermissionError:
        return EmojiPickerReactionOutcome(status="unauthorized")
    except Exception as err:
        logger.exception("Failed to reload config during emoji reaction in server %s", ctx.guild_id)
        return EmojiPickerReactionOutcome(
            status="load_error",
            is_db_error=is_database_error(exc=err),
        )

    field_name = "fame_emoji_id" if field == "fame" else "defame_emoji_id"
    try:
        parsed_emoji = validate_emoji_input(
            raw=raw_emoji,
            guild=ctx.guild,
            field_name=field_name,
        )
        if parsed_emoji is None:
            raise ConfigError.emoji_unreadable()
        new_fame, new_defame = build_updated_fame_emojis(
            config=latest_config,
            field=field,
            emoji_value=parsed_emoji,
        )
    except ConfigError as err:
        if err.code in _EMOJI_RETRY_ERROR_CODES:
            return EmojiPickerReactionOutcome(
                status="retry",
                config=latest_config,
                error=err,
            )
        raise

    try:
        updated_config = await update_fame_emojis(
            ctx=ctx,
            fame_emoji_id=new_fame,
            defame_emoji_id=new_defame,
        )
    except ConfigError:
        raise
    except Exception as err:
        logger.exception("Failed to save fame emojis for server %s", ctx.guild_id)
        return EmojiPickerReactionOutcome(
            status="save_error",
            is_db_error=is_database_error(exc=err),
        )

    return EmojiPickerReactionOutcome(status="saved", config=updated_config)
