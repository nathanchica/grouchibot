"""Shared constants, DTOs, guards, and reload helpers for guild applications config mutations."""

from dataclasses import dataclass
from typing import Final

from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.guild_applications import executors
from data.guild_applications.cache.config import clone_server_application_guild
from data.guild_applications.errors import GuildApplicationChannelImmutableError
from data.guild_applications.models import ServerApplicationConfig, ServerApplicationGuild

STATEFUL_GUILD_CHANNEL_SLOTS: Final[tuple[str, ...]] = (
    "open_channel_id",
    "waitlist_channel_id",
    "archive_channel_id",
    "threads_parent_channel_id",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ReloadedGuildConfig:
    """Reloaded server config paired with a cloned snapshot of the mutated guild."""

    config: ServerApplicationConfig
    guild: ServerApplicationGuild


def require_immutable_channel_transition(
    *,
    slot: str,
    current_channel_id: int | None,
    requested_channel_id: int | None,
) -> None:
    """Raises if a bound stateful channel slot is asked to change to a different ID or clear."""
    if current_channel_id is not None and requested_channel_id != current_channel_id:
        raise GuildApplicationChannelImmutableError(
            channel_slot=slot,
            current_channel_id=current_channel_id,
            requested_channel_id=requested_channel_id,
        )


def find_guild_in_config(
    *,
    config: ServerApplicationConfig | None,
    guild_config_id: int,
) -> ServerApplicationGuild | None:
    """Returns the guild config matching `guild_config_id` inside `config`, or `None`."""
    if config is None:
        return None
    for guild in config.guilds:
        if guild.id == guild_config_id:
            return guild
    return None


def require_reloaded_config(
    *,
    config: ServerApplicationConfig | None,
    server_id: int,
) -> ServerApplicationConfig:
    """Guards post-mutation reloads so a missing server config fails loudly."""
    if config is None:
        raise NoResultFound(f"ServerApplicationConfig missing after mutation for server_id={server_id}")
    return config


async def reload_config_and_guild(
    *,
    session: AsyncSession,
    server_id: int,
    guild_config_id: int,
    missing_guild_message: str,
) -> ReloadedGuildConfig:
    """Expires session state, reloads the server config tree, and clones the target guild."""
    session.expire_all()
    reloaded = require_reloaded_config(
        config=await executors.select_application_config(session=session, server_id=server_id),
        server_id=server_id,
    )
    reloaded_guild = find_guild_in_config(config=reloaded, guild_config_id=guild_config_id)
    if reloaded_guild is None:
        raise NoResultFound(missing_guild_message)
    return ReloadedGuildConfig(
        config=reloaded,
        guild=clone_server_application_guild(guild=reloaded_guild),
    )
