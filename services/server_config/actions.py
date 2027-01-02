import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, Literal, NoReturn

import discord

from data.common.errors import DatabaseUnavailableError, RoleOverlapError, is_database_error
from data.party.queries import get_party_role_ids
from data.server_config.cache import peek_cached_server_config
from data.server_config.models import ServerConfig
from data.server_config.mutations import update_server_config
from data.server_config.queries import get_server_config
from domain.errors import AdminPermissionError
from domain.server_config.constants import DEFAULT_EMBED_COLOR, EmbedColor
from domain.server_config.errors import ServerConfigError, ServerConfigErrorCode
from domain.server_config.rules import (
    find_overlapping_role_ids,
    normalize_role_ids,
    require_no_admin_blocked_role_overlap,
    require_not_blocking_everyone_role,
    validate_fame_emoji_ids,
)
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    UserRestriction,
    authorize_server_admin,
    check_user_restriction,
    resolve_now,
)
from services.context import GuildContext
from services.errors import RestrictionVerificationError
from services.rotation_hooks import notify_rotation_server_config_updated
from services.server_config.common import (
    build_updated_fame_emojis,
    ensure_not_blocking_self,
    ensure_not_self_lockout,
    validate_emoji_input,
    validate_party_divider_role,
)

logger = logging.getLogger(__name__)

_EMOJI_RETRY_ERROR_CODES: Final[frozenset[ServerConfigErrorCode]] = frozenset(
    {
        ServerConfigErrorCode.EMOJI_UNREADABLE,
        ServerConfigErrorCode.EMOJI_INVALID_FORMAT,
        ServerConfigErrorCode.EMOJI_EXTERNAL,
        ServerConfigErrorCode.SAME_FAME_EMOJI,
    }
)


@dataclass(frozen=True, slots=True)
class EmojiPickerReactionOutcome:
    """Outcome of validating and persisting a reaction-picker emoji update."""

    status: Literal["saved", "retry", "restricted", "unauthorized", "load_error", "save_error"]
    config: ServerConfig | None = None
    restriction: UserRestriction | None = None
    error: ServerConfigError | None = None
    is_db_error: bool = False


async def _raise_overlap_from_latest_config(
    *,
    ctx: GuildContext,
    proposed_role_ids: list[int],
    overlap_target: Literal["admin", "blocked"],
    err: RoleOverlapError,
) -> NoReturn:
    latest = await get_server_config(server_id=ctx.guild_id)
    existing_ids = latest.blocked_role_ids if overlap_target == "admin" else latest.admin_role_ids
    overlap = find_overlapping_role_ids(proposed_role_ids=proposed_role_ids, existing_role_ids=existing_ids)
    if not overlap and not proposed_role_ids:
        raise err
    raise ServerConfigError.admin_blocked_role_overlap(
        role_ids=overlap or proposed_role_ids,
        overlap_target=overlap_target,
    ) from err


def _notify_if_blocked_roles_changed(
    *,
    server_id: int,
    previous_config: ServerConfig | None,
    saved_config: ServerConfig,
) -> None:
    """Notifies rotation listeners when blocked roles changed or the prior cache state was cold."""
    if previous_config is None or frozenset(saved_config.blocked_role_ids) != frozenset(
        previous_config.blocked_role_ids
    ):
        notify_rotation_server_config_updated(server_id=server_id)


async def update_embed_color(
    *,
    ctx: GuildContext,
    embed_color: EmbedColor | str,
) -> ServerConfig:
    """Persists a new embed color for the server."""
    return await update_server_config(
        server_id=ctx.guild_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
        embed_color=embed_color,
    )


async def update_admin_roles(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    proposed_role_ids: Iterable[int | str],
) -> ServerConfig:
    """Validates non-self-lockout and blocklist disjointness, then persists updated admin role IDs."""
    role_ids = normalize_role_ids(role_ids=proposed_role_ids)
    ensure_not_self_lockout(user=actor, proposed_role_ids=role_ids)
    if role_ids:
        current_config = await get_server_config(server_id=ctx.guild_id)
        require_no_admin_blocked_role_overlap(
            proposed_role_ids=role_ids,
            existing_role_ids=current_config.blocked_role_ids,
            overlap_target="admin",
        )

    try:
        return await update_server_config(
            server_id=ctx.guild_id,
            curr_time=resolve_now(curr_time=ctx.curr_time),
            admin_role_ids=role_ids,
        )
    except RoleOverlapError as err:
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
    proposed_role_ids: Iterable[int | str],
) -> ServerConfig:
    """Validates role blocklist constraints and persists updated blocked role IDs for the server."""
    role_ids = normalize_role_ids(role_ids=proposed_role_ids)
    require_not_blocking_everyone_role(role_ids=role_ids, guild_id=ctx.guild_id)

    ensure_not_blocking_self(user=actor, proposed_role_ids=role_ids)
    if role_ids:
        current_config = await get_server_config(server_id=ctx.guild_id)
        require_no_admin_blocked_role_overlap(
            proposed_role_ids=role_ids,
            existing_role_ids=current_config.admin_role_ids,
            overlap_target="blocked",
        )

        party_role_ids = await get_party_role_ids(
            server_id=ctx.guild_id,
            role_ids=role_ids,
        )
        if party_role_ids:
            raise ServerConfigError.blocked_party_role(role_ids=party_role_ids)

    previous_config = peek_cached_server_config(server_id=ctx.guild_id)
    try:
        saved = await update_server_config(
            server_id=ctx.guild_id,
            curr_time=resolve_now(curr_time=ctx.curr_time),
            blocked_role_ids=role_ids,
        )
    except RoleOverlapError as err:
        await _raise_overlap_from_latest_config(
            ctx=ctx,
            proposed_role_ids=role_ids,
            overlap_target="blocked",
            err=err,
        )
    # Notify when the blocked role set actually changed or when the cache was cold before saving.
    _notify_if_blocked_roles_changed(
        server_id=ctx.guild_id,
        previous_config=previous_config,
        saved_config=saved,
    )
    return saved


async def update_party_divider_role(
    *,
    ctx: GuildContext,
    role: discord.Role | None,
) -> ServerConfig:
    """Validates hierarchy and persists the party divider role ID for the guild."""
    if ctx.guild is None:
        raise ValueError("GuildContext.guild is required to update party divider role")
    validated_role_id = validate_party_divider_role(role=role, guild=ctx.guild)
    return await update_server_config(
        server_id=ctx.guild_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
        party_divider_role_id=validated_role_id,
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
        raise ServerConfigError.same_fame_emoji() from err

    return await update_server_config(
        server_id=ctx.guild_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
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
    previous_config = peek_cached_server_config(server_id=ctx.guild_id)
    saved = await update_server_config(
        server_id=ctx.guild_id,
        curr_time=resolve_now(curr_time=ctx.curr_time),
        embed_color=DEFAULT_EMBED_COLOR,
        admin_role_ids=(),
        blocked_role_ids=(),
        party_divider_role_id=None,
        fame_emoji_id=None,
        defame_emoji_id=None,
    )
    _notify_if_blocked_roles_changed(
        server_id=ctx.guild_id,
        previous_config=previous_config,
        saved_config=saved,
    )
    return saved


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
            guild_id=ctx.guild_id,
            user=actor if actor is not None else user_id,
            guild=ctx.guild,
            timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
        )
    except (DatabaseUnavailableError, RestrictionVerificationError):
        return EmojiPickerReactionOutcome(status="load_error", is_db_error=True)
    if restriction is not None:
        return EmojiPickerReactionOutcome(status="restricted", restriction=restriction)

    if actor is None:
        return EmojiPickerReactionOutcome(status="unauthorized")

    try:
        latest_config = await authorize_server_admin(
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
            raise ServerConfigError.emoji_unreadable()
        new_fame, new_defame = build_updated_fame_emojis(
            config=latest_config,
            field=field,
            emoji_value=parsed_emoji,
        )
    except ServerConfigError as err:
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
    except ServerConfigError:
        raise
    except Exception as err:
        logger.exception("Failed to save fame emojis for server %s", ctx.guild_id)
        return EmojiPickerReactionOutcome(
            status="save_error",
            is_db_error=is_database_error(exc=err),
        )

    return EmojiPickerReactionOutcome(status="saved", config=updated_config)
