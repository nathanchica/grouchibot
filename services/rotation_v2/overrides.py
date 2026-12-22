"""Rotation v2 leader override services (currently stopped-state pre-start seeds)."""

from dataclasses import dataclass, replace
from datetime import datetime

from data.common.validators import validate_positive_snowflake
from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.errors import RotationSlotSeedConflictError
from data.rotation_v2.protocols import RotationUnitOfWork, RotationUnitOfWorkFactory
from data.rotation_v2.types import (
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import SetSlotSeedInput
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    SlotRef,
    TeamRef,
    build_get_rotation_input,
    ensure_leader_or_admin_in_uow,
    resolve_rotation_in_uow,
    resolve_slot_from_lists,
)
from services.rotation_v2.constants import DEFAULT_SEED_BLOCK_COUNT
from services.rotation_v2.eligibility import (
    ServerMembershipSnapshot,
    load_member_eligibility,
    validate_membership_server,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.grid import resolve_utc_now
from services.rotation_v2.policies import ensure_seed_block_count_within_limit


@dataclass(frozen=True, slots=True)
class SetSlotSeedResult:
    """Outcome of saving a pre-start seed on a stopped rotation slot."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    previous_seeded_user_id: int | None
    previous_seeded_block_count: int | None
    changed: bool


@dataclass(frozen=True, slots=True)
class ClearSlotSeedResult:
    """Outcome of clearing a pre-start seed on a stopped rotation slot."""

    rotation: RotationRecord
    team: RotationTeamRecord
    slot: RotationSlotRecord
    cleared: bool
    previous_seeded_user_id: int | None
    previous_seeded_block_count: int | None


async def _ensure_user_in_roster_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    rotation: RotationRecord,
    user_id: int,
    curr_time: datetime,
    action: str,
) -> None:
    """Checks targeted user membership without loading the full rotation roster."""
    memberships = await uow.roster.list_user_memberships(
        user_id=user_id,
        curr_time=curr_time,
        server_id=server_id,
    )
    if any(ref.rotation_id == rotation.id and ref.is_roster_member for ref in memberships):
        return
    raise RotationV2ServiceError.user_not_in_roster(
        user_id=user_id,
        alias=rotation.alias,
        action=action,
    )


async def set_slot_seed(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    user_id: int,
    block_count: int = DEFAULT_SEED_BLOCK_COUNT,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    membership: ServerMembershipSnapshot | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    use_cache: bool = True,
) -> SetSlotSeedResult:
    """Saves a pre-start seed on a stopped rotation slot after roster and eligibility checks."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_positive_snowflake(value=user_id, field_name="user_id")
    validate_membership_server(server_id=server_id, membership=membership)
    validated_blocks = ensure_seed_block_count_within_limit(block_count=block_count)

    # Phase 1: Authorize caller and validate stopped state, roster membership, and slot before
    # querying user eligibility so unauthorized callers cannot probe another user's status.
    async def _precheck(uow: RotationUnitOfWork) -> None:
        now = resolve_utc_now(curr_time=now_utc)
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="slot_assign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=loaded,
            actor=actor,
            action="slot_assign",
        )
        if loaded.status is not RotationStatus.STOPPED:
            raise RotationV2ServiceError.seed_requires_stopped(alias=loaded.alias, action="slot_assign")
        await _ensure_user_in_roster_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=loaded,
            user_id=user_id,
            curr_time=now,
            action="slot_assign",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=loaded.id)
        _, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=loaded.alias,
        )
        # Fail fast when the user is already seeded on another slot before running eligibility queries.
        teams_by_id = {item.id: item for item in teams}
        conflicting = next(
            (other for other in slots if other.id != target_slot.id and other.seeded_user_id == user_id),
            None,
        )
        if conflicting is not None:
            conflict_team = teams_by_id.get(conflicting.team_id)
            raise RotationV2ServiceError.seed_conflict(
                user_id=user_id,
                slot_id=conflicting.id,
                slot_name=conflicting.name,
                team_name=conflict_team.name if conflict_team is not None else None,
                alias=loaded.alias,
            )

    await run_uow_with_retry(
        _precheck,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.set_slot_seed.precheck",
    )

    # Phase 2: Check player eligibility outside any DB lock.
    eligibility_now = resolve_utc_now(curr_time=now_utc)
    eligibility_map = await load_member_eligibility(
        server_id=server_id,
        user_ids=(user_id,),
        now_utc=eligibility_now,
        membership=membership,
        use_cache=use_cache,
    )
    user_eligibility = eligibility_map.get(user_id)
    if user_eligibility is None or not user_eligibility.is_eligible:
        raise RotationV2ServiceError.member_ineligible(
            user_id=user_id,
            eligibility_failures=user_eligibility.failures if user_eligibility is not None else (),
        )

    # Phase 3: Re-verify under FOR UPDATE lock and persist the seed.
    async def _write(uow: RotationUnitOfWork) -> SetSlotSeedResult:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="slot_assign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="slot_assign",
        )
        if locked.status is not RotationStatus.STOPPED:
            raise RotationV2ServiceError.seed_requires_stopped(alias=locked.alias, action="slot_assign")
        await _ensure_user_in_roster_in_uow(
            uow=uow,
            server_id=server_id,
            rotation=locked,
            user_id=user_id,
            curr_time=now,
            action="slot_assign",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=locked.alias,
        )
        if target_slot.seeded_user_id == user_id and target_slot.seeded_block_count == validated_blocks:
            return SetSlotSeedResult(
                rotation=locked,
                team=target_team,
                slot=target_slot,
                previous_seeded_user_id=target_slot.seeded_user_id,
                previous_seeded_block_count=target_slot.seeded_block_count,
                changed=False,
            )
        try:
            updated_slot = await uow.structure.set_slot_seed(
                SetSlotSeedInput(
                    rotation_id=locked.id,
                    server_id=server_id,
                    slot_id=target_slot.id,
                    user_id=user_id,
                    block_count=validated_blocks,
                    curr_time=now,
                )
            )
        except RotationSlotSeedConflictError as err:
            raise RotationV2ServiceError.seed_conflict(
                user_id=err.user_id,
                slot_id=err.existing_slot_id,
                slot_name=err.existing_slot_name,
                team_name=err.existing_team_name,
                alias=locked.alias,
            ) from err

        await uow.commit()
        return SetSlotSeedResult(
            rotation=locked,
            team=target_team,
            slot=updated_slot,
            previous_seeded_user_id=target_slot.seeded_user_id,
            previous_seeded_block_count=target_slot.seeded_block_count,
            changed=True,
        )

    return await run_uow_with_retry(
        _write,
        uow_factory=uow_factory,
        operation_name="rotation_v2.set_slot_seed",
    )


async def clear_slot_seed(
    *,
    server_id: int,
    actor: RotationActor,
    rotation: RotationRef,
    slot: SlotRef | str,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> ClearSlotSeedResult:
    """Clears a pre-start seed from a stopped rotation slot if one is set."""
    build_get_rotation_input(server_id=server_id, ref=rotation)

    async def _operation(uow: RotationUnitOfWork) -> ClearSlotSeedResult:
        now = resolve_utc_now(curr_time=now_utc)
        locked = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=True,
            action="slot_unassign",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=locked,
            actor=actor,
            action="slot_unassign",
        )
        if locked.status is not RotationStatus.STOPPED:
            raise RotationV2ServiceError.seed_requires_stopped(alias=locked.alias, action="slot_unassign")
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=locked.id)
        slots = await uow.structure.list_slots(server_id=server_id, rotation_id=locked.id)
        target_team, target_slot = resolve_slot_from_lists(
            teams=teams,
            slots=slots,
            slot=slot,
            team=team,
            alias=locked.alias,
        )
        if target_slot.seeded_user_id is None:
            return ClearSlotSeedResult(
                rotation=locked,
                team=target_team,
                slot=target_slot,
                cleared=False,
                previous_seeded_user_id=None,
                previous_seeded_block_count=None,
            )

        cleared = await uow.structure.clear_slot_seed(
            server_id=server_id,
            rotation_id=locked.id,
            slot_id=target_slot.id,
            curr_time=now,
        )
        updated_slot = (
            replace(
                target_slot,
                seeded_user_id=None,
                seeded_block_count=None,
                updated_at=now,
            )
            if cleared
            else target_slot
        )
        if cleared:
            await uow.commit()
        return ClearSlotSeedResult(
            rotation=locked,
            team=target_team,
            slot=updated_slot,
            cleared=cleared,
            previous_seeded_user_id=target_slot.seeded_user_id,
            previous_seeded_block_count=target_slot.seeded_block_count,
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        operation_name="rotation_v2.clear_slot_seed",
    )
