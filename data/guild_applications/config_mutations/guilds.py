"""Registration and settings-update mutation handlers for guild applications guild configs."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Final

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors as classicrank_executors
from data.common.errors import DuplicateRecordError, is_unique_violation
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.config import (
    ScopedConfigMutation,
    clone_server_application_guild,
    get_guild_applications_config_cache,
)
from data.guild_applications.config_mutations.common import (
    STATEFUL_GUILD_CHANNEL_SLOTS,
    ReloadedGuildConfig,
    find_guild_in_config,
    reload_config_and_guild,
    require_immutable_channel_transition,
)
from data.guild_applications.errors import (
    GuildApplicationChannelConflictError,
    GuildApplicationsGuildCapacityError,
)
from data.guild_applications.models import ServerApplicationGuild
from data.guild_applications.mutation_validators import (
    RegisterApplicationGuildInput,
    UpdateApplicationGuildInput,
)
from data.guild_applications.types import RegisterApplicationGuildResult
from domain.classicrank.models import ClassicRankGuild
from domain.guild_applications.constants import GUILD_APPLICATIONS_MAX_GUILDS
from utils.types import UNSET, UnsetType

_UNIQUE_CHANNEL_CONSTRAINT_SLOTS: Final[Mapping[str, str]] = {
    "uq_app_guilds_server_open_channel": "open_channel_id",
    "uq_app_guilds_server_waitlist_channel": "waitlist_channel_id",
    "uq_app_guilds_server_threads_parent": "threads_parent_channel_id",
}
_MUTABLE_GUILD_SCALAR_FIELDS: Final[tuple[str, ...]] = (
    "is_paused",
    "description",
    "welcome_channel_id",
    "show_waitlist_position",
    "require_timezone",
    "require_character",
    "require_preferred_name",
    "welcome_message",
    "rejection_message",
    "launcher_message_id",
    "dashboard_message_id",
    "waitlist_index_message_id",
)


def _require_no_guild_channel_collisions(
    *,
    target_guild_id: int,
    newly_set_channels: Mapping[str, int],
    effective_channels: Mapping[str, int | None],
    landing_channel_id: int | None,
    waitlist_status_channel_id: int | None,
    all_guilds: Sequence[ServerApplicationGuild],
) -> None:
    for target_slot, channel_id in newly_set_channels.items():
        if landing_channel_id is not None and channel_id == landing_channel_id:
            raise GuildApplicationChannelConflictError(
                channel_id=channel_id,
                target_slot=target_slot,
                conflicting_slot="landing_channel_id",
                conflicting_guild_config_id=None,
            )
        if waitlist_status_channel_id is not None and channel_id == waitlist_status_channel_id:
            raise GuildApplicationChannelConflictError(
                channel_id=channel_id,
                target_slot=target_slot,
                conflicting_slot="waitlist_status_channel_id",
                conflicting_guild_config_id=None,
            )

        # Intra-guild: no two stateful slots on the same guild may share a channel.
        for sibling_slot, sibling_channel_id in effective_channels.items():
            if sibling_slot != target_slot and sibling_channel_id == channel_id:
                raise GuildApplicationChannelConflictError(
                    channel_id=channel_id,
                    target_slot=target_slot,
                    conflicting_slot=sibling_slot,
                    conflicting_guild_config_id=target_guild_id,
                )

        # Cross-guild: archive_channel_id may be shared across distinct guilds; all other pairs conflict.
        for other_guild in all_guilds:
            if other_guild.id == target_guild_id:
                continue
            for other_slot in STATEFUL_GUILD_CHANNEL_SLOTS:
                if target_slot == "archive_channel_id" and other_slot == "archive_channel_id":
                    continue
                if getattr(other_guild, other_slot) == channel_id:
                    raise GuildApplicationChannelConflictError(
                        channel_id=channel_id,
                        target_slot=target_slot,
                        conflicting_slot=other_slot,
                        conflicting_guild_config_id=other_guild.id,
                    )


def _translate_channel_unique_error(
    *,
    err: IntegrityError,
    values: Mapping[str, object],
) -> GuildApplicationChannelConflictError | None:
    for constraint_name, slot in _UNIQUE_CHANNEL_CONSTRAINT_SLOTS.items():
        if is_unique_violation(exc=err, constraint_name=constraint_name):
            raw_channel_id = values.get(slot)
            channel_id = raw_channel_id if isinstance(raw_channel_id, int) else 0
            return GuildApplicationChannelConflictError(
                channel_id=channel_id,
                target_slot=slot,
                conflicting_slot=slot,
            )
    return None


async def handle_register_application_guild(
    *,
    server_id: int,
    guild: ClassicRankGuild,
    curr_time: datetime,
) -> RegisterApplicationGuildResult:
    """Atomically upserts the ClassicRank guild record and registers it under `server_id`."""
    params = RegisterApplicationGuildInput.model_validate(
        {
            "server_id": server_id,
            "guild": guild,
            "curr_time": curr_time,
        }
    )
    verified_guild = params.guild

    async def _write(session: AsyncSession) -> RegisterApplicationGuildResult:
        # Phase 1: Serialize registrations per server and verify uniqueness and the 10-guild cap.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        existing_guilds = existing.guilds if existing is not None else []
        if any(
            row.world == verified_guild.world and row.normalized_guild_name == verified_guild.normalized_name
            for row in existing_guilds
        ):
            raise DuplicateRecordError(
                f"Guild '{verified_guild.name}' is already registered for server '{params.server_id}'"
            )
        if len(existing_guilds) >= GUILD_APPLICATIONS_MAX_GUILDS:
            raise GuildApplicationsGuildCapacityError(
                max_guilds=GUILD_APPLICATIONS_MAX_GUILDS,
                current_count=len(existing_guilds),
                requested_count=1,
            )

        # Phase 2: Ensure parent config row exists without modifying server-level settings.
        await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            load_guilds=False,
        )

        # Phase 3: Upsert ClassicRank guild row so fk_app_guilds_classicrank_guild is satisfied.
        # Only replace roster members when non-empty so empty payloads never wipe shared watch rosters.
        await classicrank_executors.upsert_classicrank_guild_row(
            session=session,
            guild=verified_guild,
            curr_time=params.curr_time,
        )
        if verified_guild.roster:
            await classicrank_executors.replace_classicrank_guild_roster_members(
                session=session,
                world=verified_guild.world,
                normalized_guild_name=verified_guild.normalized_name,
                members=verified_guild.roster,
            )

        # Phase 4: Insert the new application guild config row and reload the full config tree.
        next_sort_order = max((row.sort_order for row in existing_guilds), default=-1) + 1
        try:
            inserted = await mutation_executors.insert_application_guild_row(
                session=session,
                server_id=params.server_id,
                world=verified_guild.world,
                normalized_guild_name=verified_guild.normalized_name,
                guild_name=verified_guild.name,
                sort_order=next_sort_order,
                curr_time=params.curr_time,
            )
        except IntegrityError as err:
            if is_unique_violation(exc=err, constraint_name="uq_app_guilds_server_world_key"):
                raise DuplicateRecordError(
                    f"Guild '{verified_guild.name}' is already registered for server '{params.server_id}'"
                ) from err
            raise

        inserted_guild_id = inserted.id
        reloaded = await reload_config_and_guild(
            session=session,
            server_id=params.server_id,
            guild_config_id=inserted_guild_id,
            missing_guild_message=f"Registered guild '{inserted_guild_id}' missing after insert",
        )
        return RegisterApplicationGuildResult(
            config=reloaded.config,
            guild=reloaded.guild,
        )

    def _on_commit(result: RegisterApplicationGuildResult, tx: ScopedConfigMutation) -> None:
        tx.set(result.config)

    return await get_guild_applications_config_cache().run_transaction(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
        idempotent=False,
        operation_name="guild_applications.register_guild",
    )


async def handle_update_application_guild(
    *,
    server_id: int,
    guild_config_id: int,
    curr_time: datetime,
    is_paused: bool | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    open_channel_id: int | UnsetType | None = UNSET,
    waitlist_channel_id: int | UnsetType | None = UNSET,
    archive_channel_id: int | UnsetType | None = UNSET,
    threads_parent_channel_id: int | UnsetType | None = UNSET,
    welcome_channel_id: int | UnsetType | None = UNSET,
    show_waitlist_position: bool | UnsetType = UNSET,
    require_timezone: bool | UnsetType = UNSET,
    require_character: bool | UnsetType = UNSET,
    min_character_level: int | UnsetType | None = UNSET,
    require_preferred_name: bool | UnsetType = UNSET,
    welcome_message: str | UnsetType | None = UNSET,
    rejection_message: str | UnsetType | None = UNSET,
    launcher_message_id: int | UnsetType | None = UNSET,
    dashboard_message_id: int | UnsetType | None = UNSET,
    waitlist_index_message_id: int | UnsetType | None = UNSET,
) -> ServerApplicationGuild | None:
    """Updates partial settings on a registered guild config, enforcing immutability and channel isolation."""
    params = UpdateApplicationGuildInput.model_validate(
        {
            "server_id": server_id,
            "guild_config_id": guild_config_id,
            "curr_time": curr_time,
            "is_paused": is_paused,
            "description": description,
            "open_channel_id": open_channel_id,
            "waitlist_channel_id": waitlist_channel_id,
            "archive_channel_id": archive_channel_id,
            "threads_parent_channel_id": threads_parent_channel_id,
            "welcome_channel_id": welcome_channel_id,
            "show_waitlist_position": show_waitlist_position,
            "require_timezone": require_timezone,
            "require_character": require_character,
            "min_character_level": min_character_level,
            "require_preferred_name": require_preferred_name,
            "welcome_message": welcome_message,
            "rejection_message": rejection_message,
            "launcher_message_id": launcher_message_id,
            "dashboard_message_id": dashboard_message_id,
            "waitlist_index_message_id": waitlist_index_message_id,
        }
    )

    async def _write(session: AsyncSession) -> ReloadedGuildConfig | None:
        # Phase 1: Lock server config and locate target guild.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing_config = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        target_guild = find_guild_in_config(config=existing_config, guild_config_id=params.guild_config_id)
        if existing_config is None or target_guild is None:
            return None

        # Phase 2: Enforce immutability and cross-slot/cross-guild collision rules for stateful channels.
        requested_channels: dict[str, int | UnsetType | None] = {
            "open_channel_id": params.open_channel_id,
            "waitlist_channel_id": params.waitlist_channel_id,
            "archive_channel_id": params.archive_channel_id,
            "threads_parent_channel_id": params.threads_parent_channel_id,
        }
        update_values: dict[str, object] = {}
        effective_channels: dict[str, int | None] = {
            slot: getattr(target_guild, slot) for slot in STATEFUL_GUILD_CHANNEL_SLOTS
        }
        newly_set_channels: dict[str, int] = {}
        for slot, requested in requested_channels.items():
            if isinstance(requested, UnsetType):
                continue
            current_channel_id: int | None = getattr(target_guild, slot)
            require_immutable_channel_transition(
                slot=slot,
                current_channel_id=current_channel_id,
                requested_channel_id=requested,
            )
            effective_channels[slot] = requested
            if current_channel_id is None and requested is not None:
                newly_set_channels[slot] = requested
                update_values[slot] = requested

        if newly_set_channels:
            _require_no_guild_channel_collisions(
                target_guild_id=target_guild.id,
                newly_set_channels=newly_set_channels,
                effective_channels=effective_channels,
                landing_channel_id=existing_config.landing_channel_id,
                waitlist_status_channel_id=existing_config.waitlist_status_channel_id,
                all_guilds=existing_config.guilds,
            )

        # Phase 3: Apply prerequisite coupling and remaining mutable fields.
        effective_require_character = (
            target_guild.require_character
            if isinstance(params.require_character, UnsetType)
            else params.require_character
        )
        effective_min_level: int | None
        if params.require_character is False and isinstance(params.min_character_level, UnsetType):
            effective_min_level = None
            update_values["min_character_level"] = None
        elif isinstance(params.min_character_level, UnsetType):
            effective_min_level = target_guild.min_character_level
        else:
            effective_min_level = params.min_character_level
            update_values["min_character_level"] = params.min_character_level

        if not effective_require_character and effective_min_level is not None:
            raise ValueError("min_character_level cannot be set when require_character is False")

        for field_name in _MUTABLE_GUILD_SCALAR_FIELDS:
            field_value = getattr(params, field_name)
            if not isinstance(field_value, UnsetType):
                update_values[field_name] = field_value

        if not update_values:
            return ReloadedGuildConfig(
                config=existing_config,
                guild=clone_server_application_guild(guild=target_guild),
            )

        try:
            await mutation_executors.update_application_guild_row(
                session=session,
                guild_config_id=params.guild_config_id,
                server_id=params.server_id,
                values=update_values,
                curr_time=params.curr_time,
                reload=False,
            )
        except IntegrityError as err:
            translated = _translate_channel_unique_error(err=err, values=update_values)
            if translated is not None:
                raise translated from err
            raise

        await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            load_guilds=False,
        )
        return await reload_config_and_guild(
            session=session,
            server_id=params.server_id,
            guild_config_id=params.guild_config_id,
            missing_guild_message=f"Guild config '{params.guild_config_id}' missing after update",
        )

    def _on_commit(result: ReloadedGuildConfig | None, tx: ScopedConfigMutation) -> None:
        if result is not None:
            tx.set(result.config)

    outcome = await get_guild_applications_config_cache().run_transaction(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
        idempotent=True,
        operation_name="guild_applications.update_guild",
    )
    return None if outcome is None else outcome.guild
