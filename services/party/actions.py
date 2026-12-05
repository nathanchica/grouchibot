import logging
import math
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import (
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.errors import DuplicateRecordError, PartyCapacityError, PartyLeaderCapacityError
from db.models import Party, PartyMember
from db.parties import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    MAX_PARTY_AUTOCOMPLETE_RESULTS,
    DeleteExpiredMembersResult,
    PartyAutocompleteScope,
    PartyInfoSummary,
    PartyListEntry,
    PartyListPage,
    PartyMembersPage,
    add_party_members,
    create_party,
    create_party_member,
    delete_expired_members,
    delete_party,
    delete_party_member,
    demote_party_leaders,
    get_party_autocomplete_candidates,
    get_party_by_alias,
    get_party_by_id,
    get_party_info,
    get_server_parties_page,
    promote_party_leaders,
    update_party,
    update_party_member,
)
from db.parties.common import normalize_party_object_id, resolve_now
from db.parties.types import UNSET, UnsetType
from db.validators import (
    validate_party_access,
    validate_party_category,
    validate_party_membership_type,
)
from services.common import authorize_server_admin
from services.errors import AdminPermissionError
from services.party.errors import (
    AlreadyPartyMemberError,
    NotPartyMemberError,
    PartyAlreadyExistsError,
    PartyBotTargetError,
    PartyCapacityReachedError,
    PartyLeaderCapacityReachedError,
    PartyMemberNotFoundError,
    PartyNotFoundError,
    PartyPermissionError,
    PartyTargetNotMemberError,
    PartyTemporaryLeaderError,
    PrivatePartyJoinError,
)
from services.party.validation import (
    compute_temp_member_expires_at,
    validate_party_alias,
    validate_party_announcement,
    validate_party_bio,
    validate_party_description,
    validate_party_duration,
    validate_party_name,
)
from utils.lock import KeyedAsyncLock
from utils.text import normalize_single_line
from utils.user import is_bot_or_system_user, resolve_display_names

logger = logging.getLogger(__name__)

PartyCommandScope = Literal["all", "member", "leader_or_admin"]

_DEFAULT_PARTY_LOCKS: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()


@dataclass(frozen=True, slots=True)
class CreatePartyResult:
    """Outcome of creating a new server party."""

    party: Party


@dataclass(frozen=True, slots=True)
class PartyEditContext:
    """Validated pre-modal snapshot for editing a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class EditPartyResult:
    """Outcome of editing party metadata."""

    previous: Party
    party: Party


@dataclass(frozen=True, slots=True)
class PartyJoinContext:
    """Validated pre-modal snapshot for joining a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class JoinPartyResult:
    """Outcome of joining a party as a permanent or temporary member."""

    party: Party
    member: PartyMember


@dataclass(frozen=True, slots=True)
class PartySelfInfoResult:
    """Active caller membership details for `@bot party <alias> self` / `/party self`."""

    party: Party
    member: PartyMember
    is_leader: bool


@dataclass(frozen=True, slots=True)
class UpdatePartySelfResult:
    """Outcome of updating caller's bio and/or upgrading `temporary` -> `permanent`."""

    party: Party
    member: PartyMember
    upgraded: bool
    bio_changed: bool
    changed: bool


@dataclass(frozen=True, slots=True)
class LeavePartyResult:
    """Outcome of a member leaving a party."""

    party: Party
    was_leader: bool
    became_leaderless: bool
    became_empty: bool
    is_private: bool


@dataclass(frozen=True, slots=True)
class AddPartyMembersOutcome:
    """Outcome of a leader/admin adding one or more permanent members to a party."""

    party: Party
    added_user_ids: tuple[str, ...]
    skipped_user_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RemovePartyMemberResult:
    """Outcome of a leader/admin removing a member from a party."""

    party: Party
    removed_user_id: str
    self_removed: bool
    was_leader: bool
    became_leaderless: bool
    became_empty: bool
    is_private: bool


@dataclass(frozen=True, slots=True)
class PromotePartyLeadersOutcome:
    """Outcome of promoting one or more permanent members to party leader."""

    party: Party
    promoted_user_ids: tuple[str, ...]
    skipped_leader_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DemotePartyLeadersOutcome:
    """Outcome of demoting one or more party leaders back to regular members."""

    party: Party
    demoted_user_ids: tuple[str, ...]
    skipped_non_leader_ids: tuple[str, ...]
    became_leaderless: bool


@dataclass(frozen=True, slots=True)
class PartyDeleteContext:
    """Validated confirmation prompt context prior to deleting a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class DeletePartyResult:
    """Outcome of deleting a party document."""

    party: Party


@dataclass(frozen=True, slots=True)
class PartyAnnounceResult:
    """Validated announcement payload and target member user IDs."""

    party: Party
    actor_id: str
    message: str
    member_user_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PartyListViewData:
    """Loaded server party list page."""

    page: PartyListPage


@dataclass(frozen=True, slots=True)
class PartyInfoCardData:
    """Loaded party summary card data and resolved leader display names."""

    summary: PartyInfoSummary
    display_names: dict[str, str]


@dataclass(frozen=True, slots=True)
class PartyMembersViewData:
    """Loaded party member page and resolved display names."""

    page: PartyMembersPage
    display_names: dict[str, str]


def _resolve_locks(
    party_locks: KeyedAsyncLock[tuple[str, str]] | None,
) -> KeyedAsyncLock[tuple[str, str]]:
    return _DEFAULT_PARTY_LOCKS if party_locks is None else party_locks


async def _is_actor_server_admin(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
) -> bool:
    try:
        await authorize_server_admin(db=db, guild_id=guild_id, user=actor)
        return True
    except AdminPermissionError:
        return False


async def _ensure_leader_or_admin(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    party: Party,
    actor: discord.User | discord.Member,
    action: str,
) -> None:
    if str(actor.id) in party.leader_ids:
        return
    if await _is_actor_server_admin(db=db, guild_id=guild_id, actor=actor):
        return
    raise PartyPermissionError(
        action=action,
        alias=party.alias,
        is_leaderless=(len(party.leader_ids) == 0),
    )


async def _resolve_party_id(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    party_id: ObjectId | str | None,
    alias: str | None,
    delete_expired_on_alias: bool = False,
    now: datetime | None = None,
) -> tuple[ObjectId, str | None, Party | None]:
    if party_id is not None:
        return normalize_party_object_id(party_id), None, None
    if alias is None:
        raise ValueError("Either party_id or alias must be provided")
    normalized_alias = validate_party_alias(alias=alias)
    party = await get_party_by_alias(
        db=db,
        server_id=server_id,
        alias=normalized_alias,
        delete_expired=delete_expired_on_alias,
        now=now,
    )
    if party is None:
        raise PartyNotFoundError(alias=normalized_alias)
    if party.id is None:
        raise RuntimeError(f"Party '{normalized_alias}' is missing _id")
    return party.id, normalized_alias, party


async def _load_party_by_id_or_alias(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    party_id: ObjectId | str | None = None,
    alias: str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> Party:
    party_oid, expected_alias, preloaded = await _resolve_party_id(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        delete_expired_on_alias=False,
        now=now,
    )
    party = preloaded
    if party is None:
        party = await get_party_by_id(
            db=db,
            party_id=party_oid,
            server_id=server_id,
            delete_expired=False,
            now=now,
        )
    if party is None:
        raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))

    current_now = resolve_now(now=now)
    if any(member.expires_at is not None and member.expires_at <= current_now for member in party.members):
        locks = _resolve_locks(party_locks)
        async with locks.acquire((server_id, str(party_oid))):
            cleaned = await get_party_by_id(
                db=db,
                party_id=party_oid,
                server_id=server_id,
                delete_expired=True,
                now=resolve_now(now=now),
            )
        if cleaned is None or (expected_alias is not None and cleaned.alias != expected_alias):
            raise PartyNotFoundError(
                alias=expected_alias,
                party_id=None if expected_alias is not None else str(party_oid),
            )
        return cleaned

    return party


@asynccontextmanager
async def _acquire_locked_party(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    party_id: ObjectId | str | None = None,
    alias: str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> AsyncIterator[tuple[ObjectId, str | None, Party, datetime]]:
    party_oid, expected_alias, _ = await _resolve_party_id(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        delete_expired_on_alias=False,
        now=now,
    )
    locks = _resolve_locks(party_locks)
    async with locks.acquire((server_id, str(party_oid))):
        locked_now = resolve_now(now=now)
        party = await get_party_by_id(
            db=db,
            party_id=party_oid,
            server_id=server_id,
            delete_expired=True,
            now=locked_now,
        )
        if party is None or (expected_alias is not None and party.alias != expected_alias):
            raise PartyNotFoundError(
                alias=expected_alias,
                party_id=None if expected_alias is not None else str(party_oid),
            )
        yield party_oid, expected_alias, party, locked_now


def _find_member(*, party: Party, user_id: str) -> PartyMember | None:
    return next((member for member in party.members if member.user_id == user_id), None)


def _display_name_sort_key(*, user_id: str, display_names: Mapping[str, str]) -> tuple[str, str]:
    raw_name = display_names.get(user_id)
    normalized = normalize_single_line(text=raw_name) if raw_name is not None else None
    label = normalized if normalized is not None else f"User {user_id}"
    return (label.casefold(), user_id)


def sort_leader_ids_alphabetically(
    *,
    leader_ids: Sequence[str],
    display_names: Mapping[str, str],
) -> tuple[str, ...]:
    """Returns deduplicated leader user IDs sorted alphabetically by display name."""
    deduped = dict.fromkeys(leader_ids)
    return tuple(sorted(deduped, key=lambda uid: _display_name_sort_key(user_id=uid, display_names=display_names)))


def sort_members_for_display(
    *,
    members: Sequence[PartyMember],
    leader_ids: Sequence[str],
    display_names: Mapping[str, str],
) -> list[PartyMember]:
    """Orders members with leaders first, then regular members, sorted alphabetically in each group."""
    leader_set = set(leader_ids)
    return sorted(
        members,
        key=lambda member: (
            0 if member.user_id in leader_set else 1,
            *_display_name_sort_key(user_id=member.user_id, display_names=display_names),
        ),
    )


async def create_server_party(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    creator_id: int,
    name: str,
    alias: str,
    category: PartyCategory | str,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
    creator_bio: str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> CreatePartyResult:
    """Validates inputs and creates a new server party with `creator_id` as initial leader."""
    validated_name = validate_party_name(name=name)
    validated_alias = validate_party_alias(alias=alias)
    validated_category = validate_party_category(category)
    validated_access = validate_party_access(access)
    validated_description = validate_party_description(description=description)
    validated_bio = validate_party_bio(bio=creator_bio)

    server_id = str(guild_id)
    locks = _resolve_locks(party_locks)
    async with locks.acquire((server_id, f"create:{validated_alias}")):
        try:
            party = await create_party(
                db=db,
                server_id=server_id,
                name=validated_name,
                alias=validated_alias,
                category=validated_category,
                creator_id=str(creator_id),
                access=validated_access,
                description=validated_description,
                creator_bio=validated_bio,
                now=now,
            )
        except DuplicateRecordError as err:
            raise PartyAlreadyExistsError(alias=validated_alias) from err

    return CreatePartyResult(party=party)


async def prepare_party_edit(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyEditContext:
    """Loads a party and verifies leader/admin permission prior to opening the Edit Party modal."""
    party = await _load_party_by_id_or_alias(
        db=db,
        server_id=str(guild_id),
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    )
    await _ensure_leader_or_admin(db=db, guild_id=guild_id, party=party, actor=actor, action="edit")
    return PartyEditContext(party=party)


async def edit_server_party(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    party_id: ObjectId | str,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    category: PartyCategory | str | UnsetType = UNSET,
    access: PartyAccess | str | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> EditPartyResult:
    """Validates updated metadata, enforces leader/admin access, and atomically updates the party."""
    validated_name = UNSET if isinstance(name, UnsetType) else validate_party_name(name=name)
    validated_alias = UNSET if isinstance(alias, UnsetType) else validate_party_alias(alias=alias)
    validated_category = UNSET if isinstance(category, UnsetType) else validate_party_category(category)
    validated_access = UNSET if isinstance(access, UnsetType) else validate_party_access(access)
    validated_description = (
        UNSET if isinstance(description, UnsetType) else validate_party_description(description=description)
    )

    server_id = str(guild_id)
    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, _, previous, locked_now):
        await _ensure_leader_or_admin(db=db, guild_id=guild_id, party=previous, actor=actor, action="edit")
        try:
            updated = await update_party(
                db=db,
                party_id=party_oid,
                server_id=server_id,
                name=validated_name,
                alias=validated_alias,
                category=validated_category,
                access=validated_access,
                description=validated_description,
                now=locked_now,
            )
        except DuplicateRecordError as err:
            target_alias = previous.alias if isinstance(validated_alias, UnsetType) else validated_alias
            raise PartyAlreadyExistsError(alias=target_alias) from err

        if updated is None:
            raise PartyNotFoundError(party_id=str(party_oid))

    return EditPartyResult(previous=previous, party=updated)


async def prepare_party_join(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyJoinContext:
    """Validates join eligibility (`public` or admin for `private`, non-member, capacity) before opening Join modal."""
    party = await _load_party_by_id_or_alias(
        db=db,
        server_id=str(guild_id),
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    )
    actor_id_str = str(actor.id)
    if _find_member(party=party, user_id=actor_id_str) is not None:
        raise AlreadyPartyMemberError(alias=party.alias, user_id=actor_id_str)
    if party.access == PartyAccess.PRIVATE and not await _is_actor_server_admin(
        db=db,
        guild_id=guild_id,
        actor=actor,
    ):
        raise PrivatePartyJoinError(alias=party.alias)
    if len(party.members) >= PARTY_MAX_MEMBERS:
        raise PartyCapacityReachedError(
            max_members=PARTY_MAX_MEMBERS,
            current_count=len(party.members),
            requested_count=1,
        )
    return PartyJoinContext(party=party)


async def join_server_party(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    party_id: ObjectId | str | None = None,
    alias: str | None = None,
    membership_type: PartyMembershipType | str = PartyMembershipType.PERMANENT,
    raw_duration: str | None = None,
    bio: str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> JoinPartyResult:
    """Validates join parameters and adds the caller to a party."""
    validated_type = validate_party_membership_type(membership_type)
    validated_bio = validate_party_bio(bio=bio)
    duration = (
        validate_party_duration(raw_duration=raw_duration) if validated_type == PartyMembershipType.TEMPORARY else None
    )

    server_id = str(guild_id)
    actor_id_str = str(actor.id)
    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        if _find_member(party=party, user_id=actor_id_str) is not None:
            raise AlreadyPartyMemberError(alias=party.alias, user_id=actor_id_str)
        if party.access == PartyAccess.PRIVATE and not await _is_actor_server_admin(
            db=db,
            guild_id=guild_id,
            actor=actor,
        ):
            raise PrivatePartyJoinError(alias=party.alias)

        expires_at = compute_temp_member_expires_at(duration=duration, now=locked_now) if duration is not None else None
        try:
            updated = await create_party_member(
                db=db,
                party_id=party_oid,
                server_id=server_id,
                user_id=actor_id_str,
                membership_type=validated_type,
                bio=validated_bio,
                expires_at=expires_at,
                now=locked_now,
            )
        except DuplicateRecordError as err:
            raise AlreadyPartyMemberError(alias=party.alias, user_id=actor_id_str) from err
        except PartyCapacityError as err:
            raise PartyCapacityReachedError(
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if updated is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))

    joined_member = _find_member(party=updated, user_id=actor_id_str)
    if joined_member is None:
        raise RuntimeError(f"Joined member '{actor_id_str}' missing from updated party '{updated.alias}'")
    return JoinPartyResult(
        party=updated,
        member=joined_member,
    )


async def get_party_self_info(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor_id: int,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartySelfInfoResult:
    """Loads caller's active membership entry for `<alias>` (after lazy expiration cleanup)."""
    party = await _load_party_by_id_or_alias(
        db=db,
        server_id=str(guild_id),
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    )
    actor_id_str = str(actor_id)
    member = _find_member(party=party, user_id=actor_id_str)
    if member is None:
        raise NotPartyMemberError(alias=party.alias, user_id=actor_id_str, action="self")
    return PartySelfInfoResult(
        party=party,
        member=member,
        is_leader=(actor_id_str in party.leader_ids),
    )


async def update_party_self_info(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor_id: int,
    party_id: ObjectId | str,
    bio: str | UnsetType | None = UNSET,
    upgrade_to_permanent: bool = False,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> UpdatePartySelfResult:
    """Updates caller's bio and/or upgrades `temporary` membership to `permanent`."""
    validated_bio = UNSET if isinstance(bio, UnsetType) else validate_party_bio(bio=bio)
    server_id = str(guild_id)
    actor_id_str = str(actor_id)

    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, _, party, locked_now):
        existing_member = _find_member(party=party, user_id=actor_id_str)
        if existing_member is None:
            raise NotPartyMemberError(alias=party.alias, user_id=actor_id_str, action="self")

        result = await update_party_member(
            db=db,
            party_id=party_oid,
            server_id=server_id,
            user_id=actor_id_str,
            bio=validated_bio,
            upgrade_to_permanent=upgrade_to_permanent,
            now=locked_now,
        )
        if result is None:
            raise PartyNotFoundError(party_id=str(party_oid))
        if not result.found:
            raise NotPartyMemberError(alias=result.party.alias, user_id=actor_id_str, action="self")

    updated_member = _find_member(party=result.party, user_id=actor_id_str)
    if updated_member is None:
        raise RuntimeError(f"Updated member '{actor_id_str}' missing from party '{result.party.alias}'")
    bio_changed = updated_member.bio != existing_member.bio
    return UpdatePartySelfResult(
        party=result.party,
        member=updated_member,
        upgraded=result.upgraded,
        bio_changed=bio_changed,
        changed=result.upgraded or bio_changed,
    )


async def leave_server_party(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor_id: int,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> LeavePartyResult:
    """Removes caller from a party, updating leader status if they were a leader."""
    server_id = str(guild_id)
    actor_id_str = str(actor_id)

    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        if _find_member(party=party, user_id=actor_id_str) is None:
            raise NotPartyMemberError(alias=party.alias, user_id=actor_id_str, action="leave")

        result = await delete_party_member(
            db=db,
            party_id=party_oid,
            server_id=server_id,
            user_id=actor_id_str,
            now=locked_now,
        )
        if result is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))
        if not result.deleted:
            raise NotPartyMemberError(alias=result.party.alias, user_id=actor_id_str, action="leave")

    return LeavePartyResult(
        party=result.party,
        was_leader=result.was_leader,
        became_leaderless=result.became_leaderless,
        became_empty=len(result.party.members) == 0,
        is_private=(result.party.access == PartyAccess.PRIVATE),
    )


def _ensure_guild_member_target(*, target: object, guild_id: int) -> int:
    """Verifies `target` is a `discord.Member` belonging to `guild_id` and returns its user ID."""
    if not isinstance(target, discord.Member):
        raw_id = getattr(target, "id", None)
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            raise PartyMemberNotFoundError(user_id=raw_id)
        raise TypeError("targets must contain discord.Member instances")
    target_guild_id = getattr(getattr(target, "guild", None), "id", None)
    if isinstance(target_guild_id, int) and not isinstance(target_guild_id, bool) and target_guild_id != guild_id:
        raise PartyMemberNotFoundError(user_id=target.id)
    return target.id


async def add_members_to_party(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    targets: Sequence[discord.Member],
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> AddPartyMembersOutcome:
    """Adds one or more guild members as permanent members (leader or server admin only)."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[str] = []
    seen_ids: set[str] = set()
    for target in targets:
        target_id = _ensure_guild_member_target(target=target, guild_id=guild_id)
        if is_bot_or_system_user(target):
            raise PartyBotTargetError.from_user(user=target, action="add")
        target_id_str = str(target_id)
        if target_id_str not in seen_ids:
            seen_ids.add(target_id_str)
            deduped_ids.append(target_id_str)

    server_id = str(guild_id)
    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        await _ensure_leader_or_admin(db=db, guild_id=guild_id, party=party, actor=actor, action="add")
        try:
            result = await add_party_members(
                db=db,
                party_id=party_oid,
                server_id=server_id,
                user_ids=deduped_ids,
                now=locked_now,
            )
        except PartyCapacityError as err:
            raise PartyCapacityReachedError(
                max_members=err.max_members,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if result is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))

    return AddPartyMembersOutcome(
        party=result.party,
        added_user_ids=result.added_user_ids,
        skipped_user_ids=result.skipped_user_ids,
    )


async def remove_member_from_party(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    target: discord.User | discord.Member | None = None,
    target_user_id: int | None = None,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> RemovePartyMemberResult:
    """Removes a member (including departed guild members) from a party (leader or server admin only)."""
    if target is not None:
        if is_bot_or_system_user(target):
            raise PartyBotTargetError.from_user(user=target, action="remove")
        resolved_target_id = target.id
    elif target_user_id is not None:
        resolved_target_id = target_user_id
    else:
        raise ValueError("Either target or target_user_id must be provided")

    server_id = str(guild_id)
    target_id_str = str(resolved_target_id)
    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        await _ensure_leader_or_admin(db=db, guild_id=guild_id, party=party, actor=actor, action="remove")
        if _find_member(party=party, user_id=target_id_str) is None:
            raise PartyTargetNotMemberError(alias=party.alias, user_id=target_id_str, action="remove")

        result = await delete_party_member(
            db=db,
            party_id=party_oid,
            server_id=server_id,
            user_id=target_id_str,
            now=locked_now,
        )
        if result is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))
        if not result.deleted:
            raise PartyTargetNotMemberError(alias=result.party.alias, user_id=target_id_str, action="remove")

    return RemovePartyMemberResult(
        party=result.party,
        removed_user_id=target_id_str,
        self_removed=(target_id_str == str(actor.id)),
        was_leader=result.was_leader,
        became_leaderless=result.became_leaderless,
        became_empty=len(result.party.members) == 0,
        is_private=(result.party.access == PartyAccess.PRIVATE),
    )


async def promote_members_to_leaders(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    targets: Sequence[discord.Member],
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PromotePartyLeadersOutcome:
    """Promotes one or more permanent active party members to leader (leader or server admin only)."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[str] = []
    seen_ids: set[str] = set()
    for target in targets:
        target_id = _ensure_guild_member_target(target=target, guild_id=guild_id)
        if is_bot_or_system_user(target):
            raise PartyBotTargetError.from_user(user=target, action="promote")
        target_id_str = str(target_id)
        if target_id_str not in seen_ids:
            seen_ids.add(target_id_str)
            deduped_ids.append(target_id_str)

    server_id = str(guild_id)
    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        await _ensure_leader_or_admin(db=db, guild_id=guild_id, party=party, actor=actor, action="promote")
        try:
            result = await promote_party_leaders(
                db=db,
                party_id=party_oid,
                server_id=server_id,
                user_ids=deduped_ids,
                now=locked_now,
            )
        except PartyLeaderCapacityError as err:
            raise PartyLeaderCapacityReachedError(
                max_leaders=err.max_leaders,
                current_count=err.current_count,
                requested_count=err.requested_count,
            ) from err

        if result is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))
        if result.not_member_user_ids:
            raise PartyTargetNotMemberError(
                alias=result.party.alias,
                user_ids=result.not_member_user_ids,
                action="promote",
            )
        if result.temporary_member_user_ids:
            raise PartyTemporaryLeaderError(
                alias=result.party.alias,
                user_ids=result.temporary_member_user_ids,
            )

    return PromotePartyLeadersOutcome(
        party=result.party,
        promoted_user_ids=result.promoted_user_ids,
        skipped_leader_ids=result.already_leader_user_ids,
    )


async def demote_leaders_from_party(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    targets: Sequence[discord.User | discord.Member] = (),
    target_user_ids: Sequence[int] = (),
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> DemotePartyLeadersOutcome:
    """Demotes one or more party leaders back to regular members (leader or server admin only)."""
    if not targets and not target_user_ids:
        raise ValueError("Either targets or target_user_ids must contain at least one target")

    deduped_ids: list[str] = []
    seen_ids: set[str] = set()
    for target in targets:
        if is_bot_or_system_user(target):
            raise PartyBotTargetError.from_user(user=target, action="demote")
        uid_str = str(target.id)
        if uid_str not in seen_ids:
            seen_ids.add(uid_str)
            deduped_ids.append(uid_str)
    for raw_uid in target_user_ids:
        uid_str = str(raw_uid)
        if uid_str not in seen_ids:
            seen_ids.add(uid_str)
            deduped_ids.append(uid_str)

    server_id = str(guild_id)
    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        await _ensure_leader_or_admin(db=db, guild_id=guild_id, party=party, actor=actor, action="demote")
        result = await demote_party_leaders(
            db=db,
            party_id=party_oid,
            server_id=server_id,
            user_ids=deduped_ids,
            now=locked_now,
        )
        if result is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))
        if result.not_member_user_ids:
            raise PartyTargetNotMemberError(
                alias=result.party.alias,
                user_ids=result.not_member_user_ids,
                action="demote",
            )

    return DemotePartyLeadersOutcome(
        party=result.party,
        demoted_user_ids=result.demoted_user_ids,
        skipped_non_leader_ids=result.not_leader_user_ids,
        became_leaderless=result.became_leaderless,
    )


async def prepare_party_delete(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyDeleteContext:
    """Loads a party and verifies leader/admin permission prior to delete confirmation."""
    party = await _load_party_by_id_or_alias(
        db=db,
        server_id=str(guild_id),
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    )
    await _ensure_leader_or_admin(db=db, guild_id=guild_id, party=party, actor=actor, action="delete")
    return PartyDeleteContext(party=party)


async def delete_server_party(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> DeletePartyResult:
    """Verifies leader/admin access and deletes a party document."""
    server_id = str(guild_id)
    async with _acquire_locked_party(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, _):
        await _ensure_leader_or_admin(db=db, guild_id=guild_id, party=party, actor=actor, action="delete")
        deleted = await delete_party(db=db, party_id=party_oid, server_id=server_id)
        if deleted is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))

    return DeletePartyResult(party=deleted)


async def prepare_party_announce(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    actor_id: int,
    alias: str,
    message: str | None,
    guild: discord.Guild | None = None,
    role_mentions: Sequence[discord.Role] = (),
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyAnnounceResult:
    """Validates member authorization and announcement message, returning member IDs to ping."""
    normalized_alias = validate_party_alias(alias=alias)
    sanitized_message = validate_party_announcement(
        message=message,
        guild=guild,
        role_mentions=role_mentions,
    )
    actor_id_str = str(actor_id)
    async with _acquire_locked_party(
        db=db,
        server_id=str(guild_id),
        alias=normalized_alias,
        party_locks=party_locks,
        now=now,
    ) as (_, _, party, _):
        if _find_member(party=party, user_id=actor_id_str) is None:
            raise NotPartyMemberError(alias=party.alias, user_id=actor_id_str, action="announce")
        member_user_ids = tuple(member.user_id for member in party.members)

    return PartyAnnounceResult(
        party=party,
        actor_id=actor_id_str,
        message=sanitized_message,
        member_user_ids=member_user_ids,
    )


async def load_server_parties_page(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    now: datetime | None = None,
) -> PartyListViewData:
    """Loads one alphabetical page of server parties."""
    list_page = await get_server_parties_page(
        db=db,
        server_id=str(guild_id),
        page=page,
        page_size=page_size,
        now=now,
    )
    return PartyListViewData(page=list_page)


async def load_party_info_card(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
    existing_display_names: Mapping[str, str] | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyInfoCardData:
    """Loads party metadata, sorted leader list, and member count for `PartyInfoView`."""
    server_id = str(guild_id)
    party_oid, not_found_alias, _ = await _resolve_party_id(
        db=db,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        delete_expired_on_alias=False,
        now=now,
    )
    locks = _resolve_locks(party_locks)

    summary = await get_party_info(
        db=db,
        party_id=party_oid,
        server_id=server_id,
        now=now,
        party_locks=locks,
    )
    if summary is None:
        raise PartyNotFoundError(
            alias=not_found_alias,
            party_id=None if not_found_alias is not None else str(party_oid),
        )

    display_names = await resolve_display_names(
        guild=guild,
        bot=bot,
        user_ids=summary.leader_ids,
        existing=existing_display_names,
    )
    sorted_leaders = sort_leader_ids_alphabetically(
        leader_ids=summary.leader_ids,
        display_names=display_names,
    )
    return PartyInfoCardData(
        summary=replace(summary, leader_ids=sorted_leaders),
        display_names=display_names,
    )


async def load_party_members_page(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
    existing_display_names: Mapping[str, str] | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyMembersViewData:
    """Loads an alphabetically sorted (leaders first) 15-member roster page."""
    if isinstance(page_size, bool) or page_size <= 0:
        raise ValueError("page_size must be positive")

    party = await _load_party_by_id_or_alias(
        db=db,
        server_id=str(guild_id),
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    )
    target_user_ids = [member.user_id for member in party.members]
    display_names = await resolve_display_names(
        guild=guild,
        bot=bot,
        user_ids=target_user_ids,
        existing=existing_display_names,
    )
    sorted_leader_ids = sort_leader_ids_alphabetically(
        leader_ids=party.leader_ids,
        display_names=display_names,
    )
    sorted_members = sort_members_for_display(
        members=party.members,
        leader_ids=sorted_leader_ids,
        display_names=display_names,
    )
    total_count = len(sorted_members)
    if total_count <= 0:
        members_page = PartyMembersPage(
            party_id=party.id,
            server_id=party.server_id,
            name=party.name,
            alias=party.alias,
            category=party.category,
            access=party.access,
            description=party.description,
            leader_ids=sorted_leader_ids,
            members=(),
            page=0,
            page_size=page_size,
            total_count=0,
            total_pages=1,
        )
    else:
        total_pages = math.ceil(total_count / page_size)
        clamped_page = max(0, min(page, total_pages - 1))
        start = clamped_page * page_size
        members_page = PartyMembersPage(
            party_id=party.id,
            server_id=party.server_id,
            name=party.name,
            alias=party.alias,
            category=party.category,
            access=party.access,
            description=party.description,
            leader_ids=sorted_leader_ids,
            members=tuple(sorted_members[start : start + page_size]),
            page=clamped_page,
            page_size=page_size,
            total_count=total_count,
            total_pages=total_pages,
        )

    return PartyMembersViewData(
        page=members_page,
        display_names=display_names,
    )


async def load_party_autocomplete_candidates(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    user: discord.User | discord.Member,
    scope: PartyCommandScope = "all",
    prefix: str = "",
    limit: int = MAX_PARTY_AUTOCOMPLETE_RESULTS,
    now: datetime | None = None,
) -> list[PartyListEntry]:
    """Returns up to 25 matching parties filtered by command permission scope."""
    if scope == "leader_or_admin":
        is_admin = await _is_actor_server_admin(db=db, guild_id=guild_id, actor=user)
        db_scope: PartyAutocompleteScope = "all" if is_admin else "leader"
    elif scope in {"all", "member"}:
        db_scope = scope
    else:
        raise ValueError(f"Unsupported autocomplete scope {scope!r}")

    return await get_party_autocomplete_candidates(
        db=db,
        server_id=str(guild_id),
        prefix=prefix,
        scope=db_scope,
        user_id=str(user.id),
        limit=limit,
        now=now,
    )


async def sweep_expired_party_members(
    *,
    db: AsyncIOMotorDatabase,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> DeleteExpiredMembersResult:
    """Silently prunes expired temporary party members across all servers under per-party locks."""
    locks = _resolve_locks(party_locks)
    result = await delete_expired_members(db=db, now=now, party_locks=locks)
    if result.members_deleted > 0:
        logger.info(
            "Silently pruned %s expired temporary party member(s) across %s party(s)",
            result.members_deleted,
            result.parties_updated,
        )
    return result
