from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import discord
import pytest

from data.common.errors import (
    DuplicateRecordError,
    PartyCapacityError,
    PartyChannelAlreadyAssignedError,
    PartyLeaderCapacityError,
)
from data.common.pagination import compute_page_bounds
from data.common.types import SnowflakeInput, UUIDInput
from data.party.constants import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyKind,
    PartyMembershipType,
)
from data.party.models import Party, PartyMember
from data.party.types import (
    CreatePartyLeadersResult,
    CreatePartyMemberInput,
    CreatePartyMembersResult,
    DeleteExpiredPartyMembersResult,
    DeletePartyLeadersResult,
    DeletePartyMemberResult,
    ExpiredPartyMembers,
    MovePartyMemberResult,
    PartyListEntry,
    PartyListPage,
    PartyMembershipUpdate,
    PartyMembersPage,
    PartyRoleSnapshot,
    PartySummary,
    PermanentMembership,
    TemporaryMembership,
    UpdatePartyMemberResult,
    UpdatePartyResult,
)
from data.server_config.constants import EmbedColor
from data.server_config.models import ServerConfig
from services.context import GuildContext
from services.party.types import PartyActionContext
from tests.factories import make_party, make_party_member, make_server_config
from utils.lock import KeyedAsyncLock
from utils.types import UNSET, UnsetType

GUILD_ID = 111000000000000001
OTHER_GUILD_ID = 111000000000000002
ADMIN_ROLE_ID = 999000000000000001
LEADER_ID = 200000000000000001
USER_2_ID = 200000000000000002
USER_3_ID = 200000000000000003
USER_4_ID = 200000000000000004
ADMIN_ID = 300000000000000001
BOT_ID = 400000000000000001
DEPARTED_ID = 500000000000000001


def _to_int(value: SnowflakeInput) -> int:
    return int(value)


def _to_uuid(value: UUIDInput) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _is_expired(member: PartyMember, curr_time: datetime) -> bool:
    return (
        member.membership_type == PartyMembershipType.TEMPORARY
        and member.expires_at is not None
        and member.expires_at <= curr_time
    )


def _clone_party(party: Party, *, include_expired: bool = True, curr_time: datetime | None = None) -> Party:
    members = party.members
    if not include_expired and curr_time is not None:
        members = [m for m in members if not _is_expired(m, curr_time)]
    return make_party(
        id=party.id,
        server_id=party.server_id,
        name=party.name,
        alias=party.alias,
        category=party.category,
        access=party.access,
        party_kind=party.party_kind,
        description=party.description,
        role_id=party.role_id,
        channel_id=party.channel_id,
        created_by=party.created_by,
        leader_ids=tuple(party.leader_ids),
        members=tuple(
            make_party_member(
                party_id=party.id,
                user_id=m.user_id,
                membership_type=m.membership_type,
                bio=m.bio,
                joined_at=m.joined_at,
                expires_at=m.expires_at,
            )
            for m in members
        ),
        created_at=party.created_at,
        updated_at=party.updated_at,
    )


def _filter_expired_entries(
    *,
    entries: Sequence[ExpiredPartyMembers],
    exclude_user_ids: set[int],
) -> tuple[ExpiredPartyMembers, ...]:
    if not entries or not exclude_user_ids:
        return tuple(entries)
    filtered: list[ExpiredPartyMembers] = []
    for entry in entries:
        remaining = tuple(uid for uid in entry.user_ids if uid not in exclude_user_ids)
        if remaining:
            filtered.append(
                ExpiredPartyMembers(
                    server_id=entry.server_id,
                    party_id=entry.party_id,
                    alias=entry.alias,
                    role_id=entry.role_id,
                    user_ids=remaining,
                )
            )
    return tuple(filtered)


class InMemoryPartyDataStore:
    """In-memory fake implementing `data.server_config` and `data.party` interfaces for service unit tests."""

    def __init__(
        self,
        *,
        admin_role_ids: tuple[int, ...] | list[int] | None = None,
        party_divider_role_id: int | None = None,
    ) -> None:
        self.parties: dict[UUID, Party] = {}
        self.server_configs: dict[int, ServerConfig] = {}
        self.get_party_calls: list[dict[str, Any]] = []
        self.get_parties_calls: list[dict[str, Any]] = []
        self.get_party_summary_calls: list[dict[str, Any]] = []
        self.get_party_members_calls: list[dict[str, Any]] = []
        self.reset(admin_role_ids=admin_role_ids, party_divider_role_id=party_divider_role_id)

    def reset(
        self,
        *,
        admin_role_ids: tuple[int, ...] | list[int] | None = None,
        party_divider_role_id: int | None = None,
    ) -> None:
        self.parties.clear()
        self.server_configs.clear()
        self.get_party_calls.clear()
        self.get_parties_calls.clear()
        self.get_party_summary_calls.clear()
        self.get_party_members_calls.clear()
        self.server_configs[GUILD_ID] = make_server_config(
            server_id=GUILD_ID,
            embed_color=EmbedColor.PINK,
            admin_role_ids=(ADMIN_ROLE_ID,) if admin_role_ids is None else tuple(admin_role_ids),
            party_divider_role_id=party_divider_role_id,
        )

    def set_server_config(self, config: ServerConfig) -> None:
        self.server_configs[config.server_id] = config

    def _find_party(
        self,
        *,
        server_id: int | None,
        party_id: UUID | None,
        alias: str | None,
    ) -> Party | None:
        if party_id is not None:
            party = self.parties.get(party_id)
            if party is None:
                return None
            if server_id is not None and party.server_id != server_id:
                return None
            return party
        if alias is not None:
            lowered = alias.lower()
            for party in self.parties.values():
                if (server_id is None or party.server_id == server_id) and party.alias.lower() == lowered:
                    return party
        return None

    def _prune_party(self, *, party: Party, curr_time: datetime) -> tuple[ExpiredPartyMembers, ...]:
        expired_ids: list[int] = []
        kept_members: list[PartyMember] = []
        for member in party.members:
            if _is_expired(member, curr_time):
                expired_ids.append(member.user_id)
            else:
                kept_members.append(member)
        if not expired_ids:
            return ()
        party.members = kept_members
        party.updated_at = curr_time
        return (
            ExpiredPartyMembers(
                server_id=party.server_id,
                party_id=party.id,
                alias=party.alias,
                role_id=party.role_id,
                user_ids=tuple(expired_ids),
            ),
        )

    async def get_server_config(
        self,
        *,
        server_id: SnowflakeInput,
        use_cache: bool = True,
    ) -> ServerConfig:
        del use_cache
        sid = _to_int(server_id)
        stored = self.server_configs.get(sid)
        if stored is not None:
            return stored
        return make_server_config(server_id=sid)

    async def get_party(
        self,
        *,
        curr_time: datetime,
        server_id: SnowflakeInput | None = None,
        party_id: UUIDInput | None = None,
        alias: str | None = None,
        include_expired: bool = False,
    ) -> Party | None:
        self.get_party_calls.append(
            {
                "server_id": server_id,
                "party_id": party_id,
                "alias": alias,
                "include_expired": include_expired,
            }
        )
        sid = _to_int(server_id) if server_id is not None else None
        pid = _to_uuid(party_id) if party_id is not None else None
        found = self._find_party(server_id=sid, party_id=pid, alias=alias)
        if found is None:
            return None
        return _clone_party(found, include_expired=include_expired, curr_time=curr_time)

    async def get_parties(
        self,
        *,
        server_id: SnowflakeInput,
        curr_time: datetime,
        page: int = 0,
        page_size: int = DEFAULT_PARTY_PAGE_SIZE,
        categories: Sequence[PartyCategory | str] | None = None,
        alias_prefix: str = "",
        exclude_alias: str | None = None,
        member_user_id: SnowflakeInput | None = None,
        leader_user_id: SnowflakeInput | None = None,
        party_kind: PartyKind | str | None = PartyKind.STANDARD,
    ) -> PartyListPage:
        self.get_parties_calls.append(
            {
                "server_id": server_id,
                "page": page,
                "page_size": page_size,
                "categories": categories,
                "alias_prefix": alias_prefix,
                "exclude_alias": exclude_alias,
                "member_user_id": member_user_id,
                "leader_user_id": leader_user_id,
                "party_kind": party_kind,
            }
        )
        sid = _to_int(server_id)
        if categories == []:
            return PartyListPage(entries=(), page=0, page_size=page_size, total_count=0, total_pages=1)
        category_set = {PartyCategory(c) for c in categories} if categories is not None else None
        kind_filter = PartyKind(party_kind) if party_kind is not None else None
        prefix_lower = alias_prefix.strip().lower()
        exclude_lower = exclude_alias.strip().lower() if exclude_alias is not None else None
        member_uid = _to_int(member_user_id) if member_user_id is not None else None
        leader_uid = _to_int(leader_user_id) if leader_user_id is not None else None

        matching: list[Party] = []
        for party in self.parties.values():
            if party.server_id != sid:
                continue
            if kind_filter is not None and party.party_kind != kind_filter:
                continue
            if category_set is not None and party.category not in category_set:
                continue
            if prefix_lower and not party.alias.lower().startswith(prefix_lower):
                continue
            if exclude_lower is not None and party.alias.lower() == exclude_lower:
                continue
            active_ids = {m.user_id for m in party.members if not _is_expired(m, curr_time)}
            if member_uid is not None and member_uid not in active_ids:
                continue
            if leader_uid is not None and leader_uid not in party.leader_ids:
                continue
            matching.append(party)

        matching.sort(key=lambda p: p.alias)
        bounds = compute_page_bounds(total_count=len(matching), page=page, page_size=page_size)
        sliced = matching[bounds.offset : bounds.offset + bounds.page_size]
        entries = tuple(
            PartyListEntry(
                party_id=p.id,
                server_id=p.server_id,
                name=p.name,
                alias=p.alias,
                category=p.category,
                access=p.access,
                member_count=sum(1 for m in p.members if not _is_expired(m, curr_time)),
                leader_ids=tuple(p.leader_ids),
            )
            for p in sliced
        )
        return PartyListPage(
            entries=entries,
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    async def get_party_summary(
        self,
        *,
        server_id: SnowflakeInput,
        curr_time: datetime,
        party_id: UUIDInput | None = None,
        alias: str | None = None,
    ) -> PartySummary | None:
        self.get_party_summary_calls.append(
            {
                "server_id": server_id,
                "party_id": party_id,
                "alias": alias,
            }
        )
        sid = _to_int(server_id)
        pid = _to_uuid(party_id) if party_id is not None else None
        party = self._find_party(server_id=sid, party_id=pid, alias=alias)
        if party is None:
            return None
        active_count = sum(1 for m in party.members if not _is_expired(m, curr_time))
        return PartySummary(
            party_id=party.id,
            server_id=party.server_id,
            name=party.name,
            alias=party.alias,
            category=party.category,
            access=party.access,
            description=party.description,
            leader_ids=tuple(party.leader_ids),
            member_count=active_count,
            role_id=party.role_id,
            channel_id=party.channel_id,
            party_kind=party.party_kind,
        )

    async def get_party_members(
        self,
        *,
        server_id: SnowflakeInput,
        curr_time: datetime,
        party_id: UUIDInput | None = None,
        alias: str | None = None,
        page: int = 0,
        page_size: int = DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
        include_expired: bool = False,
        leaders_first: bool = True,
    ) -> PartyMembersPage | None:
        self.get_party_members_calls.append(
            {
                "server_id": server_id,
                "party_id": party_id,
                "alias": alias,
                "page": page,
                "page_size": page_size,
                "include_expired": include_expired,
                "leaders_first": leaders_first,
            }
        )
        sid = _to_int(server_id)
        pid = _to_uuid(party_id) if party_id is not None else None
        party = self._find_party(server_id=sid, party_id=pid, alias=alias)
        if party is None:
            return None
        members = [m for m in party.members if include_expired or not _is_expired(m, curr_time)]
        leader_set = set(party.leader_ids)
        if leaders_first:
            members.sort(key=lambda m: (0 if m.user_id in leader_set else 1, m.joined_at, m.user_id))
        else:
            members.sort(key=lambda m: (m.joined_at, m.user_id))

        bounds = compute_page_bounds(total_count=len(members), page=page, page_size=page_size)
        sliced = tuple(
            make_party_member(
                party_id=party.id,
                user_id=m.user_id,
                membership_type=m.membership_type,
                bio=m.bio,
                joined_at=m.joined_at,
                expires_at=m.expires_at,
            )
            for m in members[bounds.offset : bounds.offset + bounds.page_size]
        )
        return PartyMembersPage(
            members=sliced,
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    async def get_party_role_snapshot(
        self,
        *,
        party_id: UUIDInput,
        server_id: SnowflakeInput,
        curr_time: datetime,
        user_ids: Sequence[SnowflakeInput] | None = None,
    ) -> PartyRoleSnapshot | None:
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        party = self._find_party(server_id=sid, party_id=pid, alias=None)
        if party is None:
            return None
        active_ids = {m.user_id for m in party.members if not _is_expired(m, curr_time)}
        if user_ids is not None:
            target_set = {_to_int(uid) for uid in user_ids}
            active_ids &= target_set
        return PartyRoleSnapshot(
            alias=party.alias,
            role_id=party.role_id,
            active_member_ids=frozenset(active_ids),
            party_kind=PartyKind(party.party_kind),
        )

    def _find_party_by_channel(
        self,
        *,
        server_id: int,
        channel_id: int,
        exclude_party_id: UUID | None = None,
    ) -> Party | None:
        for party in self.parties.values():
            if (
                party.server_id == server_id
                and party.channel_id == channel_id
                and (exclude_party_id is None or party.id != exclude_party_id)
            ):
                return party
        return None

    async def create_party(
        self,
        *,
        server_id: SnowflakeInput,
        name: str,
        alias: str,
        category: PartyCategory | str,
        creator_id: SnowflakeInput,
        curr_time: datetime,
        access: PartyAccess | str = PartyAccess.PUBLIC,
        description: str | None = None,
        creator_bio: str | None = None,
        role_id: SnowflakeInput | None = None,
        channel_id: SnowflakeInput | None = None,
    ) -> Party:
        sid = _to_int(server_id)
        cid = _to_int(creator_id)
        normalized_alias = alias.strip().lower()
        if self._find_party(server_id=sid, party_id=None, alias=normalized_alias) is not None:
            raise DuplicateRecordError(f"Party alias {normalized_alias!r} already exists")
        normalized_channel_id = _to_int(channel_id) if channel_id is not None else None
        if normalized_channel_id is not None:
            conflict = self._find_party_by_channel(server_id=sid, channel_id=normalized_channel_id)
            if conflict is not None:
                raise PartyChannelAlreadyAssignedError(
                    channel_id=normalized_channel_id,
                    owner_alias=conflict.alias,
                )
        pid = uuid4()
        creator_member = make_party_member(
            party_id=pid,
            user_id=cid,
            membership_type=PartyMembershipType.PERMANENT,
            bio=creator_bio,
            joined_at=curr_time,
        )
        party = make_party(
            id=pid,
            server_id=sid,
            name=name,
            alias=normalized_alias,
            category=PartyCategory(category),
            access=PartyAccess(access),
            description=description,
            role_id=_to_int(role_id) if role_id is not None else None,
            channel_id=normalized_channel_id,
            created_by=cid,
            leader_ids=(cid,),
            members=(creator_member,),
            created_at=curr_time,
            updated_at=curr_time,
        )
        self.parties[pid] = party
        return _clone_party(party)

    async def update_party(
        self,
        *,
        party_id: UUIDInput,
        server_id: SnowflakeInput,
        curr_time: datetime,
        name: str | UnsetType = UNSET,
        alias: str | UnsetType = UNSET,
        category: PartyCategory | str | UnsetType = UNSET,
        access: PartyAccess | str | UnsetType = UNSET,
        description: str | UnsetType | None = UNSET,
        role_id: SnowflakeInput | UnsetType | None = UNSET,
        channel_id: SnowflakeInput | UnsetType | None = UNSET,
    ) -> UpdatePartyResult | None:
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        party = self._find_party(server_id=sid, party_id=pid, alias=None)
        if party is None:
            return None
        expired = self._prune_party(party=party, curr_time=curr_time)

        if not isinstance(alias, UnsetType):
            normalized_alias = alias.strip().lower()
            existing = self._find_party(server_id=sid, party_id=None, alias=normalized_alias)
            if existing is not None and existing.id != party.id:
                raise DuplicateRecordError(f"Party alias {normalized_alias!r} already exists")
            party.alias = normalized_alias
        if not isinstance(name, UnsetType):
            party.name = name
        if not isinstance(category, UnsetType):
            party.category = PartyCategory(category)
        if not isinstance(access, UnsetType):
            party.access = PartyAccess(access)
        if not isinstance(description, UnsetType):
            party.description = description
        if not isinstance(role_id, UnsetType):
            party.role_id = _to_int(role_id) if role_id is not None else None
        if not isinstance(channel_id, UnsetType):
            normalized_channel_id = _to_int(channel_id) if channel_id is not None else None
            if normalized_channel_id is not None:
                conflict = self._find_party_by_channel(
                    server_id=sid,
                    channel_id=normalized_channel_id,
                    exclude_party_id=party.id,
                )
                if conflict is not None:
                    raise PartyChannelAlreadyAssignedError(
                        channel_id=normalized_channel_id,
                        owner_alias=conflict.alias,
                    )
            party.channel_id = normalized_channel_id
        party.updated_at = curr_time
        return UpdatePartyResult(party=_clone_party(party), expired_entries=expired)

    async def delete_party(
        self,
        *,
        party_id: UUIDInput,
        server_id: SnowflakeInput,
    ) -> Party | None:
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        party = self._find_party(server_id=sid, party_id=pid, alias=None)
        if party is None:
            return None
        del self.parties[pid]
        return _clone_party(party)

    async def create_party_members(
        self,
        *,
        party_id: UUIDInput,
        server_id: SnowflakeInput,
        members: Sequence[CreatePartyMemberInput],
        curr_time: datetime,
    ) -> CreatePartyMembersResult | None:
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        party = self._find_party(server_id=sid, party_id=pid, alias=None)
        if party is None:
            return None
        expired = self._prune_party(party=party, curr_time=curr_time)

        deduped_items: dict[int, CreatePartyMemberInput] = {}
        for item in members:
            uid = _to_int(item.user_id)
            if uid not in deduped_items:
                deduped_items[uid] = item

        active_ids = {m.user_id for m in party.members}
        to_create = [item for uid, item in deduped_items.items() if uid not in active_ids]
        skipped_ids = tuple(uid for uid in deduped_items if uid in active_ids)

        if to_create and len(active_ids) + len(to_create) > PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(active_ids),
                requested_count=len(to_create),
            )

        created_ids: list[int] = []
        for item in to_create:
            uid = _to_int(item.user_id)
            created_ids.append(uid)
            party.members.append(
                make_party_member(
                    party_id=party.id,
                    user_id=uid,
                    membership_type=PartyMembershipType(item.membership_type),
                    bio=item.bio,
                    joined_at=curr_time,
                    expires_at=item.expires_at,
                )
            )
        if created_ids:
            party.updated_at = curr_time

        filtered_expired = _filter_expired_entries(entries=expired, exclude_user_ids=set(created_ids))
        return CreatePartyMembersResult(
            party=_clone_party(party),
            created_user_ids=tuple(created_ids),
            skipped_user_ids=skipped_ids,
            expired_entries=filtered_expired,
        )

    async def update_party_member(
        self,
        *,
        party_id: UUIDInput,
        server_id: SnowflakeInput,
        user_id: SnowflakeInput,
        curr_time: datetime,
        membership: PartyMembershipUpdate | UnsetType = UNSET,
        bio: str | UnsetType | None = UNSET,
    ) -> UpdatePartyMemberResult | None:
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        uid = _to_int(user_id)
        party = self._find_party(server_id=sid, party_id=pid, alias=None)
        if party is None:
            return None
        expired = self._prune_party(party=party, curr_time=curr_time)

        target = next((m for m in party.members if m.user_id == uid), None)
        if target is None:
            return UpdatePartyMemberResult(party=_clone_party(party), found=False, expired_entries=expired)

        changed = False
        if not isinstance(membership, UnsetType):
            if isinstance(membership, PermanentMembership):
                target.membership_type = PartyMembershipType.PERMANENT
                target.expires_at = None
                changed = True
            elif isinstance(membership, TemporaryMembership):
                if target.joined_at is not None and membership.expires_at <= target.joined_at:
                    raise ValueError("expires_at must be after joined_at")
                target.membership_type = PartyMembershipType.TEMPORARY
                target.expires_at = membership.expires_at
                changed = True
        if not isinstance(bio, UnsetType):
            target.bio = bio
            changed = True
        if changed:
            party.updated_at = curr_time

        return UpdatePartyMemberResult(party=_clone_party(party), found=True, expired_entries=expired)

    async def delete_party_member(
        self,
        *,
        party_id: UUIDInput,
        server_id: SnowflakeInput,
        user_id: SnowflakeInput,
        curr_time: datetime,
    ) -> DeletePartyMemberResult | None:
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        uid = _to_int(user_id)
        party = self._find_party(server_id=sid, party_id=pid, alias=None)
        if party is None:
            return None
        expired = self._prune_party(party=party, curr_time=curr_time)

        before = len(party.members)
        party.members = [m for m in party.members if m.user_id != uid]
        deleted = len(party.members) < before
        if deleted:
            party.updated_at = curr_time
        return DeletePartyMemberResult(party=_clone_party(party), deleted=deleted, expired_entries=expired)

    async def create_party_leaders(
        self,
        *,
        party_id: UUIDInput,
        server_id: SnowflakeInput,
        user_ids: Iterable[SnowflakeInput],
        curr_time: datetime,
    ) -> CreatePartyLeadersResult | None:
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        party = self._find_party(server_id=sid, party_id=pid, alias=None)
        if party is None:
            return None
        expired = self._prune_party(party=party, curr_time=curr_time)

        deduped_ids = list(dict.fromkeys(_to_int(uid) for uid in user_ids))
        existing_set = set(party.leader_ids)
        to_create = [uid for uid in deduped_ids if uid not in existing_set]
        skipped_ids = tuple(uid for uid in deduped_ids if uid in existing_set)

        if to_create and len(existing_set) + len(to_create) > PARTY_MAX_LEADERS:
            raise PartyLeaderCapacityError(
                max_leaders=PARTY_MAX_LEADERS,
                current_count=len(existing_set),
                requested_count=len(to_create),
            )

        if to_create:
            new_leader_ids = [*party.leader_ids, *to_create]
            rebuilt = make_party(
                id=party.id,
                server_id=party.server_id,
                name=party.name,
                alias=party.alias,
                category=party.category,
                access=party.access,
                description=party.description,
                role_id=party.role_id,
                channel_id=party.channel_id,
                created_by=party.created_by,
                leader_ids=new_leader_ids,
                members=party.members,
                created_at=party.created_at,
                updated_at=curr_time,
            )
            self.parties[pid] = rebuilt
            party = rebuilt

        return CreatePartyLeadersResult(
            party=_clone_party(party),
            created_user_ids=tuple(to_create),
            skipped_user_ids=skipped_ids,
            expired_entries=expired,
        )

    async def delete_party_leaders(
        self,
        *,
        party_id: UUIDInput,
        server_id: SnowflakeInput,
        user_ids: Iterable[SnowflakeInput],
        curr_time: datetime,
    ) -> DeletePartyLeadersResult | None:
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        party = self._find_party(server_id=sid, party_id=pid, alias=None)
        if party is None:
            return None
        expired = self._prune_party(party=party, curr_time=curr_time)

        deduped_ids = list(dict.fromkeys(_to_int(uid) for uid in user_ids))
        existing_set = set(party.leader_ids)
        deleted_ids = tuple(uid for uid in deduped_ids if uid in existing_set)
        skipped_ids = tuple(uid for uid in deduped_ids if uid not in existing_set)

        if deleted_ids:
            deleted_set = set(deleted_ids)
            remaining_leaders = [uid for uid in party.leader_ids if uid not in deleted_set]
            rebuilt = make_party(
                id=party.id,
                server_id=party.server_id,
                name=party.name,
                alias=party.alias,
                category=party.category,
                access=party.access,
                description=party.description,
                role_id=party.role_id,
                channel_id=party.channel_id,
                created_by=party.created_by,
                leader_ids=remaining_leaders,
                members=party.members,
                created_at=party.created_at,
                updated_at=curr_time,
            )
            self.parties[pid] = rebuilt
            party = rebuilt

        return DeletePartyLeadersResult(
            party=_clone_party(party),
            deleted_user_ids=deleted_ids,
            skipped_user_ids=skipped_ids,
            expired_entries=expired,
        )

    async def delete_expired_party_members(
        self,
        *,
        curr_time: datetime,
        server_id: SnowflakeInput | None = None,
        party_id: UUIDInput | None = None,
    ) -> DeleteExpiredPartyMembersResult:
        sid = _to_int(server_id) if server_id is not None else None
        pid = _to_uuid(party_id) if party_id is not None else None

        entries: list[ExpiredPartyMembers] = []
        for party in list(self.parties.values()):
            if sid is not None and party.server_id != sid:
                continue
            if pid is not None and party.id != pid:
                continue
            entries.extend(self._prune_party(party=party, curr_time=curr_time))

        return DeleteExpiredPartyMembersResult(
            parties_updated=len(entries),
            members_deleted=sum(len(entry.user_ids) for entry in entries),
            expired_by_party=tuple(entries),
        )

    async def move_party_member(
        self,
        *,
        from_party_id: UUIDInput,
        to_party_id: UUIDInput,
        server_id: SnowflakeInput,
        user_id: SnowflakeInput,
        curr_time: datetime,
    ) -> MovePartyMemberResult | None:
        sid = _to_int(server_id)
        from_pid = _to_uuid(from_party_id)
        to_pid = _to_uuid(to_party_id)
        uid = _to_int(user_id)

        from_party = self._find_party(server_id=sid, party_id=from_pid, alias=None)
        to_party = self._find_party(server_id=sid, party_id=to_pid, alias=None)
        if from_party is None or to_party is None:
            return None

        from_active_before = {m.user_id for m in from_party.members if not _is_expired(m, curr_time)}
        to_active_before = {m.user_id for m in to_party.members if not _is_expired(m, curr_time)}

        added_to_destination = uid not in to_active_before
        if added_to_destination and len(to_active_before) >= PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(to_active_before),
                requested_count=1,
            )

        from_expired = self._prune_party(party=from_party, curr_time=curr_time)
        to_expired = self._prune_party(party=to_party, curr_time=curr_time)

        removed_from_source = uid in from_active_before
        if removed_from_source:
            from_party.members = [m for m in from_party.members if m.user_id != uid]
            from_party.updated_at = curr_time

        if added_to_destination:
            to_party.members.append(
                make_party_member(
                    party_id=to_party.id,
                    user_id=uid,
                    membership_type=PartyMembershipType.PERMANENT,
                    bio=None,
                    joined_at=curr_time,
                    expires_at=None,
                )
            )
            to_party.updated_at = curr_time

        expired_entries: list[ExpiredPartyMembers] = list(from_expired)
        expired_entries.extend(
            _filter_expired_entries(
                entries=to_expired,
                exclude_user_ids={uid} if added_to_destination else set(),
            )
        )
        return MovePartyMemberResult(
            from_party=_clone_party(from_party),
            to_party=_clone_party(to_party),
            removed_from_source=removed_from_source,
            added_to_destination=added_to_destination,
            expired_entries=tuple(expired_entries),
        )


def patch_party_data_store(
    monkeypatch: pytest.MonkeyPatch,
    *,
    admin_role_ids: tuple[int, ...] | list[int] | None = None,
    party_divider_role_id: int | None = None,
) -> InMemoryPartyDataStore:
    """Patches `data.*` bindings in party services to use an isolated `InMemoryPartyDataStore`."""
    store = InMemoryPartyDataStore(
        admin_role_ids=admin_role_ids,
        party_divider_role_id=party_divider_role_id,
    )
    monkeypatch.setattr("services.common.get_server_config", store.get_server_config)

    monkeypatch.setattr("services.party.mutations.get_server_config", store.get_server_config)
    monkeypatch.setattr("services.party.mutations.create_party", store.create_party)
    monkeypatch.setattr("services.party.mutations.update_party", store.update_party)
    monkeypatch.setattr("services.party.mutations.delete_party", store.delete_party)

    monkeypatch.setattr("services.party.common.get_party", store.get_party)
    monkeypatch.setattr("services.party.common.delete_expired_party_members", store.delete_expired_party_members)

    monkeypatch.setattr("services.party.members.create_party_members", store.create_party_members)
    monkeypatch.setattr("services.party.members.update_party_member", store.update_party_member)
    monkeypatch.setattr("services.party.members.delete_party_member", store.delete_party_member)
    monkeypatch.setattr("services.party.members.create_party_leaders", store.create_party_leaders)
    monkeypatch.setattr("services.party.members.delete_party_leaders", store.delete_party_leaders)
    monkeypatch.setattr("services.party.members.delete_expired_party_members", store.delete_expired_party_members)

    monkeypatch.setattr("services.party.move.get_party", store.get_party)
    monkeypatch.setattr("services.party.move.move_party_member", store.move_party_member)

    monkeypatch.setattr("services.party.availability.get_party", store.get_party)
    monkeypatch.setattr("services.party.availability.delete_expired_party_members", store.delete_expired_party_members)

    monkeypatch.setattr("services.party.queries.get_parties", store.get_parties)
    monkeypatch.setattr("services.party.queries.get_party_summary", store.get_party_summary)
    monkeypatch.setattr("services.party.queries.get_party_members", store.get_party_members)
    monkeypatch.setattr("services.party.queries.delete_expired_party_members", store.delete_expired_party_members)

    monkeypatch.setattr("services.party.role_sync.get_party_role_snapshot", store.get_party_role_snapshot)
    return store


def make_member(
    *,
    user_id: int,
    guild_id: int = GUILD_ID,
    role_ids: list[int] | None = None,
    moderate_members: bool = False,
    administrator: bool = False,
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.guild = MagicMock(spec=discord.Guild, id=guild_id)
    member.bot = bot
    member.system = system
    member.display_name = f"User{user_id}"
    roles = []
    for rid in role_ids or []:
        role = MagicMock(spec=discord.Role)
        role.id = rid
        roles.append(role)
    member.roles = roles
    perms = MagicMock(spec=discord.Permissions)
    perms.moderate_members = moderate_members
    perms.administrator = administrator
    member.guild_permissions = perms
    return member


def make_role_obj(*, role_id: int, name: str, position: int) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.position = position
    role.is_default = MagicMock(return_value=False)
    role.__ge__ = lambda self, other: self.position >= other.position
    role.edit = AsyncMock()
    role.delete = AsyncMock()
    return role


def make_party_ctx(
    *,
    guild_id: int = GUILD_ID,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
    curr_time: datetime | None = None,
    locks: KeyedAsyncLock[tuple[int, str]] | None = None,
) -> GuildContext:
    if locks is not None:
        return PartyActionContext(
            guild_id=guild_id,
            guild=guild,
            bot=bot,
            curr_time=curr_time,
            locks=locks,
        )
    return GuildContext(
        guild_id=guild_id,
        guild=guild,
        bot=bot,
        curr_time=curr_time,
    )
