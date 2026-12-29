"""Discord role lifecycle helpers and view callback adapters for rotation v2."""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from uuid import UUID

import discord

from data.rotation_v2.protocols import RotationUnitOfWorkFactory
from data.rotation_v2.types import RotationRecord
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import GetRotationInput
from data.server_config.queries import get_server_config
from services.party.roles import (
    assign_party_role_to_members,
    create_party_role,
    delete_party_role,
    rename_party_role,
    unassign_party_role_from_members,
)
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.constants import ROTATION_ROLE_NAME_PREFIX
from services.rotation_v2.members import AddMembersResult, JoinRotationResult
from services.rotation_v2.rotations import (
    CreateRotationResult,
    DeleteRotationResult,
    EditRotationResult,
    set_rotation_role_id,
)
from utils.lock import KeyedAsyncLock

logger = logging.getLogger(__name__)
_role_meta_locks: KeyedAsyncLock[tuple[int, UUID]] = KeyedAsyncLock()


async def _load_divider_role_id(*, server_id: int) -> int | None:
    """Reads the server's optional party divider role ID without failing role creation on errors."""
    try:
        config = await get_server_config(server_id=server_id, use_cache=True)
    except Exception:
        logger.debug("Could not load server config divider role for server %s", server_id, exc_info=True)
        return None
    return config.party_divider_role_id


async def _load_current_rotation(
    *,
    server_id: int,
    rotation_id: UUID,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationRecord | None:
    """Reloads the latest persisted rotation record so role syncs never apply stale aliases."""
    return await run_uow_with_retry(
        lambda uow: uow.rotations.get(GetRotationInput(server_id=server_id, rotation_id=rotation_id)),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.roles.load_current_rotation",
    )


def clear_rotation_role_meta_locks() -> None:
    """Resets the per-rotation role metadata lock registry (used by test teardown)."""
    global _role_meta_locks
    _role_meta_locks = KeyedAsyncLock()


async def setup_created_rotation_role(
    *,
    guild: discord.Guild | None,
    result: CreateRotationResult,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> tuple[PartyRoleWarningCode, ...]:
    """Creates a non-mentionable `Rotation-<alias>` role and saves its ID on the new rotation."""
    if guild is None:
        return ()

    # Serialize role setup with concurrent renames and deletes for the same rotation.
    async with _role_meta_locks.acquire((result.rotation.server_id, result.rotation.id)):
        divider_role_id = await _load_divider_role_id(server_id=result.rotation.server_id)
        create_res = await create_party_role(
            guild=guild,
            alias=result.rotation.alias,
            divider_role_id=divider_role_id,
            role_prefix=ROTATION_ROLE_NAME_PREFIX,
            mentionable=False,
            reason=f"Created rotation '{result.rotation.alias}'",
        )
        if create_res.role_id is None:
            return create_res.warnings

        # Persist the role ID immediately; roll back the Discord role if the rotation disappeared or the write failed.
        try:
            persisted = await set_rotation_role_id(
                server_id=result.rotation.server_id,
                rotation_id=result.rotation.id,
                role_id=create_res.role_id,
                uow_factory=uow_factory,
            )
        except Exception:
            logger.warning(
                "Failed to persist role %s for rotation %s in server %s; cleaning up orphan role",
                create_res.role_id,
                result.rotation.id,
                result.rotation.server_id,
                exc_info=True,
            )
            await delete_party_role(
                guild=guild,
                role_id=create_res.role_id,
                role=create_res.role,
                reason=f"Rollback orphan role for rotation '{result.rotation.alias}'",
            )
            return (*create_res.warnings, "role_create_failed")

        # If an alias edit committed while this role was being created, sync the role name before releasing the lock.
        if persisted.alias != result.rotation.alias:
            rename_warnings = await rename_party_role(
                guild=guild,
                role_id=create_res.role_id,
                new_alias=persisted.alias,
                role_prefix=ROTATION_ROLE_NAME_PREFIX,
                mentionable=False,
                reason=f"Rotation alias updated to '{persisted.alias}'",
            )
            return tuple(dict.fromkeys((*create_res.warnings, *rename_warnings)))

        return create_res.warnings


async def sync_edited_rotation_role(
    *,
    guild: discord.Guild | None,
    result: EditRotationResult,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> tuple[PartyRoleWarningCode, ...]:
    """Renames the rotation's Discord role to the latest persisted alias under a per-rotation lock."""
    # Do not skip when result.rotation.role_id is None because role creation may commit before we acquire the lock.
    if guild is None or not result.alias_changed:
        return ()

    async with _role_meta_locks.acquire((result.rotation.server_id, result.rotation.id)):
        try:
            current = await _load_current_rotation(
                server_id=result.rotation.server_id,
                rotation_id=result.rotation.id,
                uow_factory=uow_factory,
            )
        except Exception:
            logger.warning(
                "Failed to reload rotation %s in server %s before role rename",
                result.rotation.id,
                result.rotation.server_id,
                exc_info=True,
            )
            return ("role_rename_failed",)
        if current is None or current.role_id is None:
            return ()
        return await rename_party_role(
            guild=guild,
            role_id=current.role_id,
            new_alias=current.alias,
            role_prefix=ROTATION_ROLE_NAME_PREFIX,
            mentionable=False,
            reason=f"Rotation alias updated to '{current.alias}'",
        )


async def cleanup_deleted_rotation_role(
    *,
    guild: discord.Guild | None,
    result: DeleteRotationResult,
) -> tuple[PartyRoleWarningCode, ...]:
    """Deletes the Discord role owned by a deleted rotation under the per-rotation lock."""
    if guild is None or result.rotation.role_id is None:
        return ()
    async with _role_meta_locks.acquire((result.rotation.server_id, result.rotation.id)):
        return await delete_party_role(
            guild=guild,
            role_id=result.rotation.role_id,
            reason=f"Rotation '{result.rotation.alias}' deleted",
        )


async def assign_rotation_role_for_users(
    *,
    guild: discord.Guild | None,
    role_id: int | None,
    alias: str,
    user_ids: Sequence[int],
    members_by_id: Mapping[int, discord.Member] | None = None,
) -> tuple[PartyRoleWarningCode, ...]:
    """Assigns a rotation's Discord role to one or more roster members."""
    if guild is None or role_id is None or not user_ids:
        return ()
    return await assign_party_role_to_members(
        guild=guild,
        role_id=role_id,
        user_ids=user_ids,
        members_by_id=members_by_id,
        reason=f"Joined or added to rotation '{alias}'",
    )


async def unassign_rotation_role_for_users(
    *,
    guild: discord.Guild | None,
    role_id: int | None,
    alias: str,
    user_ids: Sequence[int],
    members_by_id: Mapping[int, discord.Member] | None = None,
) -> tuple[PartyRoleWarningCode, ...]:
    """Removes a rotation's Discord role from one or more users."""
    if guild is None or role_id is None or not user_ids:
        return ()
    return await unassign_party_role_from_members(
        guild=guild,
        role_id=role_id,
        user_ids=user_ids,
        members_by_id=members_by_id,
        reason=f"Left or removed from rotation '{alias}'",
    )


def make_on_created_role_setup(
    *,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> Callable[[discord.Interaction, CreateRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]]:
    """Builds a modal callback that creates and persists a rotation's Discord role."""

    async def _callback(
        interaction: discord.Interaction,
        result: CreateRotationResult,
    ) -> Sequence[PartyRoleWarningCode]:
        return await setup_created_rotation_role(
            guild=interaction.guild,
            result=result,
            uow_factory=uow_factory,
        )

    return _callback


def make_on_edited_role_sync(
    *,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> Callable[[discord.Interaction, EditRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]]:
    """Builds a modal/launcher callback that renames a rotation's Discord role after alias edits."""

    async def _callback(
        interaction: discord.Interaction,
        result: EditRotationResult,
    ) -> Sequence[PartyRoleWarningCode]:
        return await sync_edited_rotation_role(
            guild=interaction.guild,
            result=result,
            uow_factory=uow_factory,
        )

    return _callback


def make_on_deleted_role_cleanup() -> Callable[
    [discord.Interaction, DeleteRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]
]:
    """Builds a delete-confirmation callback that removes a deleted rotation's Discord role."""

    async def _callback(
        interaction: discord.Interaction,
        result: DeleteRotationResult,
    ) -> Sequence[PartyRoleWarningCode]:
        return await cleanup_deleted_rotation_role(guild=interaction.guild, result=result)

    return _callback


def make_on_members_added_role_sync() -> Callable[
    [discord.Interaction, AddMembersResult], Awaitable[Sequence[PartyRoleWarningCode]]
]:
    """Builds a modal callback that assigns a rotation's Discord role to newly added members."""

    async def _callback(
        interaction: discord.Interaction,
        result: AddMembersResult,
    ) -> Sequence[PartyRoleWarningCode]:
        if not result.added_user_ids:
            return ()
        return await assign_rotation_role_for_users(
            guild=interaction.guild,
            role_id=result.rotation.role_id,
            alias=result.rotation.alias,
            user_ids=result.added_user_ids,
        )

    return _callback


def make_on_member_joined_role_sync() -> Callable[
    [discord.Interaction, JoinRotationResult], Awaitable[Sequence[PartyRoleWarningCode]]
]:
    """Builds a view callback that assigns a rotation's Discord role after self-joining."""

    async def _callback(
        interaction: discord.Interaction,
        result: JoinRotationResult,
    ) -> Sequence[PartyRoleWarningCode]:
        members_by_id = (
            {interaction.user.id: interaction.user} if isinstance(interaction.user, discord.Member) else None
        )
        return await assign_rotation_role_for_users(
            guild=interaction.guild,
            role_id=result.rotation.role_id,
            alias=result.rotation.alias,
            user_ids=(result.user_id,),
            members_by_id=members_by_id,
        )

    return _callback
