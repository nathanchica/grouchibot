import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import EmbedColor
from db.errors import TimeoutLookupError, is_database_error
from db.models import ServerConfig
from db.server_config import (
    set_admin_roles,
    set_embed_color,
    set_fame_emojis,
    set_party_divider_role,
    upsert_server_config,
)
from db.timeouts import fetch_active_timeout
from db.validators import validate_fame_emoji_ids
from services.common import authorize_server_admin
from services.config.common import (
    build_updated_fame_emojis,
    ensure_not_self_lockout,
    validate_emoji_input,
    validate_party_divider_role,
)
from services.config.errors import ConfigError, ConfigErrorCode
from services.errors import AdminPermissionError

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

    status: Literal["saved", "retry", "timeout", "unauthorized", "load_error", "save_error"]
    config: ServerConfig | None = None
    expires_at: datetime | None = None
    error: ConfigError | None = None
    is_db_error: bool = False


async def update_embed_color(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    embed_color: EmbedColor | str,
) -> ServerConfig:
    """Persists a new embed color for `guild_id`, raising `ConfigError` (`ConfigErrorCode.SAVE_FAILED`) on failure."""
    try:
        return await set_embed_color(
            db=db,
            server_id=str(guild_id),
            embed_color=embed_color,
        )
    except Exception as err:
        logger.exception("Failed to save embed color for server %s", guild_id)
        raise ConfigError.save_failed(action="embed_color", is_db_error=is_database_error(exc=err)) from err


async def update_admin_roles(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> ServerConfig:
    """Validates non-self-lockout and persists updated admin role IDs for `guild_id`."""
    role_ids = list(proposed_role_ids)
    ensure_not_self_lockout(user=actor, proposed_role_ids=role_ids)
    try:
        return await set_admin_roles(
            db=db,
            server_id=str(guild_id),
            role_ids=role_ids,
        )
    except Exception as err:
        logger.exception("Failed to save admin roles for server %s", guild_id)
        raise ConfigError.save_failed(action="admin_roles", is_db_error=is_database_error(exc=err)) from err


async def update_party_divider_role(
    *,
    db: AsyncIOMotorDatabase,
    guild: discord.Guild,
    role: discord.Role | None,
) -> ServerConfig:
    """Validates hierarchy and persists the party divider role ID for `guild`."""
    validated_role_id = validate_party_divider_role(role=role, guild=guild)
    try:
        return await set_party_divider_role(
            db=db,
            server_id=str(guild.id),
            role_id=validated_role_id,
        )
    except Exception as err:
        logger.exception("Failed to save party divider role for server %s", guild.id)
        raise ConfigError.save_failed(action="party_divider_role", is_db_error=is_database_error(exc=err)) from err


async def update_fame_emojis(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    fame_emoji_id: str | None,
    defame_emoji_id: str | None,
) -> ServerConfig:
    """Validates distinctness and persists updated fame/defame reaction emojis for `guild_id`."""
    try:
        normalized_fame, normalized_defame = validate_fame_emoji_ids(
            fame_emoji_id=fame_emoji_id,
            defame_emoji_id=defame_emoji_id,
        )
    except ValueError as err:
        raise ConfigError.same_fame_emoji() from err

    try:
        return await set_fame_emojis(
            db=db,
            server_id=str(guild_id),
            fame_emoji_id=normalized_fame,
            defame_emoji_id=normalized_defame,
        )
    except Exception as err:
        logger.exception("Failed to save fame emojis for server %s", guild_id)
        raise ConfigError.save_failed(action="fame_emojis", is_db_error=is_database_error(exc=err)) from err


async def clear_fame_emoji(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    config: ServerConfig,
    field: Literal["fame", "defame"],
) -> ServerConfig:
    """Clears either the fame or defame reaction emoji while preserving the other field."""
    new_fame, new_defame = build_updated_fame_emojis(config=config, field=field, emoji_value=None)
    return await update_fame_emojis(
        db=db,
        guild_id=guild_id,
        fame_emoji_id=new_fame,
        defame_emoji_id=new_defame,
    )


async def reset_server_config(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
) -> ServerConfig:
    """Validates non-self-lockout and resets all server configuration settings to defaults."""
    ensure_not_self_lockout(user=actor, proposed_role_ids=[])
    try:
        return await upsert_server_config(
            db=db,
            server_id=str(guild_id),
        )
    except Exception as err:
        logger.exception("Failed to reset server config for server %s", guild_id)
        raise ConfigError.save_failed(action="reset", is_db_error=is_database_error(exc=err)) from err


async def process_emoji_picker_reaction(
    *,
    db: AsyncIOMotorDatabase,
    guild: discord.Guild,
    user_id: int,
    actor: discord.Member | None,
    field: Literal["fame", "defame"],
    raw_emoji: str | None,
) -> EmojiPickerReactionOutcome:
    """Validates timeout/admin permissions, validates the reacted emoji, and persists it."""
    try:
        timeout = await fetch_active_timeout(
            db=db,
            guild_id=guild.id,
            user_id=user_id,
        )
    except TimeoutLookupError:
        return EmojiPickerReactionOutcome(status="load_error", is_db_error=True)
    if timeout is not None:
        return EmojiPickerReactionOutcome(status="timeout", expires_at=timeout.expires_at)

    if actor is None:
        return EmojiPickerReactionOutcome(status="unauthorized")

    try:
        latest_config = await authorize_server_admin(
            db=db,
            guild_id=guild.id,
            user=actor,
        )
    except AdminPermissionError:
        return EmojiPickerReactionOutcome(status="unauthorized")
    except Exception as err:
        logger.exception("Failed to reload config during emoji reaction in server %s", guild.id)
        return EmojiPickerReactionOutcome(
            status="load_error",
            is_db_error=is_database_error(exc=err),
        )

    field_name = "fame_emoji_id" if field == "fame" else "defame_emoji_id"
    try:
        parsed_emoji = validate_emoji_input(
            raw=raw_emoji,
            guild=guild,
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
            db=db,
            guild_id=guild.id,
            fame_emoji_id=new_fame,
            defame_emoji_id=new_defame,
        )
    except ConfigError as err:
        if err.code is ConfigErrorCode.SAVE_FAILED:
            return EmojiPickerReactionOutcome(status="save_error", is_db_error=err.context.is_db_error)
        raise

    return EmojiPickerReactionOutcome(status="saved", config=updated_config)
