"""Validation, locking, and cache write-through handlers for guild applications config mutations."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Final, Literal

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors as classicrank_executors
from data.classicrank.types import ClassicRankGuild
from data.client import DbLifecycleState
from data.common.errors import DuplicateRecordError, is_unique_violation
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.config import (
    ScopedConfigMutation,
    clone_server_application_config,
    clone_server_application_guild,
    get_guild_applications_config_cache,
)
from data.guild_applications.cache.lifecycle import get_guild_applications_index_lock
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_GUILDS,
    GUILD_APPLICATIONS_MAX_QUESTIONS,
    GUILD_APPLICATIONS_MAX_ROLES_PER_ACTION,
    GuildApplicationRoleAction,
)
from data.guild_applications.errors import (
    GuildApplicationChannelConflictError,
    GuildApplicationChannelImmutableError,
    GuildApplicationQuestionCapacityError,
    GuildApplicationRoleCapacityError,
    GuildApplicationRoleOverlapError,
    GuildApplicationsGuildCapacityError,
)
from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
)
from data.guild_applications.mutation_validators import (
    RegisterApplicationGuildInput,
    RemoveApplicationGuildInput,
    ReplaceApplicationGuildQuestionsInput,
    ResetServerApplicationConfigInput,
    UpdateApplicationGuildInput,
    UpdateApplicationGuildRolesInput,
    UpdateServerApplicationConfigInput,
)
from data.guild_applications.types import (
    GuildApplicationKey,
    RegisterApplicationGuildResult,
    RemoveApplicationGuildResult,
    ResetServerApplicationConfigResult,
)
from utils.types import UNSET, UnsetType

_STATEFUL_GUILD_CHANNEL_SLOTS: Final[tuple[str, ...]] = (
    "open_channel_id",
    "waitlist_channel_id",
    "archive_channel_id",
    "threads_parent_channel_id",
)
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


def _require_immutable_channel_transition(
    *,
    slot: str,
    current_channel_id: int | None,
    requested_channel_id: int | None,
) -> None:
    if current_channel_id is not None and requested_channel_id != current_channel_id:
        raise GuildApplicationChannelImmutableError(
            channel_slot=slot,
            current_channel_id=current_channel_id,
            requested_channel_id=requested_channel_id,
        )


def _require_no_landing_channel_collisions(
    *,
    landing_channel_id: int,
    guilds: Sequence[ServerApplicationGuild],
) -> None:
    for guild in guilds:
        for slot in _STATEFUL_GUILD_CHANNEL_SLOTS:
            existing_id: int | None = getattr(guild, slot)
            if existing_id == landing_channel_id:
                raise GuildApplicationChannelConflictError(
                    channel_id=landing_channel_id,
                    target_slot="landing_channel_id",
                    conflicting_slot=slot,
                    conflicting_guild_config_id=guild.id,
                )


def _require_no_guild_channel_collisions(
    *,
    target_guild_id: int,
    newly_set_channels: Mapping[str, int],
    effective_channels: Mapping[str, int | None],
    landing_channel_id: int | None,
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
            for other_slot in _STATEFUL_GUILD_CHANNEL_SLOTS:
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


def _require_disjoint_outcome_roles(
    *,
    outcome: Literal["accept", "reject"],
    add_role_ids: Sequence[int],
    remove_role_ids: Sequence[int],
) -> None:
    remove_set = set(remove_role_ids)
    overlap = tuple(role_id for role_id in add_role_ids if role_id in remove_set)
    if overlap:
        raise GuildApplicationRoleOverlapError(outcome=outcome, overlapping_role_ids=overlap)


def _evict_guild_removed_applications(
    *,
    server_id: int,
    transitioned_applications: Sequence[GuildApplication],
    lifecycle_state: DbLifecycleState,
) -> None:
    if not transitioned_applications:
        return
    app_ids = tuple(app.id for app in transitioned_applications)
    thread_ids = tuple(app.thread_id for app in transitioned_applications if app.thread_id is not None)
    # Only evict the newly transitioned GUILD_REMOVED rows so 7-day ACCEPTED/REJECTED rows remain indexed.
    get_tracked_thread_index().evict_applications(
        application_ids=app_ids,
        thread_ids=thread_ids,
        lifecycle_state=lifecycle_state,
    )
    get_active_applicant_index().remove_applications(
        server_id=server_id,
        application_ids=app_ids,
        lifecycle_state=lifecycle_state,
    )


def _invalidate_server_indexes(*, server_id: int, lifecycle_state: DbLifecycleState) -> None:
    get_tracked_thread_index().invalidate_server(
        server_id=server_id,
        lifecycle_state=lifecycle_state,
    )
    get_active_applicant_index().invalidate_server(
        server_id=server_id,
        lifecycle_state=lifecycle_state,
    )


def _find_guild_in_config(
    *,
    config: ServerApplicationConfig | None,
    guild_config_id: int,
) -> ServerApplicationGuild | None:
    if config is None:
        return None
    for guild in config.guilds:
        if guild.id == guild_config_id:
            return guild
    return None


def _require_reloaded_config(*, config: ServerApplicationConfig | None, server_id: int) -> ServerApplicationConfig:
    if config is None:
        raise NoResultFound(f"ServerApplicationConfig missing after mutation for server_id={server_id}")
    return config


async def handle_update_server_application_config(
    *,
    server_id: int,
    curr_time: datetime,
    landing_channel_id: int | UnsetType | None = UNSET,
) -> ServerApplicationConfig:
    """Validates and updates server-level guild applications settings, writing through the config cache."""
    params = UpdateServerApplicationConfigInput.model_validate(
        {
            "server_id": server_id,
            "curr_time": curr_time,
            "landing_channel_id": landing_channel_id,
        }
    )

    async def _write(session: AsyncSession) -> ServerApplicationConfig:
        # Lock order: server config advisory lock -> parent row FOR UPDATE.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        effective_landing = params.landing_channel_id
        if not isinstance(effective_landing, UnsetType) and existing is not None:
            _require_immutable_channel_transition(
                slot="landing_channel_id",
                current_channel_id=existing.landing_channel_id,
                requested_channel_id=effective_landing,
            )
            if effective_landing is not None:
                _require_no_landing_channel_collisions(
                    landing_channel_id=effective_landing,
                    guilds=existing.guilds,
                )
        return await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            landing_channel_id=effective_landing,
        )

    return await get_guild_applications_config_cache().save_through_cache(
        server_id=params.server_id,
        operation=_write,
        idempotent=True,
        operation_name="guild_applications.update_server_config",
    )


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

        # Phase 2: Ensure parent config row exists without modifying landing_channel_id.
        await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            landing_channel_id=UNSET,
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
        session.expire_all()
        reloaded = _require_reloaded_config(
            config=await executors.select_application_config(session=session, server_id=params.server_id),
            server_id=params.server_id,
        )
        created_guild = _find_guild_in_config(config=reloaded, guild_config_id=inserted_guild_id)
        if created_guild is None:
            raise NoResultFound(f"Registered guild '{inserted_guild_id}' missing after insert")
        return RegisterApplicationGuildResult(
            config=reloaded,
            guild=clone_server_application_guild(guild=created_guild),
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

    async def _write(session: AsyncSession) -> tuple[ServerApplicationConfig, ServerApplicationGuild] | None:
        # Phase 1: Lock server config and locate target guild.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing_config = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        target_guild = _find_guild_in_config(config=existing_config, guild_config_id=params.guild_config_id)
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
            slot: getattr(target_guild, slot) for slot in _STATEFUL_GUILD_CHANNEL_SLOTS
        }
        newly_set_channels: dict[str, int] = {}
        for slot, requested in requested_channels.items():
            if isinstance(requested, UnsetType):
                continue
            current_channel_id: int | None = getattr(target_guild, slot)
            _require_immutable_channel_transition(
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
            return existing_config, clone_server_application_guild(guild=target_guild)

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
            landing_channel_id=UNSET,
            load_guilds=False,
        )
        session.expire_all()
        reloaded = _require_reloaded_config(
            config=await executors.select_application_config(session=session, server_id=params.server_id),
            server_id=params.server_id,
        )
        reloaded_guild = _find_guild_in_config(config=reloaded, guild_config_id=params.guild_config_id)
        if reloaded_guild is None:
            raise NoResultFound(f"Guild config '{params.guild_config_id}' missing after update")
        return reloaded, clone_server_application_guild(guild=reloaded_guild)

    def _on_commit(
        result: tuple[ServerApplicationConfig, ServerApplicationGuild] | None,
        tx: ScopedConfigMutation,
    ) -> None:
        if result is not None:
            tx.set(result[0])

    outcome = await get_guild_applications_config_cache().run_transaction(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
        idempotent=True,
        operation_name="guild_applications.update_guild",
    )
    return None if outcome is None else outcome[1]


async def handle_update_application_guild_roles(
    *,
    server_id: int,
    guild_config_id: int,
    curr_time: datetime,
    accept_add_role_ids: Iterable[int] | UnsetType = UNSET,
    accept_remove_role_ids: Iterable[int] | UnsetType = UNSET,
    reject_add_role_ids: Iterable[int] | UnsetType = UNSET,
    reject_remove_role_ids: Iterable[int] | UnsetType = UNSET,
) -> ServerApplicationGuild | None:
    """Replaces one or more accept/reject role action lists while enforcing caps and disjointness."""
    params = UpdateApplicationGuildRolesInput.model_validate(
        {
            "server_id": server_id,
            "guild_config_id": guild_config_id,
            "curr_time": curr_time,
            "accept_add_role_ids": accept_add_role_ids,
            "accept_remove_role_ids": accept_remove_role_ids,
            "reject_add_role_ids": reject_add_role_ids,
            "reject_remove_role_ids": reject_remove_role_ids,
        }
    )

    action_updates: dict[GuildApplicationRoleAction, tuple[int, ...]] = {}
    action_fields: tuple[tuple[GuildApplicationRoleAction, tuple[int, ...] | UnsetType], ...] = (
        (GuildApplicationRoleAction.ACCEPT_ADD, params.accept_add_role_ids),
        (GuildApplicationRoleAction.ACCEPT_REMOVE, params.accept_remove_role_ids),
        (GuildApplicationRoleAction.REJECT_ADD, params.reject_add_role_ids),
        (GuildApplicationRoleAction.REJECT_REMOVE, params.reject_remove_role_ids),
    )
    for action_kind, role_ids in action_fields:
        if isinstance(role_ids, UnsetType):
            continue
        if len(role_ids) > GUILD_APPLICATIONS_MAX_ROLES_PER_ACTION:
            raise GuildApplicationRoleCapacityError(
                action_kind=action_kind,
                max_roles=GUILD_APPLICATIONS_MAX_ROLES_PER_ACTION,
                requested_count=len(role_ids),
            )
        action_updates[action_kind] = role_ids

    async def _write(session: AsyncSession) -> tuple[ServerApplicationConfig, ServerApplicationGuild] | None:
        # Phase 1: Lock server config and locate target guild.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing_config = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        target_guild = _find_guild_in_config(config=existing_config, guild_config_id=params.guild_config_id)
        if existing_config is None or target_guild is None:
            return None

        # Phase 2: Merge untouched buckets and enforce disjoint add/remove sets per outcome.
        effective_accept_add = action_updates.get(
            GuildApplicationRoleAction.ACCEPT_ADD,
            tuple(target_guild.accept_add_role_ids),
        )
        effective_accept_remove = action_updates.get(
            GuildApplicationRoleAction.ACCEPT_REMOVE,
            tuple(target_guild.accept_remove_role_ids),
        )
        effective_reject_add = action_updates.get(
            GuildApplicationRoleAction.REJECT_ADD,
            tuple(target_guild.reject_add_role_ids),
        )
        effective_reject_remove = action_updates.get(
            GuildApplicationRoleAction.REJECT_REMOVE,
            tuple(target_guild.reject_remove_role_ids),
        )
        _require_disjoint_outcome_roles(
            outcome="accept",
            add_role_ids=effective_accept_add,
            remove_role_ids=effective_accept_remove,
        )
        _require_disjoint_outcome_roles(
            outcome="reject",
            add_role_ids=effective_reject_add,
            remove_role_ids=effective_reject_remove,
        )

        if not action_updates:
            return existing_config, clone_server_application_guild(guild=target_guild)

        # Phase 3: Replace updated role buckets, touch parent timestamps, and reload full config.
        await mutation_executors.replace_application_guild_roles_rows(
            session=session,
            guild_config_id=params.guild_config_id,
            role_ids_by_action=action_updates,
            curr_time=params.curr_time,
        )
        await mutation_executors.update_application_guild_row(
            session=session,
            guild_config_id=params.guild_config_id,
            server_id=params.server_id,
            values={},
            curr_time=params.curr_time,
            reload=False,
        )
        await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            landing_channel_id=UNSET,
            load_guilds=False,
        )
        session.expire_all()
        reloaded = _require_reloaded_config(
            config=await executors.select_application_config(session=session, server_id=params.server_id),
            server_id=params.server_id,
        )
        reloaded_guild = _find_guild_in_config(config=reloaded, guild_config_id=params.guild_config_id)
        if reloaded_guild is None:
            raise NoResultFound(f"Guild config '{params.guild_config_id}' missing after role update")
        return reloaded, clone_server_application_guild(guild=reloaded_guild)

    def _on_commit(
        result: tuple[ServerApplicationConfig, ServerApplicationGuild] | None,
        tx: ScopedConfigMutation,
    ) -> None:
        if result is not None:
            tx.set(result[0])

    outcome = await get_guild_applications_config_cache().run_transaction(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
        idempotent=True,
        operation_name="guild_applications.update_guild_roles",
    )
    return None if outcome is None else outcome[1]


async def handle_replace_application_guild_questions(
    *,
    server_id: int,
    guild_config_id: int,
    prompts: Sequence[str],
    curr_time: datetime,
) -> ServerApplicationGuild | None:
    """Replaces a guild's ordered application prompts, bumping `questions_revision` only when changed."""
    params = ReplaceApplicationGuildQuestionsInput.model_validate(
        {
            "server_id": server_id,
            "guild_config_id": guild_config_id,
            "prompts": prompts,
            "curr_time": curr_time,
        }
    )
    if len(params.prompts) > GUILD_APPLICATIONS_MAX_QUESTIONS:
        raise GuildApplicationQuestionCapacityError(
            max_questions=GUILD_APPLICATIONS_MAX_QUESTIONS,
            requested_count=len(params.prompts),
        )

    async def _write(session: AsyncSession) -> tuple[ServerApplicationConfig, ServerApplicationGuild] | None:
        # Phase 1: Lock server config and locate target guild.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing_config = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        target_guild = _find_guild_in_config(config=existing_config, guild_config_id=params.guild_config_id)
        if existing_config is None or target_guild is None:
            return None

        # Phase 2: Skip rewrite and revision bump when prompts are unchanged.
        existing_prompts = tuple(question.prompt for question in target_guild.questions)
        if existing_prompts == params.prompts:
            return existing_config, clone_server_application_guild(guild=target_guild)

        # Phase 3: Replace questions, bump questions_revision, touch parent config, and reload.
        await mutation_executors.replace_application_guild_questions_rows(
            session=session,
            guild_config_id=params.guild_config_id,
            prompts=params.prompts,
            curr_time=params.curr_time,
        )
        await mutation_executors.update_application_guild_row(
            session=session,
            guild_config_id=params.guild_config_id,
            server_id=params.server_id,
            values={"questions_revision": target_guild.questions_revision + 1},
            curr_time=params.curr_time,
            reload=False,
        )
        await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            landing_channel_id=UNSET,
            load_guilds=False,
        )
        session.expire_all()
        reloaded = _require_reloaded_config(
            config=await executors.select_application_config(session=session, server_id=params.server_id),
            server_id=params.server_id,
        )
        reloaded_guild = _find_guild_in_config(config=reloaded, guild_config_id=params.guild_config_id)
        if reloaded_guild is None:
            raise NoResultFound(f"Guild config '{params.guild_config_id}' missing after question replace")
        return reloaded, clone_server_application_guild(guild=reloaded_guild)

    def _on_commit(
        result: tuple[ServerApplicationConfig, ServerApplicationGuild] | None,
        tx: ScopedConfigMutation,
    ) -> None:
        if result is not None:
            tx.set(result[0])

    outcome = await get_guild_applications_config_cache().run_transaction(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
        idempotent=True,
        operation_name="guild_applications.replace_guild_questions",
    )
    return None if outcome is None else outcome[1]


async def handle_remove_application_guild(
    *,
    server_id: int,
    guild_config_id: int,
    curr_time: datetime,
) -> RemoveApplicationGuildResult | None:
    """Atomically transitions active apps to `guild_removed`, deletes the guild config, and syncs caches."""
    params = RemoveApplicationGuildInput(
        server_id=server_id,
        guild_config_id=guild_config_id,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> RemoveApplicationGuildResult | None:
        # Lock hierarchy: server config advisory lock -> parent row -> per-guild advisory lock -> active rows.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing_config = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        target_guild = _find_guild_in_config(config=existing_config, guild_config_id=params.guild_config_id)
        if existing_config is None or target_guild is None:
            return None

        guild_key = GuildApplicationKey(
            world=target_guild.world,
            normalized_guild_name=target_guild.normalized_guild_name,
        )
        await mutation_executors.lock_guild_applications_for_update(
            session=session,
            server_id=params.server_id,
            world=guild_key.world,
            normalized_guild_name=guild_key.normalized_guild_name,
        )
        active_apps = await mutation_executors.select_active_guild_applications_for_update(
            session=session,
            server_id=params.server_id,
            world=guild_key.world,
            normalized_guild_name=guild_key.normalized_guild_name,
        )
        removed_guild_snapshot = clone_server_application_guild(guild=target_guild)
        # Transition and flush BEFORE deleting the guild row so ON DELETE SET NULL satisfies CHECK constraints.
        transitioned = await mutation_executors.transition_applications_to_guild_removed(
            session=session,
            applications=active_apps,
            archive_channel_by_guild_key={guild_key: target_guild.archive_channel_id},
            curr_time=params.curr_time,
        )
        await mutation_executors.delete_application_guild_row(
            session=session,
            server_id=params.server_id,
            guild_config_id=params.guild_config_id,
        )
        await mutation_executors.upsert_server_application_config_row(
            session=session,
            server_id=params.server_id,
            curr_time=params.curr_time,
            landing_channel_id=UNSET,
            load_guilds=False,
        )
        session.expire_all()
        reloaded = _require_reloaded_config(
            config=await executors.select_application_config(session=session, server_id=params.server_id),
            server_id=params.server_id,
        )
        return RemoveApplicationGuildResult(
            removed_guild=removed_guild_snapshot,
            updated_config=reloaded,
            transitioned_applications=transitioned,
        )

    def _on_commit(result: RemoveApplicationGuildResult | None, tx: ScopedConfigMutation) -> None:
        if result is None:
            return
        tx.set(result.updated_config)
        _evict_guild_removed_applications(
            server_id=params.server_id,
            transitioned_applications=result.transitioned_applications,
            lifecycle_state=tx.lifecycle_state,
        )

    # In-process lock order: index lock (server_id) -> config cache lock (server_id).
    async with get_guild_applications_index_lock().acquire(params.server_id):
        return await get_guild_applications_config_cache().run_transaction(
            server_id=params.server_id,
            operation=_write,
            on_commit=_on_commit,
            idempotent=False,
            operation_name="guild_applications.remove_guild",
            on_ambiguous_error=lambda lifecycle_state: _invalidate_server_indexes(
                server_id=params.server_id,
                lifecycle_state=lifecycle_state,
            ),
        )


async def handle_reset_server_application_config(
    *,
    server_id: int,
    curr_time: datetime,
) -> ResetServerApplicationConfigResult | None:
    """Atomically transitions all active server apps to `guild_removed`, deletes config, and syncs caches."""
    params = ResetServerApplicationConfigInput(
        server_id=server_id,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> ResetServerApplicationConfigResult | None:
        # Lock hierarchy: server config advisory lock -> parent row -> sorted per-guild advisory locks -> active rows.
        await mutation_executors.lock_application_config_for_update(session=session, server_id=params.server_id)
        existing_config = await executors.select_application_config(
            session=session,
            server_id=params.server_id,
            for_update=True,
        )
        if existing_config is None:
            return None

        archive_by_key: dict[GuildApplicationKey, int | None] = {}
        for guild in existing_config.guilds:
            key = GuildApplicationKey(world=guild.world, normalized_guild_name=guild.normalized_guild_name)
            archive_by_key[key] = guild.archive_channel_id

        for key in sorted(archive_by_key, key=lambda item: (item.world, item.normalized_guild_name)):
            await mutation_executors.lock_guild_applications_for_update(
                session=session,
                server_id=params.server_id,
                world=key.world,
                normalized_guild_name=key.normalized_guild_name,
            )

        active_apps = await mutation_executors.select_active_guild_applications_for_update(
            session=session,
            server_id=params.server_id,
        )
        # Snapshot before cascading DELETE so we avoid a redundant reload query inside the executor.
        removed_config_snapshot = clone_server_application_config(config=existing_config)
        # Transition and flush BEFORE cascading DELETE so ON DELETE SET NULL satisfies CHECK constraints.
        transitioned = await mutation_executors.transition_applications_to_guild_removed(
            session=session,
            applications=active_apps,
            archive_channel_by_guild_key=archive_by_key,
            curr_time=params.curr_time,
        )
        await mutation_executors.delete_server_application_config_row(
            session=session,
            server_id=params.server_id,
        )
        return ResetServerApplicationConfigResult(
            removed_config=removed_config_snapshot,
            transitioned_applications=transitioned,
        )

    def _on_commit(result: ResetServerApplicationConfigResult | None, tx: ScopedConfigMutation) -> None:
        if result is None:
            return
        tx.delete()
        _evict_guild_removed_applications(
            server_id=params.server_id,
            transitioned_applications=result.transitioned_applications,
            lifecycle_state=tx.lifecycle_state,
        )

    # In-process lock order: index lock (server_id) -> config cache lock (server_id).
    async with get_guild_applications_index_lock().acquire(params.server_id):
        return await get_guild_applications_config_cache().run_transaction(
            server_id=params.server_id,
            operation=_write,
            on_commit=_on_commit,
            idempotent=False,
            operation_name="guild_applications.reset_server_config",
            on_ambiguous_error=lambda lifecycle_state: _invalidate_server_indexes(
                server_id=params.server_id,
                lifecycle_state=lifecycle_state,
            ),
        )
