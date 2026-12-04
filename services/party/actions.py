import asyncio
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

import discord
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import (
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.errors import DatabaseUnavailableError, DuplicateRecordError, PartyCapacityError
from db.models import Party, PartyMember
from db.parties import (
    DEFAULT_PARTY_PAGE_SIZE,
    MAX_PARTY_AUTOCOMPLETE_RESULTS,
    DeleteExpiredMembersResult,
    PartyAutocompleteScope,
    PartyListEntry,
    PartyListPage,
    PartyMembersPage,
    add_party_members,
    create_party,
    create_party_member,
    delete_expired_members,
    delete_party,
    delete_party_member,
    get_party_autocomplete_candidates,
    get_party_by_alias,
    get_party_by_id,
    get_party_members_page,
    get_server_parties_page,
    update_party,
    update_party_host,
    update_party_member,
)
from db.parties.common import normalize_party_object_id, resolve_now
from db.parties.types import UNSET, UnsetType
from db.validators import (
    ensure_utc_datetime,
    validate_party_access,
    validate_party_category,
    validate_party_membership_type,
)
from services.common import authorize_server_admin, get_embed_color
from services.errors import AdminPermissionError
from services.party.errors import (
    AlreadyPartyMemberError,
    NotPartyMemberError,
    PartyAlreadyExistsError,
    PartyBotTargetError,
    PartyCapacityReachedError,
    PartyMemberNotFoundError,
    PartyNotFoundError,
    PartyPermissionError,
    PartyTargetNotMemberError,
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
from utils.user import is_bot_or_system_user, resolve_display_names

logger = logging.getLogger(__name__)

ANNOUNCE_IDEMPOTENCY_TTL: Final[timedelta] = timedelta(minutes=20)
ANNOUNCE_IDEMPOTENCY_MAXSIZE: Final[int] = 4096

PartyCommandScope = Literal["all", "member", "host_or_admin"]


class AnnounceIdempotencyCache:
    """Bounded in-memory TTL cache tracking executed mention announcements by `(server_id, message_id)`."""

    def __init__(
        self,
        *,
        ttl: timedelta = ANNOUNCE_IDEMPOTENCY_TTL,
        maxsize: int = ANNOUNCE_IDEMPOTENCY_MAXSIZE,
    ) -> None:
        if not isinstance(ttl, timedelta) or ttl <= timedelta(0):
            raise ValueError("ttl must be positive")
        if isinstance(maxsize, bool) or not isinstance(maxsize, int) or maxsize <= 0:
            raise ValueError("maxsize must be a positive integer")
        self.ttl = ttl
        self.maxsize = maxsize
        self._entries: OrderedDict[tuple[str, str], datetime] = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    @staticmethod
    def _resolve_now(*, now: datetime | None = None) -> datetime:
        return datetime.now(UTC) if now is None else ensure_utc_datetime(now)

    def _prune_expired(self, *, current_now: datetime) -> None:
        expired_keys = [key for key, expires_at in self._entries.items() if expires_at <= current_now]
        for key in expired_keys:
            del self._entries[key]

    def contains(self, key: tuple[str, str], *, now: datetime | None = None) -> bool:
        """Returns True when `key` was recorded within the active TTL window."""
        current_now = self._resolve_now(now=now)
        self._prune_expired(current_now=current_now)
        return key in self._entries

    def mark(self, key: tuple[str, str], *, now: datetime | None = None) -> None:
        """Records `key` as executed until `now + ttl`, evicting the oldest entry if full."""
        current_now = self._resolve_now(now=now)
        self._prune_expired(current_now=current_now)
        if key in self._entries:
            self._entries.move_to_end(key)
        self._entries[key] = current_now + self.ttl
        while len(self._entries) > self.maxsize:
            self._entries.popitem(last=False)

    def unmark(self, key: tuple[str, str]) -> bool:
        """Removes `key` from the cache if present, returning True when removed."""
        return self._entries.pop(key, None) is not None

    def clear(self) -> None:
        """Clears all cached idempotency keys."""
        self._entries.clear()


_DEFAULT_PARTY_LOCKS: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
_DEFAULT_ANNOUNCE_LOCKS: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()
_DEFAULT_ANNOUNCE_CACHE: AnnounceIdempotencyCache = AnnounceIdempotencyCache()


def clear_announce_idempotency_cache() -> None:
    """Clears the default announcement edit-idempotency cache."""
    _DEFAULT_ANNOUNCE_CACHE.clear()


def release_announce_idempotency(
    *,
    server_id: str,
    source_message_id: str,
    announce_cache: AnnounceIdempotencyCache | None = None,
) -> bool:
    """Removes a failed announcement's `(server_id, source_message_id)` idempotency key."""
    cache = _DEFAULT_ANNOUNCE_CACHE if announce_cache is None else announce_cache
    return cache.unmark((str(server_id), str(source_message_id)))


@dataclass(frozen=True, slots=True)
class CreatePartyResult:
    """Outcome of creating a new server party."""

    party: Party
    embed_color: int


@dataclass(frozen=True, slots=True)
class PartyEditContext:
    """Validated pre-modal snapshot for editing a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class EditPartyResult:
    """Outcome of editing party metadata."""

    previous: Party
    party: Party
    embed_color: int


@dataclass(frozen=True, slots=True)
class PartyJoinContext:
    """Validated pre-modal snapshot for joining a party."""

    party: Party


@dataclass(frozen=True, slots=True)
class JoinPartyResult:
    """Outcome of joining a party as a permanent or temporary member."""

    party: Party
    member: PartyMember
    became_host: bool
    embed_color: int


@dataclass(frozen=True, slots=True)
class PartySelfInfoResult:
    """Active caller membership details for `@bot party <alias> self` / `/party self`."""

    party: Party
    member: PartyMember
    is_host: bool
    embed_color: int


@dataclass(frozen=True, slots=True)
class UpdatePartySelfResult:
    """Outcome of updating caller's bio and/or upgrading `temporary` -> `permanent`."""

    party: Party
    member: PartyMember
    upgraded: bool
    bio_changed: bool
    changed: bool
    embed_color: int


@dataclass(frozen=True, slots=True)
class LeavePartyResult:
    """Outcome of a member leaving a party."""

    party: Party
    previous_host_id: str | None
    new_host_id: str | None
    host_reassigned: bool
    became_empty: bool
    is_private: bool
    embed_color: int


@dataclass(frozen=True, slots=True)
class AddPartyMembersOutcome:
    """Outcome of a host/admin adding one or more permanent members to a party."""

    party: Party
    added_user_ids: tuple[str, ...]
    skipped_user_ids: tuple[str, ...]
    previous_host_id: str | None
    new_host_id: str | None
    host_assigned: bool
    embed_color: int


@dataclass(frozen=True, slots=True)
class RemovePartyMemberResult:
    """Outcome of a host/admin removing a member from a party."""

    party: Party
    removed_user_id: str
    self_removed: bool
    previous_host_id: str | None
    new_host_id: str | None
    host_reassigned: bool
    became_empty: bool
    is_private: bool
    embed_color: int


@dataclass(frozen=True, slots=True)
class ReassignPartyHostResult:
    """Outcome of reassigning a party's host to an active member."""

    party: Party
    previous_host_id: str | None
    new_host_id: str
    changed: bool
    embed_color: int


@dataclass(frozen=True, slots=True)
class PartyDeleteContext:
    """Validated confirmation prompt context prior to deleting a party."""

    party: Party
    embed_color: int


@dataclass(frozen=True, slots=True)
class DeletePartyResult:
    """Outcome of deleting a party document."""

    party: Party
    embed_color: int


@dataclass(frozen=True, slots=True)
class PartyAnnounceResult:
    """Validated announcement payload and target member user IDs."""

    party: Party
    actor_id: str
    message: str
    member_user_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MentionPartyAnnounceResult:
    """Outcome of idempotent mention announcement preparation."""

    status: Literal["already_executed", "ready"]
    announcement: PartyAnnounceResult | None = None
    idempotency_key: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class PartyListViewData:
    """Loaded server party list page and theme color."""

    page: PartyListPage
    embed_color: int


@dataclass(frozen=True, slots=True)
class PartyInfoViewData:
    """Loaded party detail page, page-scoped display names, and theme color."""

    page: PartyMembersPage
    display_names: dict[str, str]
    embed_color: int


def _require_db(db: AsyncIOMotorDatabase | None) -> AsyncIOMotorDatabase:
    if db is None:
        raise DatabaseUnavailableError("Database handle is unavailable")
    return db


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


async def _ensure_host_or_admin(
    *,
    db: AsyncIOMotorDatabase,
    guild_id: int,
    party: Party,
    actor: discord.User | discord.Member,
    action: str,
) -> None:
    if party.host_id == str(actor.id):
        return
    if await _is_actor_server_admin(db=db, guild_id=guild_id, actor=actor):
        return
    raise PartyPermissionError(
        action=action,
        alias=party.alias,
        is_private_empty=(party.access == PartyAccess.PRIVATE and party.host_id is None),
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


def _was_host_reassigned(
    *,
    previous_host_id: str | None,
    new_host_id: str | None,
    departed_user_id: str,
) -> bool:
    return previous_host_id == departed_user_id and new_host_id is not None and new_host_id != departed_user_id


async def create_server_party(
    *,
    db: AsyncIOMotorDatabase | None,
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
    """Validates inputs and creates a new server party with `creator_id` as initial host."""
    database = _require_db(db)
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
                db=database,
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

    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return CreatePartyResult(party=party, embed_color=embed_color)


async def prepare_party_edit(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyEditContext:
    """Loads a party and verifies host/admin permission prior to opening the Edit Party modal."""
    database = _require_db(db)
    party = await _load_party_by_id_or_alias(
        db=database,
        server_id=str(guild_id),
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    )
    await _ensure_host_or_admin(db=database, guild_id=guild_id, party=party, actor=actor, action="edit")
    return PartyEditContext(party=party)


async def edit_server_party(
    *,
    db: AsyncIOMotorDatabase | None,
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
    """Validates updated metadata, enforces host/admin access, and atomically updates the party."""
    database = _require_db(db)
    validated_name = UNSET if isinstance(name, UnsetType) else validate_party_name(name=name)
    validated_alias = UNSET if isinstance(alias, UnsetType) else validate_party_alias(alias=alias)
    validated_category = UNSET if isinstance(category, UnsetType) else validate_party_category(category)
    validated_access = UNSET if isinstance(access, UnsetType) else validate_party_access(access)
    validated_description = (
        UNSET if isinstance(description, UnsetType) else validate_party_description(description=description)
    )

    server_id = str(guild_id)
    async with _acquire_locked_party(
        db=database,
        server_id=server_id,
        party_id=party_id,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, _, previous, locked_now):
        await _ensure_host_or_admin(db=database, guild_id=guild_id, party=previous, actor=actor, action="edit")
        try:
            updated = await update_party(
                db=database,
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

    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return EditPartyResult(previous=previous, party=updated, embed_color=embed_color)


async def prepare_party_join(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyJoinContext:
    """Validates join eligibility (`public` or admin for `private`, non-member, capacity) before opening Join modal."""
    database = _require_db(db)
    party = await _load_party_by_id_or_alias(
        db=database,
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
        db=database,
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
    db: AsyncIOMotorDatabase | None,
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
    """Validates join parameters and adds the caller to a party (recovering host if empty)."""
    database = _require_db(db)
    validated_type = validate_party_membership_type(membership_type)
    validated_bio = validate_party_bio(bio=bio)
    duration = (
        validate_party_duration(raw_duration=raw_duration) if validated_type == PartyMembershipType.TEMPORARY else None
    )

    server_id = str(guild_id)
    actor_id_str = str(actor.id)
    async with _acquire_locked_party(
        db=database,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        if _find_member(party=party, user_id=actor_id_str) is not None:
            raise AlreadyPartyMemberError(alias=party.alias, user_id=actor_id_str)
        if party.access == PartyAccess.PRIVATE and not await _is_actor_server_admin(
            db=database,
            guild_id=guild_id,
            actor=actor,
        ):
            raise PrivatePartyJoinError(alias=party.alias)

        was_empty = len(party.members) == 0
        expires_at = compute_temp_member_expires_at(duration=duration, now=locked_now) if duration is not None else None
        try:
            updated = await create_party_member(
                db=database,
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
    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return JoinPartyResult(
        party=updated,
        member=joined_member,
        became_host=was_empty and updated.host_id == actor_id_str,
        embed_color=embed_color,
    )


async def get_party_self_info(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor_id: int,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartySelfInfoResult:
    """Loads caller's active membership entry for `<alias>` (after lazy expiration cleanup)."""
    database = _require_db(db)
    party = await _load_party_by_id_or_alias(
        db=database,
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
    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return PartySelfInfoResult(
        party=party,
        member=member,
        is_host=(party.host_id == actor_id_str),
        embed_color=embed_color,
    )


async def update_party_self_info(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor_id: int,
    party_id: ObjectId | str,
    bio: str | UnsetType | None = UNSET,
    upgrade_to_permanent: bool = False,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> UpdatePartySelfResult:
    """Updates caller's bio and/or upgrades `temporary` membership to `permanent`."""
    database = _require_db(db)
    validated_bio = UNSET if isinstance(bio, UnsetType) else validate_party_bio(bio=bio)
    server_id = str(guild_id)
    actor_id_str = str(actor_id)

    async with _acquire_locked_party(
        db=database,
        server_id=server_id,
        party_id=party_id,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, _, party, locked_now):
        existing_member = _find_member(party=party, user_id=actor_id_str)
        if existing_member is None:
            raise NotPartyMemberError(alias=party.alias, user_id=actor_id_str, action="self")

        result = await update_party_member(
            db=database,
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
    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return UpdatePartySelfResult(
        party=result.party,
        member=updated_member,
        upgraded=result.upgraded,
        bio_changed=bio_changed,
        changed=result.upgraded or bio_changed,
        embed_color=embed_color,
    )


async def leave_server_party(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor_id: int,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> LeavePartyResult:
    """Removes caller from a party, auto-reassigning host or keeping empty party alive."""
    database = _require_db(db)
    server_id = str(guild_id)
    actor_id_str = str(actor_id)

    async with _acquire_locked_party(
        db=database,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        if _find_member(party=party, user_id=actor_id_str) is None:
            raise NotPartyMemberError(alias=party.alias, user_id=actor_id_str, action="leave")

        result = await delete_party_member(
            db=database,
            party_id=party_oid,
            server_id=server_id,
            user_id=actor_id_str,
            now=locked_now,
        )
        if result is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))
        if not result.deleted:
            raise NotPartyMemberError(alias=result.party.alias, user_id=actor_id_str, action="leave")

    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return LeavePartyResult(
        party=result.party,
        previous_host_id=result.previous_host_id,
        new_host_id=result.new_host_id,
        host_reassigned=_was_host_reassigned(
            previous_host_id=result.previous_host_id,
            new_host_id=result.new_host_id,
            departed_user_id=actor_id_str,
        ),
        became_empty=len(result.party.members) == 0,
        is_private=(result.party.access == PartyAccess.PRIVATE),
        embed_color=embed_color,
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
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor: discord.User | discord.Member,
    targets: Sequence[discord.Member],
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> AddPartyMembersOutcome:
    """Adds one or more guild members as permanent members (host or server admin only)."""
    database = _require_db(db)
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
        db=database,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        await _ensure_host_or_admin(db=database, guild_id=guild_id, party=party, actor=actor, action="add")
        previous_host_id = party.host_id
        was_empty = len(party.members) == 0
        try:
            result = await add_party_members(
                db=database,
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

    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return AddPartyMembersOutcome(
        party=result.party,
        added_user_ids=result.added_user_ids,
        skipped_user_ids=result.skipped_user_ids,
        previous_host_id=previous_host_id,
        new_host_id=result.party.host_id,
        host_assigned=was_empty and result.party.host_id is not None,
        embed_color=embed_color,
    )


async def remove_member_from_party(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor: discord.User | discord.Member,
    target: discord.User | discord.Member | None = None,
    target_user_id: int | None = None,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> RemovePartyMemberResult:
    """Removes a member (including departed guild members) from a party (host or server admin only)."""
    database = _require_db(db)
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
        db=database,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        await _ensure_host_or_admin(db=database, guild_id=guild_id, party=party, actor=actor, action="remove")
        if _find_member(party=party, user_id=target_id_str) is None:
            raise PartyTargetNotMemberError(alias=party.alias, user_id=target_id_str, action="remove")

        result = await delete_party_member(
            db=database,
            party_id=party_oid,
            server_id=server_id,
            user_id=target_id_str,
            now=locked_now,
        )
        if result is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))
        if not result.deleted:
            raise PartyTargetNotMemberError(alias=result.party.alias, user_id=target_id_str, action="remove")

    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return RemovePartyMemberResult(
        party=result.party,
        removed_user_id=target_id_str,
        self_removed=(target_id_str == str(actor.id)),
        previous_host_id=result.previous_host_id,
        new_host_id=result.new_host_id,
        host_reassigned=_was_host_reassigned(
            previous_host_id=result.previous_host_id,
            new_host_id=result.new_host_id,
            departed_user_id=target_id_str,
        ),
        became_empty=len(result.party.members) == 0,
        is_private=(result.party.access == PartyAccess.PRIVATE),
        embed_color=embed_color,
    )


async def reassign_party_host(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor: discord.User | discord.Member,
    target: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> ReassignPartyHostResult:
    """Reassigns the party host to an existing active member (host or server admin only)."""
    database = _require_db(db)
    if is_bot_or_system_user(target):
        raise PartyBotTargetError.from_user(user=target, action="host")

    server_id = str(guild_id)
    target_id_str = str(target.id)
    async with _acquire_locked_party(
        db=database,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, locked_now):
        await _ensure_host_or_admin(db=database, guild_id=guild_id, party=party, actor=actor, action="host")
        result = await update_party_host(
            db=database,
            party_id=party_oid,
            server_id=server_id,
            new_host_id=target_id_str,
            now=locked_now,
        )
        if result is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))
        if not result.target_is_member:
            raise PartyTargetNotMemberError(alias=result.party.alias, user_id=target_id_str, action="host")

    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return ReassignPartyHostResult(
        party=result.party,
        previous_host_id=result.previous_host_id,
        new_host_id=target_id_str,
        changed=result.changed,
        embed_color=embed_color,
    )


async def prepare_party_delete(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyDeleteContext:
    """Loads a party and verifies host/admin permission prior to delete confirmation."""
    database = _require_db(db)
    party = await _load_party_by_id_or_alias(
        db=database,
        server_id=str(guild_id),
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    )
    await _ensure_host_or_admin(db=database, guild_id=guild_id, party=party, actor=actor, action="delete")
    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return PartyDeleteContext(party=party, embed_color=embed_color)


async def delete_server_party(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor: discord.User | discord.Member,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> DeletePartyResult:
    """Verifies host/admin access and deletes a party document."""
    database = _require_db(db)
    server_id = str(guild_id)
    async with _acquire_locked_party(
        db=database,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        party_locks=party_locks,
        now=now,
    ) as (party_oid, expected_alias, party, _):
        await _ensure_host_or_admin(db=database, guild_id=guild_id, party=party, actor=actor, action="delete")
        deleted = await delete_party(db=database, party_id=party_oid, server_id=server_id)
        if deleted is None:
            raise PartyNotFoundError(alias=expected_alias, party_id=str(party_oid))

    embed_color = await get_embed_color(db=database, guild_id=guild_id)
    return DeletePartyResult(party=deleted, embed_color=embed_color)


async def prepare_party_announce(
    *,
    db: AsyncIOMotorDatabase | None,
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
    database = _require_db(db)
    normalized_alias = validate_party_alias(alias=alias)
    sanitized_message = validate_party_announcement(
        message=message,
        guild=guild,
        role_mentions=role_mentions,
    )
    party = await _load_party_by_id_or_alias(
        db=database,
        server_id=str(guild_id),
        alias=normalized_alias,
        party_locks=party_locks,
        now=now,
    )
    actor_id_str = str(actor_id)
    if _find_member(party=party, user_id=actor_id_str) is None:
        raise NotPartyMemberError(alias=party.alias, user_id=actor_id_str, action="announce")

    member_user_ids = tuple(member.user_id for member in party.members)
    return PartyAnnounceResult(
        party=party,
        actor_id=actor_id_str,
        message=sanitized_message,
        member_user_ids=member_user_ids,
    )


async def prepare_mention_party_announce(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    actor_id: int,
    source_message_id: int | str,
    alias: str,
    message: str | None,
    guild: discord.Guild | None = None,
    role_mentions: Sequence[discord.Role] = (),
    announce_cache: AnnounceIdempotencyCache | None = None,
    announce_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> MentionPartyAnnounceResult:
    """Enforces 20-minute TTL `(server_id, source_message_id)` edit idempotency for mention announcements."""
    database = _require_db(db)
    cache = _DEFAULT_ANNOUNCE_CACHE if announce_cache is None else announce_cache
    locks = _DEFAULT_ANNOUNCE_LOCKS if announce_locks is None else announce_locks
    key = (str(guild_id), str(source_message_id))

    async with locks.acquire(key):
        if cache.contains(key, now=now):
            return MentionPartyAnnounceResult(status="already_executed")
        announcement = await prepare_party_announce(
            db=database,
            guild_id=guild_id,
            actor_id=actor_id,
            alias=alias,
            message=message,
            guild=guild,
            role_mentions=role_mentions,
            party_locks=party_locks,
            now=now,
        )
        cache.mark(key, now=now)
        return MentionPartyAnnounceResult(
            status="ready",
            announcement=announcement,
            idempotency_key=key,
        )


async def load_server_parties_page(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    now: datetime | None = None,
) -> PartyListViewData:
    """Loads one alphabetical page of server parties and the server's configured theme color."""
    database = _require_db(db)
    list_page, embed_color = await asyncio.gather(
        get_server_parties_page(
            db=database,
            server_id=str(guild_id),
            page=page,
            page_size=page_size,
            now=now,
        ),
        get_embed_color(db=database, guild_id=guild_id),
    )
    return PartyListViewData(page=list_page, embed_color=embed_color)


async def load_party_members_page(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    alias: str | None = None,
    party_id: ObjectId | str | None = None,
    page: int = 0,
    page_size: int = DEFAULT_PARTY_PAGE_SIZE,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> PartyInfoViewData:
    """Loads one 25-member party roster page and resolves display names only for that page."""
    database = _require_db(db)
    server_id = str(guild_id)
    party_oid, not_found_alias, _ = await _resolve_party_id(
        db=database,
        server_id=server_id,
        party_id=party_id,
        alias=alias,
        delete_expired_on_alias=False,
        now=now,
    )
    locks = _resolve_locks(party_locks)

    members_page, embed_color = await asyncio.gather(
        get_party_members_page(
            db=database,
            party_id=party_oid,
            server_id=server_id,
            page=page,
            page_size=page_size,
            now=now,
            party_locks=locks,
        ),
        get_embed_color(db=database, guild_id=guild_id),
    )
    if members_page is None:
        raise PartyNotFoundError(
            alias=not_found_alias,
            party_id=None if not_found_alias is not None else str(party_oid),
        )

    target_user_ids = [member.user_id for member in members_page.members]
    if members_page.host_id is not None:
        target_user_ids.append(members_page.host_id)
    display_names = await resolve_display_names(
        guild=guild,
        bot=bot,
        user_ids=target_user_ids,
    )
    return PartyInfoViewData(
        page=members_page,
        display_names=display_names,
        embed_color=embed_color,
    )


async def load_party_autocomplete_candidates(
    *,
    db: AsyncIOMotorDatabase | None,
    guild_id: int,
    user: discord.User | discord.Member,
    scope: PartyCommandScope = "all",
    prefix: str = "",
    limit: int = MAX_PARTY_AUTOCOMPLETE_RESULTS,
    now: datetime | None = None,
) -> list[PartyListEntry]:
    """Returns up to 25 matching parties filtered by command permission scope."""
    database = _require_db(db)
    if scope == "host_or_admin":
        is_admin = await _is_actor_server_admin(db=database, guild_id=guild_id, actor=user)
        db_scope: PartyAutocompleteScope = "all" if is_admin else "host"
    elif scope in {"all", "member"}:
        db_scope = scope
    else:
        raise ValueError(f"Unsupported autocomplete scope {scope!r}")

    return await get_party_autocomplete_candidates(
        db=database,
        server_id=str(guild_id),
        prefix=prefix,
        scope=db_scope,
        user_id=str(user.id),
        limit=limit,
        now=now,
    )


async def sweep_expired_party_members(
    *,
    db: AsyncIOMotorDatabase | None,
    party_locks: KeyedAsyncLock[tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> DeleteExpiredMembersResult:
    """Silently prunes expired temporary party members across all servers under per-party locks."""
    database = _require_db(db)
    locks = _resolve_locks(party_locks)
    result = await delete_expired_members(db=database, now=now, party_locks=locks)
    if result.members_deleted > 0:
        logger.info(
            "Silently pruned %s expired temporary party member(s) across %s party(s)",
            result.members_deleted,
            result.parties_updated,
        )
    return result
