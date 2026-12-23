"""Shared Discord-free refs, validation, lookup, and authorization helpers for rotation v2 services."""

import logging
import re
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, NoReturn, Self
from uuid import UUID

from data.common.validators import normalize_single_line, validate_positive_snowflake
from data.rotation_v2.cache import get_rotation_channel_cache
from data.rotation_v2.constants import (
    ROTATION_ALIAS_MAX_LENGTH,
    ROTATION_ALIAS_PATTERN,
    ROTATION_DESCRIPTION_MAX_LENGTH,
    ROTATION_NAME_MAX_LENGTH,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
    RotationAccess,
)
from data.rotation_v2.protocols import (
    RotationChannelCacheProtocol,
    RotationUnitOfWork,
    RotationUnitOfWorkFactory,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    RotationLeaderRecord,
    RotationRecord,
    RotationSlotRecord,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry_outcome
from data.rotation_v2.validators import GetRotationInput
from services.rotation_v2.effects import (
    EffectDispatchResult,
    NonChannelPostCommitEffect,
    RotationEffectDispatcher,
    StickyBoardEffect,
)
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.policies import ensure_alias_not_reserved
from services.rotation_v2.sticky import get_sticky_board_store
from utils.validation import is_enum_member

logger = logging.getLogger(__name__)
_ROTATION_ALIAS_RE: Final[re.Pattern[str]] = re.compile(ROTATION_ALIAS_PATTERN)


@dataclass(frozen=True, slots=True)
class RotationActor:
    """Discord-free identity and server-admin privilege flag for a service caller."""

    user_id: int
    is_server_admin: bool = False

    def __post_init__(self) -> None:
        """Validates the caller's Discord snowflake ID."""
        validate_positive_snowflake(value=self.user_id, field_name="user_id")


@dataclass(frozen=True, slots=True)
class RotationRef:
    """Reference identifying one rotation by UUID, alias, or bound channel ID."""

    rotation_id: UUID | None = None
    alias: str | None = None
    channel_id: int | None = None

    def __post_init__(self) -> None:
        """Requires exactly one selector and validates channel snowflake IDs."""
        provided = sum(value is not None for value in (self.rotation_id, self.alias, self.channel_id))
        if provided != 1:
            raise ValueError("RotationRef requires exactly one of rotation_id, alias, or channel_id")
        if self.channel_id is not None:
            validate_positive_snowflake(value=self.channel_id, field_name="channel_id")

    @classmethod
    def by_id(cls, rotation_id: UUID) -> Self:
        """Builds a `RotationRef` targeting a rotation UUID."""
        return cls(rotation_id=rotation_id)

    @classmethod
    def by_alias(cls, alias: str) -> Self:
        """Builds a `RotationRef` targeting a rotation alias."""
        return cls(alias=alias)

    @classmethod
    def by_channel(cls, channel_id: int) -> Self:
        """Builds a `RotationRef` targeting a bound Discord channel or thread ID."""
        return cls(channel_id=channel_id)


@dataclass(frozen=True, slots=True)
class TeamRef:
    """Reference identifying one team inside a rotation by UUID or name."""

    team_id: UUID | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        """Requires exactly one team selector."""
        provided = sum(value is not None for value in (self.team_id, self.name))
        if provided != 1:
            raise ValueError("TeamRef requires exactly one of team_id or name")

    @classmethod
    def by_id(cls, team_id: UUID) -> Self:
        """Builds a `TeamRef` targeting a team UUID."""
        return cls(team_id=team_id)

    @classmethod
    def by_name(cls, name: str) -> Self:
        """Builds a `TeamRef` targeting a team name."""
        return cls(name=name)


@dataclass(frozen=True, slots=True)
class SlotRef:
    """Reference identifying one slot inside a rotation by UUID or name."""

    slot_id: UUID | None = None
    name: str | None = None

    def __post_init__(self) -> None:
        """Requires exactly one slot selector."""
        provided = sum(value is not None for value in (self.slot_id, self.name))
        if provided != 1:
            raise ValueError("SlotRef requires exactly one of slot_id or name")

    @classmethod
    def by_id(cls, slot_id: UUID) -> Self:
        """Builds a `SlotRef` targeting a slot UUID."""
        return cls(slot_id=slot_id)

    @classmethod
    def by_name(cls, name: str) -> Self:
        """Builds a `SlotRef` targeting a slot name."""
        return cls(name=name)


def _normalize_single_line_required(
    *,
    value: str,
    max_length: int,
    on_invalid: RotationV2ServiceError,
) -> str:
    """Collapses whitespace to a single line and raises `on_invalid` if blank or too long."""
    normalized = normalize_single_line(text=value)
    if normalized is None or len(normalized) > max_length:
        raise on_invalid
    return normalized


def validate_rotation_name(*, name: str) -> str:
    """Normalizes and validates a rotation display name."""
    return _normalize_single_line_required(
        value=name,
        max_length=ROTATION_NAME_MAX_LENGTH,
        on_invalid=RotationV2ServiceError.invalid_name(max_limit=ROTATION_NAME_MAX_LENGTH),
    )


def validate_rotation_alias(*, alias: str, check_reserved: bool = False) -> str:
    """Normalizes and validates a rotation alias format, optionally checking reserved names."""
    normalized = alias.strip().lower()
    if not _ROTATION_ALIAS_RE.fullmatch(normalized):
        raise RotationV2ServiceError.invalid_alias(
            alias=normalized or None,
            max_limit=ROTATION_ALIAS_MAX_LENGTH,
        )
    if check_reserved:
        return ensure_alias_not_reserved(alias=normalized)
    return normalized


def validate_rotation_description(*, description: str | None) -> str | None:
    """Normalizes an optional rotation description, collapsing blank text to `None`."""
    if description is None:
        return None
    normalized = normalize_single_line(text=description)
    if normalized is None:
        return None
    if len(normalized) > ROTATION_DESCRIPTION_MAX_LENGTH:
        raise RotationV2ServiceError.invalid_description(max_limit=ROTATION_DESCRIPTION_MAX_LENGTH)
    return normalized


def validate_team_name(*, name: str) -> str:
    """Normalizes and validates a rotation team name."""
    return _normalize_single_line_required(
        value=name,
        max_length=ROTATION_TEAM_NAME_MAX_LENGTH,
        on_invalid=RotationV2ServiceError.invalid_team_name(max_limit=ROTATION_TEAM_NAME_MAX_LENGTH),
    )


def validate_slot_name(*, name: str) -> str:
    """Normalizes and validates a rotation slot name."""
    return _normalize_single_line_required(
        value=name,
        max_length=ROTATION_SLOT_NAME_MAX_LENGTH,
        on_invalid=RotationV2ServiceError.invalid_slot_name(max_limit=ROTATION_SLOT_NAME_MAX_LENGTH),
    )


def validate_rotation_access(*, access: RotationAccess) -> RotationAccess:
    """Rejects non-`RotationAccess` values upfront before acquiring locks or opening a UoW."""
    if not is_enum_member(access, RotationAccess):
        raise ValueError(f"Unsupported rotation access: {access!r}")
    return access


def validate_unique_user_ids(
    *,
    user_ids: Sequence[int],
    field_name: str = "user_ids",
    min_length: int = 0,
) -> tuple[int, ...]:
    """Validates positive snowflakes and deduplicates `user_ids` while preserving order."""
    deduped: list[int] = []
    seen: set[int] = set()
    for uid in user_ids:
        validate_positive_snowflake(value=uid, field_name=field_name)
        if uid not in seen:
            seen.add(uid)
            deduped.append(uid)
    if len(deduped) < min_length:
        raise ValueError(f"{field_name} must contain at least {min_length} user id(s)")
    return tuple(deduped)


def build_get_rotation_input(
    *,
    server_id: int,
    ref: RotationRef,
) -> tuple[GetRotationInput, str | None]:
    """Validates `server_id` and `ref`, returning `(GetRotationInput, normalized_alias)`."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    normalized_alias: str | None = None
    if ref.alias is not None:
        normalized_alias = validate_rotation_alias(alias=ref.alias, check_reserved=False)
    payload = GetRotationInput(
        server_id=server_id,
        rotation_id=ref.rotation_id,
        alias=normalized_alias,
        channel_id=ref.channel_id,
    )
    return payload, normalized_alias


def merge_sticky_board_effect(
    *,
    effects: Sequence[NonChannelPostCommitEffect],
    rotation: RotationRecord,
) -> tuple[NonChannelPostCommitEffect, ...]:
    """Appends a sticky refresh effect unless an identical one is already present."""
    sticky_effect = StickyBoardEffect(
        server_id=rotation.server_id,
        channel_id=rotation.channel_id,
        rotation_id=rotation.id,
    )
    if sticky_effect in effects:
        return tuple(effects)
    return (*effects, sticky_effect)


def to_channel_binding(*, rotation: RotationRecord) -> CachedRotationChannelBinding:
    """Projects a persisted `RotationRecord` into its cacheable channel binding DTO."""
    return CachedRotationChannelBinding(
        server_id=rotation.server_id,
        channel_id=rotation.channel_id,
        rotation_id=rotation.id,
        alias=rotation.alias,
        status=rotation.status,
    )


def resolve_effect_dispatcher(
    *,
    dispatcher: RotationEffectDispatcher | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
) -> RotationEffectDispatcher:
    """Returns `dispatcher` or builds a default dispatcher backed by the singleton cache and sticky store."""
    if dispatcher is not None:
        return dispatcher
    resolved_cache = channel_cache if channel_cache is not None else get_rotation_channel_cache()
    return RotationEffectDispatcher(
        channel_cache=resolved_cache,
        sticky_store=get_sticky_board_store(),
    )


def raise_rotation_not_found(
    *,
    ref: RotationRef,
    normalized_alias: str | None = None,
    action: str | None = None,
) -> NoReturn:
    """Raises `channel_not_bound` for channel refs, or `rotation_not_found` for ID/alias refs."""
    if ref.channel_id is not None:
        raise RotationV2ServiceError.channel_not_bound(channel_id=ref.channel_id, action=action)
    alias = normalized_alias if normalized_alias is not None else ref.alias
    raise RotationV2ServiceError.rotation_not_found(rotation_id=ref.rotation_id, alias=alias)


def ensure_server_admin(
    *,
    actor: RotationActor,
    action: str,
    alias: str | None = None,
) -> None:
    """Raises `permission_denied` unless `actor` has server-admin privileges."""
    if not actor.is_server_admin:
        raise RotationV2ServiceError.permission_denied(
            action=action,
            alias=alias,
            requires_admin=True,
        )


def resolve_team_from_list(
    *,
    teams: Sequence[RotationTeamRecord],
    team: TeamRef | str,
    alias: str,
) -> RotationTeamRecord:
    """Resolves a team from `teams` by UUID, exact normalized name, or `lower()` fallback."""
    ref = TeamRef.by_name(team) if isinstance(team, str) else team
    if ref.team_id is not None:
        matched = next((item for item in teams if item.id == ref.team_id), None)
        if matched is None:
            raise RotationV2ServiceError.team_not_found(team_id=ref.team_id, alias=alias)
        return matched

    assert ref.name is not None
    normalized_name = normalize_single_line(text=ref.name)
    if normalized_name is None:
        raise RotationV2ServiceError.team_not_found(team_name=None, alias=alias)
    # Prefer an exact name match before falling back to lower() comparison so names that
    # remain distinct under PostgreSQL locale-specific lower() stay addressable.
    exact_match = next((item for item in teams if item.name == normalized_name), None)
    if exact_match is not None:
        return exact_match
    target_key = normalized_name.lower()
    matched = next((item for item in teams if item.name.lower() == target_key), None)
    if matched is None:
        raise RotationV2ServiceError.team_not_found(team_name=normalized_name, alias=alias)
    return matched


def resolve_slot_from_lists(
    *,
    teams: Sequence[RotationTeamRecord],
    slots: Sequence[RotationSlotRecord],
    slot: SlotRef | str,
    team: TeamRef | str | None = None,
    alias: str,
) -> tuple[RotationTeamRecord, RotationSlotRecord]:
    """Resolves `(team, slot)` by ID, exact normalized name, or `lower()` fallback."""
    teams_by_id = {item.id: item for item in teams}
    scoped_team: RotationTeamRecord | None = None
    if team is not None:
        scoped_team = resolve_team_from_list(teams=teams, team=team, alias=alias)

    slot_ref = SlotRef.by_name(slot) if isinstance(slot, str) else slot
    if slot_ref.slot_id is not None:
        matched_slot = next((item for item in slots if item.id == slot_ref.slot_id), None)
        if matched_slot is None or (scoped_team is not None and matched_slot.team_id != scoped_team.id):
            raise RotationV2ServiceError.slot_not_found(
                slot_id=slot_ref.slot_id,
                team_name=scoped_team.name if scoped_team is not None else None,
                alias=alias,
            )
        parent_team = teams_by_id.get(matched_slot.team_id)
        if parent_team is None:
            raise RotationV2ServiceError.team_not_found(team_id=matched_slot.team_id, alias=alias)
        return parent_team, matched_slot

    assert slot_ref.name is not None
    normalized_name = normalize_single_line(text=slot_ref.name)
    if normalized_name is None:
        raise RotationV2ServiceError.slot_not_found(
            slot_name=None,
            team_name=scoped_team.name if scoped_team is not None else None,
            alias=alias,
        )
    scoped_slots = [item for item in slots if scoped_team is None or item.team_id == scoped_team.id]
    # Match case-insensitively first so cross-team variants (e.g. "ch19 / Top" and "ch20 / top")
    # always report SLOT_AMBIGUOUS instead of silently picking an exact-case match from one team.
    target_key = normalized_name.lower()
    lower_matches = [item for item in scoped_slots if item.name.lower() == target_key]
    if not lower_matches:
        raise RotationV2ServiceError.slot_not_found(
            slot_name=normalized_name,
            team_name=scoped_team.name if scoped_team is not None else None,
            alias=alias,
        )
    distinct_team_ids = {item.team_id for item in lower_matches}
    if len(distinct_team_ids) > 1:
        matching_team_names = tuple(
            dict.fromkeys(teams_by_id[item.team_id].name for item in lower_matches if item.team_id in teams_by_id)
        )
        raise RotationV2ServiceError.slot_ambiguous(
            slot_name=normalized_name,
            matching_team_names=matching_team_names,
            alias=alias,
        )
    matches = lower_matches
    if len(lower_matches) > 1:
        # Within a single team, allow exact-case matching to disambiguate any duplicate lower() keys.
        exact_matches = [item for item in lower_matches if item.name == normalized_name]
        if exact_matches:
            matches = exact_matches
    if len(matches) > 1:
        matching_team_names = tuple(
            dict.fromkeys(teams_by_id[item.team_id].name for item in matches if item.team_id in teams_by_id)
        )
        raise RotationV2ServiceError.slot_ambiguous(
            slot_name=normalized_name,
            matching_team_names=matching_team_names,
            alias=alias,
        )

    matched_slot = matches[0]
    parent_team = teams_by_id.get(matched_slot.team_id)
    if parent_team is None:
        raise RotationV2ServiceError.team_not_found(team_id=matched_slot.team_id, alias=alias)
    return parent_team, matched_slot


async def resolve_rotation_in_uow(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    ref: RotationRef,
    lock: bool = False,
    action: str | None = None,
) -> RotationRecord:
    """Loads a rotation (optionally `FOR UPDATE`) and guards alias/channel refs against lock-wait drift."""
    lookup, normalized_alias = build_get_rotation_input(server_id=server_id, ref=ref)
    if not lock:
        found = await uow.rotations.get(lookup)
        if found is None:
            raise_rotation_not_found(ref=ref, normalized_alias=normalized_alias, action=action)
        return found

    if ref.rotation_id is not None:
        locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=ref.rotation_id)
        if locked is None:
            raise_rotation_not_found(ref=ref, normalized_alias=normalized_alias, action=action)
        return locked

    # For alias/channel lookups, resolve the ID first, lock the row, then confirm the selector
    # still matches so concurrent renames or channel moves cannot cause us to mutate the wrong row.
    initial = await uow.rotations.get(lookup)
    if initial is None:
        raise_rotation_not_found(ref=ref, normalized_alias=normalized_alias, action=action)
    locked = await uow.rotations.lock_for_update(server_id=server_id, rotation_id=initial.id)
    if locked is None:
        raise_rotation_not_found(ref=ref, normalized_alias=normalized_alias, action=action)
    if ref.channel_id is not None and locked.channel_id != ref.channel_id:
        raise_rotation_not_found(ref=ref, normalized_alias=normalized_alias, action=action)
    if normalized_alias is not None and locked.alias != normalized_alias:
        raise_rotation_not_found(ref=ref, normalized_alias=normalized_alias, action=action)
    return locked


async def ensure_leader_or_admin_in_uow(
    *,
    uow: RotationUnitOfWork,
    rotation: RotationRecord,
    actor: RotationActor,
    action: str,
) -> tuple[RotationLeaderRecord, ...] | None:
    """Authorizes `actor` as admin or rotation leader, returning fetched leaders (or `None` for admins)."""
    # Server admins bypass the leader list query.
    if actor.is_server_admin:
        return None
    leaders = await uow.roster.list_leaders(rotation_id=rotation.id)
    if any(leader.user_id == actor.user_id for leader in leaders):
        return leaders
    raise RotationV2ServiceError.permission_denied(
        action=action,
        alias=rotation.alias,
        is_leaderless=(len(leaders) == 0),
        requires_admin=False,
    )


async def ensure_user_in_roster_in_uow(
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


async def collect_active_prompt_message_ids_in_uow(
    *,
    uow: RotationUnitOfWork,
    rotation_id: UUID,
    slot_ids: Collection[UUID] | None = None,
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Returns deduplicated `(fill_message_ids, checkin_message_ids)` for active prompts pending removal."""
    active_fills = await uow.fills.list_active_for_rotation(rotation_id=rotation_id)
    active_checkins = await uow.checkins.list_active_for_rotation(rotation_id=rotation_id)
    scoped_slots = frozenset(slot_ids) if slot_ids is not None else None
    fill_message_ids = tuple(
        dict.fromkeys(
            fill.prompt_message_id
            for fill in active_fills
            if fill.prompt_message_id is not None and (scoped_slots is None or fill.slot_id in scoped_slots)
        )
    )
    checkin_message_ids = tuple(
        dict.fromkeys(
            checkin.message_id
            for checkin in active_checkins
            if checkin.message_id is not None and (scoped_slots is None or checkin.slot_id in scoped_slots)
        )
    )
    return fill_message_ids, checkin_message_ids


async def run_uow_with_post_commit_effects[R](
    *,
    operation: Callable[[RotationUnitOfWork], Awaitable[tuple[R, tuple[NonChannelPostCommitEffect, ...]]]],
    dispatcher: RotationEffectDispatcher | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
    operation_name: str,
) -> tuple[R, EffectDispatchResult | None]:
    """Runs a UoW mutation and dispatches non-channel post-commit effects only when committed."""
    outcome = await run_uow_with_retry_outcome(
        operation,
        uow_factory=uow_factory,
        operation_name=operation_name,
    )
    result, effects = outcome.value
    if not outcome.committed:
        if outcome.had_ambiguous_commit:
            if effects:
                logger.warning(
                    "Skipping %d post-commit rotation v2 effect(s) for %s after ambiguous retry return",
                    len(effects),
                    operation_name,
                )
                return result, EffectDispatchResult(skipped_effects=len(effects))
            return result, None
        if effects:
            raise RuntimeError(
                "Uncommitted rotation v2 mutation returned non-empty post-commit effects; "
                "call 'await uow.commit()' before returning effects"
            )
        return result, None

    effect_result: EffectDispatchResult | None = None
    if effects and dispatcher is not None:
        effect_result = await dispatcher.dispatch(effects, include_channel_effects=False)
    return result, effect_result
