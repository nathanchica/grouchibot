import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import EmbedColor
from db.errors import AccessCheckLookupError, RoleOverlapError, is_database_error
from db.models import ServerConfig
from db.server_config import (
    get_server_config,
    set_admin_roles,
    set_blocked_roles,
    set_embed_color,
    set_fame_emojis,
    upsert_server_config,
)
from db.validators import normalize_role_ids, validate_fame_emoji_ids
from services.common import UserAccessRestriction, authorize_server_admin, get_user_access_restriction
from services.config.common import (
    build_updated_fame_emojis,
    ensure_not_self_blocked,
    ensure_not_self_lockout,
    validate_emoji_input,
)
from services.config.errors import (
    AdminBlockedRoleOverlapError,
    ConfigError,
    ConfigSaveError,
    InvalidEmojiInputError,
    SameFameEmojiError,
)
from services.errors import AdminPermissionError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EmojiPickerReactionOutcome:
    """Outcome of validating and persisting a reaction-picker emoji update."""

    status: Literal["saved", "retry", "restricted", "unauthorized", "load_error", "save_error"]
    config: ServerConfig | None = None
    restriction: UserAccessRestriction | None = None
    error: ConfigError | None = None
    is_db_error: bool = False


async def load_server_config(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
) -> ServerConfig:
    """Loads the server's current configuration (using the server config cache)."""
    return await get_server_config(db=db, server_id=str(guild_id))


async def update_embed_color(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    embed_color: EmbedColor | str,
) -> ServerConfig:
    """Persists a new embed color for `guild_id`, raising `ConfigSaveError` on failure."""
    try:
        return await set_embed_color(
            db=db,
            server_id=str(guild_id),
            embed_color=embed_color,
        )
    except Exception as err:
        logger.exception("Failed to save embed color for server %s", guild_id)
        raise ConfigSaveError(action="embed_color", is_db_error=is_database_error(exc=err)) from err


async def update_admin_roles(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> ServerConfig:
    """Validates non-self-lockout and disjointness, then persists updated admin role IDs for `guild_id`."""
    try:
        role_ids = normalize_role_ids(proposed_role_ids)
    except Exception as err:
        raise ConfigSaveError(action="admin_roles", is_db_error=False) from err
    ensure_not_self_lockout(user=actor, proposed_role_ids=role_ids)
    try:
        return await set_admin_roles(
            db=db,
            server_id=str(guild_id),
            role_ids=role_ids,
        )
    except RoleOverlapError as err:
        raise AdminBlockedRoleOverlapError(overlapping_role_ids=err.overlapping_role_ids) from err
    except Exception as err:
        logger.exception("Failed to save admin roles for server %s", guild_id)
        raise ConfigSaveError(action="admin_roles", is_db_error=is_database_error(exc=err)) from err


async def update_blocked_roles(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    proposed_role_ids: Iterable[str],
) -> ServerConfig:
    """Validates non-self-blocking and disjointness, then persists updated blocked role IDs for `guild_id`."""
    try:
        role_ids = normalize_role_ids(proposed_role_ids)
    except Exception as err:
        raise ConfigSaveError(action="blocked_roles", is_db_error=False) from err
    ensure_not_self_blocked(user=actor, proposed_blocked_role_ids=role_ids)
    try:
        return await set_blocked_roles(
            db=db,
            server_id=str(guild_id),
            role_ids=role_ids,
        )
    except RoleOverlapError as err:
        raise AdminBlockedRoleOverlapError(overlapping_role_ids=err.overlapping_role_ids) from err
    except Exception as err:
        logger.exception("Failed to save blocked roles for server %s", guild_id)
        raise ConfigSaveError(action="blocked_roles", is_db_error=is_database_error(exc=err)) from err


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
        raise SameFameEmojiError() from err

    try:
        return await set_fame_emojis(
            db=db,
            server_id=str(guild_id),
            fame_emoji_id=normalized_fame,
            defame_emoji_id=normalized_defame,
        )
    except Exception as err:
        logger.exception("Failed to save fame emojis for server %s", guild_id)
        raise ConfigSaveError(action="fame_emojis", is_db_error=is_database_error(exc=err)) from err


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
        raise ConfigSaveError(action="reset", is_db_error=is_database_error(exc=err)) from err


async def process_emoji_picker_reaction(
    *,
    db: AsyncIOMotorDatabase,
    guild: discord.Guild,
    user_id: int,
    actor: discord.Member | None,
    field: Literal["fame", "defame"],
    raw_emoji: str | None,
) -> EmojiPickerReactionOutcome:
    """Validates access/admin permissions, validates the reacted emoji, and persists it."""
    if actor is None:
        return EmojiPickerReactionOutcome(status="unauthorized")

    try:
        restriction = await get_user_access_restriction(
            db=db,
            guild_id=guild.id,
            guild=guild,
            user=actor,
            user_id=user_id,
        )
    except AccessCheckLookupError:
        return EmojiPickerReactionOutcome(status="load_error", is_db_error=True)
    if restriction is not None:
        return EmojiPickerReactionOutcome(status="restricted", restriction=restriction)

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
            raise InvalidEmojiInputError(reason="unreadable")
        new_fame, new_defame = build_updated_fame_emojis(
            config=latest_config,
            field=field,
            emoji_value=parsed_emoji,
        )
    except (InvalidEmojiInputError, SameFameEmojiError) as err:
        return EmojiPickerReactionOutcome(
            status="retry",
            config=latest_config,
            error=err,
        )

    try:
        updated_config = await update_fame_emojis(
            db=db,
            guild_id=guild.id,
            fame_emoji_id=new_fame,
            defame_emoji_id=new_defame,
        )
    except ConfigSaveError as err:
        return EmojiPickerReactionOutcome(status="save_error", is_db_error=err.is_db_error)

    return EmojiPickerReactionOutcome(status="saved", config=updated_config)
