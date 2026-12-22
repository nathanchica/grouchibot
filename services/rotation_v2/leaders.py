"""Rotation v2 leader management services (promote and demote)."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import RotationRecord
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import RosterUsersInput
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    build_get_rotation_input,
    ensure_leader_or_admin_in_uow,
    resolve_rotation_in_uow,
    validate_unique_user_ids,
)
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.policies import ensure_leader_capacity


@dataclass(frozen=True, slots=True)
class PromoteLeadersResult:
    """Outcome of promoting one or more users to rotation leader."""

    rotation: RotationRecord
    promoted_user_ids: tuple[int, ...]
    skipped_leader_ids: tuple[int, ...]
    leader_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class DemoteLeadersResult:
    """Outcome of demoting one or more rotation leaders."""

    rotation: RotationRecord
    demoted_user_ids: tuple[int, ...]
    skipped_non_leader_ids: tuple[int, ...]
    remaining_leader_ids: tuple[int, ...]
    became_leaderless: bool


async def promote_leaders(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    user_ids: Sequence[int],
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> PromoteLeadersResult:
    """Promotes users to rotation leader without requiring roster membership."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    deduped_ids = validate_unique_user_ids(user_ids=user_ids, field_name="user_ids", min_length=1)

    async def _operation(uow: RotationUnitOfWork) -> PromoteLeadersResult:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="promote",
        )
        # Reuse the leader snapshot fetched during authorization when the caller is not a server admin.
        existing_leaders = await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="promote",
        )
        if existing_leaders is None:
            existing_leaders = await uow.roster.list_leaders(rotation_id=locked.id)
        existing_ids = {leader.user_id for leader in existing_leaders}
        new_ids = tuple(uid for uid in deduped_ids if uid not in existing_ids)
        skipped_ids = tuple(uid for uid in deduped_ids if uid in existing_ids)

        # Check capacity only against genuinely new leaders so re-promoting an existing leader at cap skips cleanly.
        ensure_leader_capacity(
            current_count=len(existing_leaders),
            added_count=len(new_ids),
            alias=locked.alias,
        )

        if not new_ids:
            return PromoteLeadersResult(
                rotation=locked,
                promoted_user_ids=(),
                skipped_leader_ids=skipped_ids,
                leader_ids=tuple(leader.user_id for leader in existing_leaders),
            )

        batch = await uow.roster.add_leaders(
            RosterUsersInput(
                rotation_id=locked.id,
                server_id=server_id,
                user_ids=new_ids,
                curr_time=now,
            )
        )
        updated_leaders = await uow.roster.list_leaders(rotation_id=locked.id)
        await uow.commit()
        return PromoteLeadersResult(
            rotation=locked,
            promoted_user_ids=batch.changed_user_ids,
            skipped_leader_ids=(*skipped_ids, *batch.skipped_user_ids),
            leader_ids=tuple(leader.user_id for leader in updated_leaders),
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        operation_name="rotation_v2.promote_leaders",
    )


async def demote_leaders(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    user_ids: Sequence[int],
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> DemoteLeadersResult:
    """Removes leader status from one or more users (leaderless rotations are allowed)."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    deduped_ids = validate_unique_user_ids(user_ids=user_ids, field_name="user_ids", min_length=1)

    async def _operation(uow: RotationUnitOfWork) -> DemoteLeadersResult:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="demote",
        )
        # Reuse the leader snapshot fetched during authorization when the caller is not a server admin.
        existing_leaders = await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="demote",
        )
        if existing_leaders is not None:
            existing_ids = {leader.user_id for leader in existing_leaders}
            if not any(uid in existing_ids for uid in deduped_ids):
                return DemoteLeadersResult(
                    rotation=locked,
                    demoted_user_ids=(),
                    skipped_non_leader_ids=deduped_ids,
                    remaining_leader_ids=tuple(leader.user_id for leader in existing_leaders),
                    became_leaderless=False,
                )
        batch = await uow.roster.remove_leaders(
            RosterUsersInput(
                rotation_id=locked.id,
                server_id=server_id,
                user_ids=deduped_ids,
                curr_time=now,
            )
        )
        remaining_leaders = await uow.roster.list_leaders(rotation_id=locked.id)
        if batch.changed_user_ids:
            await uow.commit()
        became_leaderless = bool(batch.changed_user_ids) and not remaining_leaders
        return DemoteLeadersResult(
            rotation=locked,
            demoted_user_ids=batch.changed_user_ids,
            skipped_non_leader_ids=batch.skipped_user_ids,
            remaining_leader_ids=tuple(leader.user_id for leader in remaining_leaders),
            became_leaderless=became_leaderless,
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        operation_name="rotation_v2.demote_leaders",
    )
