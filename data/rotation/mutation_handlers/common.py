from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.client import ClientCacheScope
from data.common.errors import (
    DuplicateRecordError,
    PartyChannelAlreadyAssignedError,
    RotationShiftConflictError,
    RotationStatusConflictError,
    get_pg_constraint_name,
    is_exclusion_violation,
    is_unique_violation,
)
from data.common.retry import run_transaction
from data.common.types import UNSET, UnsetType
from data.rotation.cache import run_rotation_channel_mutation
from data.rotation.constants import RotationStatus
from data.rotation.executors import common as common_executors
from data.rotation.executors import rotations as rotation_executors
from data.rotation.models import Rotation, RotationSlot, RotationTeam


@dataclass(frozen=True, slots=True)
class LockedRotationContext:
    """Holds the locked `Rotation` row and active session for a single transaction."""

    session: AsyncSession
    curr_time: datetime
    rotation: Rotation


def translate_rotation_unique_error(
    *,
    err: IntegrityError,
    server_id: int,
    alias: str | UnsetType = UNSET,
    role_id: int | UnsetType | None = UNSET,
    channel_id: int | UnsetType | None = UNSET,
) -> DuplicateRecordError | None:
    """Translates PostgreSQL unique constraint violations on `parties` into domain errors."""
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_id_alias"):
        alias_label = "" if isinstance(alias, UnsetType) else alias
        return DuplicateRecordError(f"Rotation alias '{alias_label}' already exists in server '{server_id}'")
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_role_id"):
        role_label = "" if isinstance(role_id, UnsetType) else role_id
        return DuplicateRecordError(f"Rotation role_id '{role_label}' is already assigned in server '{server_id}'")
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_channel_id"):
        if isinstance(channel_id, int) and not isinstance(channel_id, bool):
            # uq_parties_server_channel_id spans both standard parties and rotations,
            # so the winning owner's kind is unknown when a concurrent insert/update races.
            return PartyChannelAlreadyAssignedError(
                channel_id=channel_id,
                owner_alias=None,
                owner_party_kind=None,
            )
        return DuplicateRecordError(f"Channel is already assigned in server '{server_id}'")
    if is_unique_violation(exc=err):
        return DuplicateRecordError("Duplicate rotation record")
    return None


def translate_team_unique_error(
    *,
    err: IntegrityError,
    rotation_id: UUID,
    name: str,
) -> DuplicateRecordError | None:
    """Translates PostgreSQL unique violations on `rotation_teams` into `DuplicateRecordError`."""
    if is_unique_violation(exc=err, constraint_name="uq_rotation_teams_rotation_name"):
        return DuplicateRecordError(f"Rotation team '{name}' already exists in rotation '{rotation_id}'")
    if is_unique_violation(exc=err):
        return DuplicateRecordError(f"Duplicate rotation team '{name}'")
    return None


def translate_slot_unique_error(
    *,
    err: IntegrityError,
    team_id: UUID,
    name: str,
) -> DuplicateRecordError | None:
    """Translates PostgreSQL unique violations on `rotation_slots` into `DuplicateRecordError`."""
    if is_unique_violation(exc=err, constraint_name="uq_rotation_slots_team_name"):
        return DuplicateRecordError(f"Rotation slot '{name}' already exists in team '{team_id}'")
    if is_unique_violation(exc=err):
        return DuplicateRecordError(f"Duplicate rotation slot '{name}'")
    return None


def translate_shift_exclusion_error(*, err: IntegrityError) -> RotationShiftConflictError | None:
    """Translates PostgreSQL `23P01` exclusion violations on `rotation_shifts` into `RotationShiftConflictError`."""
    if not is_exclusion_violation(exc=err):
        return None
    return RotationShiftConflictError(constraint_name=get_pg_constraint_name(exc=err))


@contextmanager
def guard_shift_exclusion_errors() -> Iterator[None]:
    """Translates PostgreSQL `23P01` shift exclusion violations into `RotationShiftConflictError`."""
    try:
        yield
    except IntegrityError as err:
        translated = translate_shift_exclusion_error(err=err)
        if translated is not None:
            raise translated from err
        raise


def require_rotation_status(*, rotation: Rotation, expected_status: RotationStatus) -> None:
    """Raises `RotationStatusConflictError` when `rotation.status` does not match `expected_status`."""
    if rotation.status is not expected_status:
        raise RotationStatusConflictError(
            current_status=rotation.status,
            expected_status=expected_status,
        )


def find_team_by_id(*, rotation: Rotation, team_id: UUID) -> RotationTeam | None:
    """Finds a `RotationTeam` inside `rotation.teams` by UUID."""
    for team in rotation.teams:
        if team.id == team_id:
            return team
    return None


def find_slot_by_id(*, rotation: Rotation, slot_id: UUID) -> tuple[RotationTeam, RotationSlot] | None:
    """Finds `(team, slot)` inside `rotation.teams` by `slot_id`."""
    for team in rotation.teams:
        for slot in team.slots:
            if slot.id == slot_id:
                return team, slot
    return None


async def run_locked_rotation_tx[T](
    *,
    rotation_id: UUID,
    server_id: int,
    curr_time: datetime,
    operation: Callable[[LockedRotationContext], Awaitable[T]],
    channel_cache_on_commit: Callable[[T | None, ClientCacheScope], None] | None = None,
) -> T | None:
    """Locks the rotation row for update and runs `operation`, optionally syncing the channel cache."""

    async def _write(session: AsyncSession) -> T | None:
        locked = await common_executors.lock_rotation_for_update(
            session=session,
            rotation_id=rotation_id,
            server_id=server_id,
        )
        if locked is None:
            return None

        ctx = LockedRotationContext(
            session=session,
            curr_time=curr_time,
            rotation=locked,
        )
        return await operation(ctx)

    op_qualname = getattr(operation, "__qualname__", "").split(".<locals>.", maxsplit=1)[0]
    op_name = f"{operation.__module__}.{op_qualname}" if op_qualname else None
    if channel_cache_on_commit is not None:
        return await run_rotation_channel_mutation(
            server_id=server_id,
            operation=_write,
            on_commit=channel_cache_on_commit,
            operation_name=op_name,
        )
    return await run_transaction(_write, operation_name=op_name)


async def reload_rotation_after_write(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID,
) -> Rotation:
    """Expires the session identity map and reloads `Rotation` with all relationships after a write."""
    session.expire_all()
    reloaded = await rotation_executors.select_rotation(
        session=session,
        server_id=server_id,
        rotation_id=rotation_id,
    )
    if reloaded is None:
        raise NoResultFound(f"Rotation missing after write for rotation_id={rotation_id}, server_id={server_id}")
    return reloaded


async def touch_and_reload_rotation(
    *,
    session: AsyncSession,
    server_id: int,
    rotation_id: UUID,
    curr_time: datetime,
    touch_party: bool = True,
    clear_sticky_message_id: bool = False,
) -> Rotation:
    """Updates rotation (and optionally party) `updated_at` timestamps and reloads the full rotation graph."""
    await common_executors.touch_rotation_updated_at(
        session=session,
        rotation_id=rotation_id,
        curr_time=curr_time,
        touch_party=touch_party,
        clear_sticky_message_id=clear_sticky_message_id,
    )
    return await reload_rotation_after_write(
        session=session,
        server_id=server_id,
        rotation_id=rotation_id,
    )
