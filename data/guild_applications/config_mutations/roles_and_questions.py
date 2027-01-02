"""Role-action and question-list mutation handlers for guild applications guild configs."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.config import (
    ScopedConfigMutation,
    clone_server_application_guild,
    get_guild_applications_config_cache,
)
from data.guild_applications.config_mutations.common import (
    ReloadedGuildConfig,
    find_guild_in_config,
    reload_config_and_guild,
)
from data.guild_applications.errors import (
    GuildApplicationQuestionCapacityError,
    GuildApplicationRoleCapacityError,
    GuildApplicationRoleOverlapError,
    GuildApplicationWaitlistRoleConflictError,
)
from data.guild_applications.models import ServerApplicationGuild
from data.guild_applications.mutation_validators import (
    ReplaceApplicationGuildQuestionsInput,
    UpdateApplicationGuildRolesInput,
)
from domain.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_QUESTIONS,
    GUILD_APPLICATIONS_MAX_ROLES_PER_ACTION,
    GuildApplicationRoleAction,
)
from utils.types import UNSET, UnsetType


def _require_no_guild_waitlist_role_conflict(
    *,
    waitlist_role_id: int,
    guild_config_id: int,
    role_ids_by_action: Mapping[GuildApplicationRoleAction, Sequence[int]],
) -> None:
    for action_kind, role_ids in role_ids_by_action.items():
        if waitlist_role_id in role_ids:
            raise GuildApplicationWaitlistRoleConflictError(
                role_id=waitlist_role_id,
                conflicting_guild_config_id=guild_config_id,
                conflicting_action_kind=action_kind,
            )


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
        if existing_config.waitlist_role_id is not None:
            _require_no_guild_waitlist_role_conflict(
                waitlist_role_id=existing_config.waitlist_role_id,
                guild_config_id=target_guild.id,
                role_ids_by_action={
                    GuildApplicationRoleAction.ACCEPT_ADD: effective_accept_add,
                    GuildApplicationRoleAction.ACCEPT_REMOVE: effective_accept_remove,
                    GuildApplicationRoleAction.REJECT_ADD: effective_reject_add,
                    GuildApplicationRoleAction.REJECT_REMOVE: effective_reject_remove,
                },
            )

        if not action_updates:
            return ReloadedGuildConfig(
                config=existing_config,
                guild=clone_server_application_guild(guild=target_guild),
            )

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
            load_guilds=False,
        )
        return await reload_config_and_guild(
            session=session,
            server_id=params.server_id,
            guild_config_id=params.guild_config_id,
            missing_guild_message=f"Guild config '{params.guild_config_id}' missing after role update",
        )

    def _on_commit(result: ReloadedGuildConfig | None, tx: ScopedConfigMutation) -> None:
        if result is not None:
            tx.set(result.config)

    outcome = await get_guild_applications_config_cache().run_transaction(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
        idempotent=True,
        operation_name="guild_applications.update_guild_roles",
    )
    return None if outcome is None else outcome.guild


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

        # Phase 2: Skip rewrite and revision bump when prompts are unchanged.
        existing_prompts = tuple(question.prompt for question in target_guild.questions)
        if existing_prompts == params.prompts:
            return ReloadedGuildConfig(
                config=existing_config,
                guild=clone_server_application_guild(guild=target_guild),
            )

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
            load_guilds=False,
        )
        return await reload_config_and_guild(
            session=session,
            server_id=params.server_id,
            guild_config_id=params.guild_config_id,
            missing_guild_message=f"Guild config '{params.guild_config_id}' missing after question replace",
        )

    def _on_commit(result: ReloadedGuildConfig | None, tx: ScopedConfigMutation) -> None:
        if result is not None:
            tx.set(result.config)

    outcome = await get_guild_applications_config_cache().run_transaction(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
        idempotent=True,
        operation_name="guild_applications.replace_guild_questions",
    )
    return None if outcome is None else outcome.guild
