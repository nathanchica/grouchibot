from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import discord
import pytest

from data.availability.types import (
    AvailabilityOverride,
    UserAvailabilityBatchEntry,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.validators import normalize_classicrank_character_name_key
from data.common.errors import (
    DuplicateRecordError,
    PartyCapacityError,
    PartyChannelAlreadyAssignedError,
    PartyLeaderCapacityError,
)
from data.common.pagination import compute_page_bounds
from data.common.types import SnowflakeInput, UUIDInput
from data.party.constants import (
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyKind,
    PartyMembershipType,
)
from data.party.models import Party, PartyLeader
from data.party.types import PartyRoleSnapshot
from data.rotation.cache import CachedChannelBinding
from data.rotation.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    ROTATION_DEFAULT_TEAM_NAME,
    RotationStatus,
)
from data.rotation.models import Rotation, RotationSlot, RotationSlotPriority, RotationTeam
from data.rotation.types import (
    CreateRotationLeadersResult,
    CreateRotationMembersResult,
    DeleteRotationLeadersResult,
    RemoveRotationMemberResult,
    RotationListEntry,
    RotationListPage,
    RotationMembersPage,
    RotationSummary,
    RotationTeamSummary,
    VacatedRotationShift,
)
from data.server_config.constants import EmbedColor
from data.server_config.models import ServerConfig
from data.user_characters.models import UserCharacter
from services import common as services_common
from services.classicrank import snapshots as classicrank_snapshots
from services.party import common as party_common
from services.party import role_sync as party_role_sync
from services.rotation import availability as rotation_availability
from services.rotation import leaders as rotation_leaders
from services.rotation import members as rotation_members
from services.rotation import prerequisites as rotation_prerequisites
from services.rotation import rotations as rotation_rotations
from tests.factories import (
    make_party,
    make_party_member,
    make_rotation,
    make_rotation_team,
    make_server_config,
)
from utils.types import UNSET, UnsetType

GUILD_ID = 111000000000000001
OTHER_GUILD_ID = 111000000000000002
ADMIN_ROLE_ID = 999000000000000001
DIVIDER_ROLE_ID = 999000000000000002
LEADER_ID = 200000000000000001
USER_2_ID = 200000000000000002
USER_3_ID = 200000000000000003
USER_4_ID = 200000000000000004
ADMIN_ID = 300000000000000001
BOT_ID = 400000000000000001
DEPARTED_ID = 500000000000000001
CHANNEL_ID_1 = 600000000000000001
CHANNEL_ID_2 = 600000000000000002
CHANNEL_ID_3 = 600000000000000003


def _to_int(value: SnowflakeInput) -> int:
    return int(value)


def _to_uuid(value: UUIDInput) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _clone_rotation(rotation: Rotation) -> Rotation:
    party = rotation.party
    cloned_teams = [
        make_rotation_team(
            id=team.id,
            rotation_id=rotation.id,
            name=team.name,
            sort_order=team.sort_order,
            slots=[
                RotationSlot(
                    id=slot.id,
                    rotation_id=rotation.id,
                    team_id=team.id,
                    name=slot.name,
                    sort_order=slot.sort_order,
                    seeded_user_id=slot.seeded_user_id,
                    seeded_duration_seconds=slot.seeded_duration_seconds,
                    priorities=[
                        RotationSlotPriority(
                            slot_id=slot.id,
                            user_id=priority.user_id,
                            added_at=priority.added_at,
                        )
                        for priority in slot.priorities
                    ],
                    created_at=slot.created_at,
                    updated_at=slot.updated_at,
                )
                for slot in team.slots
            ],
            created_at=team.created_at,
            updated_at=team.updated_at,
        )
        for team in rotation.teams
    ]
    return make_rotation(
        id=rotation.id,
        server_id=rotation.server_id,
        name=party.name,
        alias=party.alias,
        access=party.access,
        description=party.description,
        role_id=party.role_id,
        channel_id=party.channel_id if party.channel_id is not None else CHANNEL_ID_1,
        created_by=party.created_by,
        leader_ids=tuple(party.leader_ids),
        members=tuple(
            make_party_member(
                party_id=rotation.id,
                user_id=member.user_id,
                membership_type=member.membership_type,
                bio=member.bio,
                joined_at=member.joined_at,
                expires_at=member.expires_at,
            )
            for member in party.members
        ),
        status=rotation.status,
        horizon_end_utc=rotation.horizon_end_utc,
        sticky_message_id=rotation.sticky_message_id,
        started_at=rotation.started_at,
        teams=cloned_teams,
        created_at=rotation.created_at,
        updated_at=rotation.updated_at,
    )


class InMemoryRotationDataStore:
    """In-memory fake implementing `data.rotation` and prerequisite queries for service unit tests."""

    def __init__(
        self,
        *,
        admin_role_ids: tuple[int, ...] | list[int] | None = None,
        party_divider_role_id: int | None = None,
    ) -> None:
        self.rotations: dict[UUID, Rotation] = {}
        self.standard_parties: dict[UUID, Party] = {}
        self.server_configs: dict[int, ServerConfig] = {}
        self.availability_by_user: dict[int, UserAvailabilityBatchEntry] = {}
        self.first_characters_by_user: dict[int, UserCharacter] = {}
        self.classicrank_by_key: dict[str, ClassicRankCharacterRecord] = {}
        self.cleanup_results: dict[
            tuple[UUID, int],
            tuple[int, tuple[UUID, ...], tuple[VacatedRotationShift, ...]],
        ] = {}
        self.remove_member_calls: list[dict[str, Any]] = []
        self.classicrank_query_calls: list[dict[str, Any]] = []
        self.server_configs[GUILD_ID] = make_server_config(
            server_id=GUILD_ID,
            embed_color=EmbedColor.PINK,
            admin_role_ids=(ADMIN_ROLE_ID,) if admin_role_ids is None else tuple(admin_role_ids),
            party_divider_role_id=party_divider_role_id,
        )

    def add_standard_party(
        self,
        *,
        server_id: int = GUILD_ID,
        alias: str = "std",
        channel_id: int | None = CHANNEL_ID_2,
    ) -> Party:
        party = make_party(
            server_id=server_id,
            name="Standard Party",
            alias=alias,
            party_kind=PartyKind.STANDARD,
            channel_id=channel_id,
        )
        self.standard_parties[party.id] = party
        return party

    def _find_rotation(
        self,
        *,
        server_id: int | None = None,
        rotation_id: UUID | None = None,
        alias: str | None = None,
        channel_id: int | None = None,
    ) -> Rotation | None:
        if rotation_id is not None:
            rot = self.rotations.get(rotation_id)
            if rot is None:
                return None
            if server_id is not None and rot.server_id != server_id:
                return None
            return rot
        if alias is not None:
            lowered = alias.strip().lower()
            for rot in self.rotations.values():
                if (server_id is None or rot.server_id == server_id) and rot.party.alias.lower() == lowered:
                    return rot
            return None
        if channel_id is not None:
            for rot in self.rotations.values():
                if (server_id is None or rot.server_id == server_id) and rot.party.channel_id == channel_id:
                    return rot
            return None
        return None

    def _find_alias_conflict(
        self,
        *,
        server_id: int,
        alias: str,
        exclude_id: UUID | None = None,
    ) -> str | None:
        lowered = alias.strip().lower()
        for rot in self.rotations.values():
            if rot.server_id == server_id and rot.id != exclude_id and rot.party.alias.lower() == lowered:
                return rot.party.alias
        for party in self.standard_parties.values():
            if party.server_id == server_id and party.id != exclude_id and party.alias.lower() == lowered:
                return party.alias
        return None

    def _find_channel_conflict(
        self,
        *,
        server_id: int,
        channel_id: int,
        exclude_id: UUID | None = None,
    ) -> tuple[str, PartyKind] | None:
        for rot in self.rotations.values():
            if rot.server_id == server_id and rot.id != exclude_id and rot.party.channel_id == channel_id:
                return rot.party.alias, PartyKind.ROTATION
        for party in self.standard_parties.values():
            if party.server_id == server_id and party.id != exclude_id and party.channel_id == channel_id:
                return party.alias, PartyKind.STANDARD
        return None

    async def get_server_config(
        self,
        *,
        server_id: SnowflakeInput,
        use_cache: bool = True,
    ) -> ServerConfig:
        del use_cache
        sid = _to_int(server_id)
        return self.server_configs.get(sid) or make_server_config(server_id=sid)

    async def get_cached_channel_binding(
        self,
        *,
        server_id: int,
        channel_id: int,
    ) -> CachedChannelBinding | None:
        for rot in self.rotations.values():
            if rot.server_id == server_id and rot.party.channel_id == channel_id:
                return CachedChannelBinding(
                    server_id=server_id,
                    channel_id=channel_id,
                    party_id=rot.id,
                    party_kind=PartyKind.ROTATION,
                    alias=rot.party.alias,
                    rotation_status=rot.status,
                )
        for party in self.standard_parties.values():
            if party.server_id == server_id and party.channel_id == channel_id:
                return CachedChannelBinding(
                    server_id=server_id,
                    channel_id=channel_id,
                    party_id=party.id,
                    party_kind=PartyKind.STANDARD,
                    alias=party.alias,
                )
        return None

    async def get_rotation(
        self,
        *,
        server_id: SnowflakeInput | None = None,
        rotation_id: UUIDInput | None = None,
        alias: str | None = None,
        channel_id: SnowflakeInput | None = None,
    ) -> Rotation | None:
        sid = _to_int(server_id) if server_id is not None else None
        rid = _to_uuid(rotation_id) if rotation_id is not None else None
        cid = _to_int(channel_id) if channel_id is not None else None
        found = self._find_rotation(server_id=sid, rotation_id=rid, alias=alias, channel_id=cid)
        return _clone_rotation(found) if found is not None else None

    async def get_rotations(
        self,
        *,
        server_id: SnowflakeInput,
        page: int = 0,
        page_size: int = DEFAULT_ROTATION_PAGE_SIZE,
        alias_prefix: str = "",
        status: RotationStatus | str | None = None,
    ) -> RotationListPage:
        sid = _to_int(server_id)
        prefix = alias_prefix.strip().lower()
        status_filter = RotationStatus(status) if status is not None else None
        matching = [
            rot
            for rot in self.rotations.values()
            if rot.server_id == sid
            and (not prefix or rot.party.alias.lower().startswith(prefix))
            and (status_filter is None or rot.status == status_filter)
        ]
        matching.sort(key=lambda r: r.party.alias)
        bounds = compute_page_bounds(total_count=len(matching), page=page, page_size=page_size)
        sliced = matching[bounds.offset : bounds.offset + bounds.page_size]
        entries = tuple(
            RotationListEntry(
                rotation_id=rot.id,
                server_id=rot.server_id,
                name=rot.party.name,
                alias=rot.party.alias,
                access=rot.party.access,
                channel_id=rot.party.channel_id or CHANNEL_ID_1,
                status=rot.status,
                team_count=len(rot.teams),
                slot_count=sum(len(team.slots) for team in rot.teams),
                member_count=sum(
                    1 for member in rot.party.members if member.membership_type == PartyMembershipType.PERMANENT
                ),
                leader_ids=tuple(rot.party.leader_ids),
            )
            for rot in sliced
        )
        return RotationListPage(
            entries=entries,
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    async def get_rotation_summary(
        self,
        *,
        server_id: SnowflakeInput,
        rotation_id: UUIDInput | None = None,
        alias: str | None = None,
        channel_id: SnowflakeInput | None = None,
        member_user_id: SnowflakeInput | None = None,
        as_of_utc: datetime | None = None,
    ) -> RotationSummary | None:
        sid = _to_int(server_id)
        rid = _to_uuid(rotation_id) if rotation_id is not None else None
        cid = _to_int(channel_id) if channel_id is not None else None
        rot = self._find_rotation(server_id=sid, rotation_id=rid, alias=alias, channel_id=cid)
        if rot is None:
            return None
        uid = _to_int(member_user_id) if member_user_id is not None else None
        permanent_ids = [
            member.user_id for member in rot.party.members if member.membership_type == PartyMembershipType.PERMANENT
        ]
        return RotationSummary(
            rotation_id=rot.id,
            server_id=rot.server_id,
            name=rot.party.name,
            alias=rot.party.alias,
            access=rot.party.access,
            description=rot.party.description,
            role_id=rot.party.role_id,
            channel_id=rot.party.channel_id or CHANNEL_ID_1,
            status=rot.status,
            horizon_end_utc=rot.horizon_end_utc,
            sticky_message_id=rot.sticky_message_id,
            started_at=rot.started_at,
            leader_ids=tuple(rot.party.leader_ids),
            member_count=len(permanent_ids),
            teams=tuple(
                RotationTeamSummary(
                    team_id=team.id,
                    name=team.name,
                    sort_order=team.sort_order,
                    slot_count=len(team.slots),
                )
                for team in rot.teams
            ),
            is_member=(uid in permanent_ids) if uid is not None else False,
        )

    async def get_rotation_members(
        self,
        *,
        server_id: SnowflakeInput,
        rotation_id: UUIDInput | None = None,
        alias: str | None = None,
        channel_id: SnowflakeInput | None = None,
        page: int = 0,
        page_size: int = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
        leaders_first: bool = True,
    ) -> RotationMembersPage | None:
        sid = _to_int(server_id)
        rid = _to_uuid(rotation_id) if rotation_id is not None else None
        cid = _to_int(channel_id) if channel_id is not None else None
        rot = self._find_rotation(server_id=sid, rotation_id=rid, alias=alias, channel_id=cid)
        if rot is None:
            return None
        members = [m for m in rot.party.members if m.membership_type == PartyMembershipType.PERMANENT]
        leader_set = set(rot.party.leader_ids)
        if leaders_first:
            members.sort(key=lambda m: (0 if m.user_id in leader_set else 1, m.joined_at, m.user_id))
        else:
            members.sort(key=lambda m: (m.joined_at, m.user_id))
        bounds = compute_page_bounds(total_count=len(members), page=page, page_size=page_size)
        sliced = tuple(
            make_party_member(
                party_id=rot.id,
                user_id=m.user_id,
                membership_type=PartyMembershipType.PERMANENT,
                joined_at=m.joined_at,
            )
            for m in members[bounds.offset : bounds.offset + bounds.page_size]
        )
        return RotationMembersPage(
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
        del curr_time
        sid = _to_int(server_id)
        pid = _to_uuid(party_id)
        rot = self._find_rotation(server_id=sid, rotation_id=pid)
        if rot is None:
            return None
        active_ids = {m.user_id for m in rot.party.members if m.membership_type == PartyMembershipType.PERMANENT}
        if user_ids is not None:
            active_ids &= {_to_int(uid) for uid in user_ids}
        return PartyRoleSnapshot(
            alias=rot.party.alias,
            role_id=rot.party.role_id,
            active_member_ids=frozenset(active_ids),
            party_kind=PartyKind.ROTATION,
        )

    async def create_rotation(
        self,
        *,
        server_id: SnowflakeInput,
        name: str,
        alias: str,
        creator_id: SnowflakeInput,
        channel_id: SnowflakeInput,
        curr_time: datetime,
        access: PartyAccess | str = PartyAccess.PUBLIC,
        description: str | None = None,
        role_id: SnowflakeInput | None = None,
    ) -> Rotation:
        sid = _to_int(server_id)
        cid = _to_int(creator_id)
        ch_id = _to_int(channel_id)
        normalized_alias = alias.strip().lower()
        if self._find_alias_conflict(server_id=sid, alias=normalized_alias) is not None:
            raise DuplicateRecordError(f"Rotation alias {normalized_alias!r} already exists")
        channel_conflict = self._find_channel_conflict(server_id=sid, channel_id=ch_id)
        if channel_conflict is not None:
            conflict_alias, conflict_kind = channel_conflict
            raise PartyChannelAlreadyAssignedError(
                channel_id=ch_id,
                owner_alias=conflict_alias,
                owner_party_kind=conflict_kind.value,
            )
        rid = uuid4()
        rotation = make_rotation(
            id=rid,
            server_id=sid,
            name=name,
            alias=normalized_alias,
            access=PartyAccess(access),
            description=description,
            role_id=_to_int(role_id) if role_id is not None else None,
            channel_id=ch_id,
            created_by=cid,
            leader_ids=(cid,),
            members=(),
            teams=(RotationTeam(id=uuid4(), rotation_id=rid, name=ROTATION_DEFAULT_TEAM_NAME, sort_order=1),),
            created_at=curr_time,
            updated_at=curr_time,
        )
        self.rotations[rid] = rotation
        return _clone_rotation(rotation)

    async def update_rotation(
        self,
        *,
        rotation_id: UUIDInput,
        server_id: SnowflakeInput,
        curr_time: datetime,
        name: str | UnsetType = UNSET,
        alias: str | UnsetType = UNSET,
        access: PartyAccess | str | UnsetType = UNSET,
        description: str | UnsetType | None = UNSET,
        role_id: SnowflakeInput | UnsetType | None = UNSET,
        channel_id: SnowflakeInput | UnsetType = UNSET,
    ) -> Rotation | None:
        sid = _to_int(server_id)
        rid = _to_uuid(rotation_id)
        rot = self._find_rotation(server_id=sid, rotation_id=rid)
        if rot is None:
            return None
        if not isinstance(alias, UnsetType):
            normalized_alias = alias.strip().lower()
            if self._find_alias_conflict(server_id=sid, alias=normalized_alias, exclude_id=rid) is not None:
                raise DuplicateRecordError(f"Rotation alias {normalized_alias!r} already exists")
            rot.party.alias = normalized_alias
        if not isinstance(name, UnsetType):
            rot.party.name = name
        if not isinstance(access, UnsetType):
            rot.party.access = PartyAccess(access)
        if not isinstance(description, UnsetType):
            rot.party.description = description
        if not isinstance(role_id, UnsetType):
            rot.party.role_id = _to_int(role_id) if role_id is not None else None
        if not isinstance(channel_id, UnsetType):
            ch_id = _to_int(channel_id)
            channel_conflict = self._find_channel_conflict(server_id=sid, channel_id=ch_id, exclude_id=rid)
            if channel_conflict is not None:
                conflict_alias, conflict_kind = channel_conflict
                raise PartyChannelAlreadyAssignedError(
                    channel_id=ch_id,
                    owner_alias=conflict_alias,
                    owner_party_kind=conflict_kind.value,
                )
            rot.party.channel_id = ch_id
        rot.party.updated_at = curr_time
        rot.updated_at = curr_time
        return _clone_rotation(rot)

    async def delete_rotation(
        self,
        *,
        rotation_id: UUIDInput,
        server_id: SnowflakeInput,
    ) -> Rotation | None:
        sid = _to_int(server_id)
        rid = _to_uuid(rotation_id)
        rot = self._find_rotation(server_id=sid, rotation_id=rid)
        if rot is None:
            return None
        del self.rotations[rid]
        return _clone_rotation(rot)

    async def create_rotation_members(
        self,
        *,
        rotation_id: UUIDInput,
        server_id: SnowflakeInput,
        user_ids: Iterable[SnowflakeInput],
        curr_time: datetime,
    ) -> CreateRotationMembersResult | None:
        sid = _to_int(server_id)
        rid = _to_uuid(rotation_id)
        rot = self._find_rotation(server_id=sid, rotation_id=rid)
        if rot is None:
            return None
        deduped = list(dict.fromkeys(_to_int(uid) for uid in user_ids))
        existing_ids = {m.user_id for m in rot.party.members if m.membership_type == PartyMembershipType.PERMANENT}
        to_create = [uid for uid in deduped if uid not in existing_ids]
        skipped = tuple(uid for uid in deduped if uid in existing_ids)
        if to_create and len(existing_ids) + len(to_create) > PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(existing_ids),
                requested_count=len(to_create),
            )
        for uid in to_create:
            rot.party.members.append(
                make_party_member(
                    party_id=rot.id,
                    user_id=uid,
                    membership_type=PartyMembershipType.PERMANENT,
                    joined_at=curr_time,
                )
            )
        if to_create:
            rot.party.updated_at = curr_time
            rot.updated_at = curr_time
        return CreateRotationMembersResult(
            rotation=_clone_rotation(rot),
            created_user_ids=tuple(to_create),
            skipped_user_ids=skipped,
        )

    async def remove_rotation_member(
        self,
        *,
        rotation_id: UUIDInput,
        server_id: SnowflakeInput,
        user_id: SnowflakeInput,
        curr_time: datetime,
    ) -> RemoveRotationMemberResult | None:
        sid = _to_int(server_id)
        rid = _to_uuid(rotation_id)
        uid = _to_int(user_id)
        self.remove_member_calls.append({"rotation_id": rid, "server_id": sid, "user_id": uid, "curr_time": curr_time})
        rot = self._find_rotation(server_id=sid, rotation_id=rid)
        if rot is None:
            return None
        before = len(rot.party.members)
        rot.party.members = [m for m in rot.party.members if m.user_id != uid]
        removed = len(rot.party.members) < before
        priorities_deleted, cleared_seeds, vacated_shifts = self.cleanup_results.get((rid, uid), (0, (), ()))
        if removed or priorities_deleted or cleared_seeds or vacated_shifts:
            rot.party.updated_at = curr_time
            rot.updated_at = curr_time
        return RemoveRotationMemberResult(
            rotation=_clone_rotation(rot),
            removed=removed,
            priorities_deleted=priorities_deleted,
            cleared_seed_slot_ids=cleared_seeds,
            vacated_shifts=vacated_shifts,
        )

    async def create_rotation_leaders(
        self,
        *,
        rotation_id: UUIDInput,
        server_id: SnowflakeInput,
        user_ids: Iterable[SnowflakeInput],
        curr_time: datetime,
    ) -> CreateRotationLeadersResult | None:
        sid = _to_int(server_id)
        rid = _to_uuid(rotation_id)
        rot = self._find_rotation(server_id=sid, rotation_id=rid)
        if rot is None:
            return None
        deduped = list(dict.fromkeys(_to_int(uid) for uid in user_ids))
        existing_set = set(rot.party.leader_ids)
        to_create = [uid for uid in deduped if uid not in existing_set]
        skipped = tuple(uid for uid in deduped if uid in existing_set)
        if to_create and len(existing_set) + len(to_create) > PARTY_MAX_LEADERS:
            raise PartyLeaderCapacityError(
                max_leaders=PARTY_MAX_LEADERS,
                current_count=len(existing_set),
                requested_count=len(to_create),
            )
        for uid in to_create:
            rot.party.leaders.append(
                PartyLeader(
                    party_id=rot.id,
                    user_id=uid,
                    promoted_at=curr_time,
                    sort_order=len(rot.party.leaders),
                )
            )
        if to_create:
            rot.party.updated_at = curr_time
            rot.updated_at = curr_time
        return CreateRotationLeadersResult(
            rotation=_clone_rotation(rot),
            created_user_ids=tuple(to_create),
            skipped_user_ids=skipped,
        )

    async def delete_rotation_leaders(
        self,
        *,
        rotation_id: UUIDInput,
        server_id: SnowflakeInput,
        user_ids: Iterable[SnowflakeInput],
        curr_time: datetime,
    ) -> DeleteRotationLeadersResult | None:
        sid = _to_int(server_id)
        rid = _to_uuid(rotation_id)
        rot = self._find_rotation(server_id=sid, rotation_id=rid)
        if rot is None:
            return None
        deduped = list(dict.fromkeys(_to_int(uid) for uid in user_ids))
        existing_set = set(rot.party.leader_ids)
        deleted_ids = tuple(uid for uid in deduped if uid in existing_set)
        skipped = tuple(uid for uid in deduped if uid not in existing_set)
        if deleted_ids:
            deleted_set = set(deleted_ids)
            rot.party.leaders = [leader for leader in rot.party.leaders if leader.user_id not in deleted_set]
            rot.party.updated_at = curr_time
            rot.updated_at = curr_time
        return DeleteRotationLeadersResult(
            rotation=_clone_rotation(rot),
            deleted_user_ids=deleted_ids,
            skipped_user_ids=skipped,
        )

    async def get_users_availability(
        self,
        *,
        user_ids: Sequence[SnowflakeInput],
        override_start_date: Any = None,
        override_end_date: Any = None,
        include_paused: bool = False,
    ) -> list[UserAvailabilityBatchEntry]:
        del override_start_date, override_end_date, include_paused
        results: list[UserAvailabilityBatchEntry] = []
        for raw_uid in user_ids:
            uid = _to_int(raw_uid)
            entry = self.availability_by_user.get(uid)
            if entry is not None:
                results.append(entry)
            else:
                results.append(
                    UserAvailabilityBatchEntry(
                        user_id=uid,
                        timezone=None,
                        availability=UserAvailabilitySnapshot(user_id=uid),
                    )
                )
        return results

    async def get_first_user_characters(
        self,
        *,
        user_ids: Sequence[SnowflakeInput],
    ) -> dict[int, UserCharacter]:
        results: dict[int, UserCharacter] = {}
        for raw_uid in user_ids:
            uid = _to_int(raw_uid)
            char = self.first_characters_by_user.get(uid)
            if char is not None:
                results[uid] = char
        return results

    async def get_classicrank_characters(
        self,
        *,
        names: Sequence[str],
        world: str = CLASSICRANK_DEFAULT_WORLD,
        use_cache: bool = True,
    ) -> list[ClassicRankCharacterRecord]:
        self.classicrank_query_calls.append({"names": list(names), "world": world, "use_cache": use_cache})
        found: list[ClassicRankCharacterRecord] = []
        seen: set[str] = set()
        for name in names:
            key = normalize_classicrank_character_name_key(name=name)
            if key in seen:
                continue
            seen.add(key)
            record = self.classicrank_by_key.get(key)
            if record is not None:
                found.append(record)
        return found


def patch_rotation_data_layer(*, monkeypatch: pytest.MonkeyPatch, store: InMemoryRotationDataStore) -> None:
    """Wires `services.rotation.*` and shared auth/role-sync lookups to `store`."""
    monkeypatch.setattr(services_common, "get_server_config", store.get_server_config)
    monkeypatch.setattr(party_common, "get_server_config", store.get_server_config, raising=False)
    monkeypatch.setattr(party_role_sync, "get_party_role_snapshot", store.get_party_role_snapshot)
    for mod in (
        rotation_rotations,
        rotation_availability,
        classicrank_snapshots,
        rotation_leaders,
        rotation_members,
        rotation_prerequisites,
    ):
        monkeypatch.setattr(mod, "get_rotation", store.get_rotation, raising=False)
        monkeypatch.setattr(mod, "get_rotations", store.get_rotations, raising=False)
        monkeypatch.setattr(mod, "get_rotation_summary", store.get_rotation_summary, raising=False)
        monkeypatch.setattr(mod, "get_rotation_members", store.get_rotation_members, raising=False)
        monkeypatch.setattr(mod, "create_rotation", store.create_rotation, raising=False)
        monkeypatch.setattr(mod, "update_rotation", store.update_rotation, raising=False)
        monkeypatch.setattr(mod, "delete_rotation", store.delete_rotation, raising=False)
        monkeypatch.setattr(mod, "create_rotation_members", store.create_rotation_members, raising=False)
        monkeypatch.setattr(mod, "remove_rotation_member", store.remove_rotation_member, raising=False)
        monkeypatch.setattr(mod, "create_rotation_leaders", store.create_rotation_leaders, raising=False)
        monkeypatch.setattr(mod, "delete_rotation_leaders", store.delete_rotation_leaders, raising=False)
        monkeypatch.setattr(mod, "get_users_availability", store.get_users_availability, raising=False)
        monkeypatch.setattr(mod, "get_first_user_characters", store.get_first_user_characters, raising=False)
        monkeypatch.setattr(mod, "get_classicrank_characters", store.get_classicrank_characters, raising=False)
        monkeypatch.setattr(mod, "get_cached_channel_binding", store.get_cached_channel_binding, raising=False)


def seed_eligible_user(
    *,
    store: InMemoryRotationDataStore,
    user_id: int,
    character_name: str,
    curr_time: datetime,
    timezone: str | None = "America/Los_Angeles",
    weekly_windows: tuple[WeeklyAvailabilityWindow, ...] = (
        WeeklyAvailabilityWindow(day_of_week=0, start_minute=600, end_minute=960),
    ),
    overrides: tuple[AvailabilityOverride, ...] = (),
    is_paused: bool = False,
    with_character: bool = True,
) -> None:
    """Seeds availability and optional first character for a user in `store`."""
    store.availability_by_user[user_id] = UserAvailabilityBatchEntry(
        user_id=user_id,
        timezone=timezone,
        availability=UserAvailabilitySnapshot(
            user_id=user_id,
            weekly_windows=weekly_windows,
            overrides=overrides,
            is_paused=is_paused,
        ),
    )
    if with_character:
        store.first_characters_by_user[user_id] = UserCharacter(
            id=uuid4(),
            user_id=user_id,
            name=character_name,
            normalized_name=character_name.lower(),
            created_at=curr_time,
        )


def make_member(
    *,
    user_id: int,
    guild_id: int = GUILD_ID,
    role_ids: Sequence[int] = (),
    display_name: str | None = None,
    bot: bool = False,
    system: bool = False,
    moderate_members: bool = False,
) -> MagicMock:
    """Builds a `discord.Member` mock with guild, roles, and permissions."""
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.display_name = display_name or f"Member {user_id}"
    member.bot = bot
    member.system = system
    member.guild = MagicMock(spec=discord.Guild)
    member.guild.id = guild_id
    roles = []
    for rid in role_ids:
        role = MagicMock(spec=discord.Role)
        role.id = rid
        roles.append(role)
    member.roles = roles
    member.guild_permissions = discord.Permissions(moderate_members=moderate_members)
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    return member


def make_text_channel(
    *,
    channel_id: int = CHANNEL_ID_1,
    guild_id: int = GUILD_ID,
    view_channel: bool = True,
    send_messages: bool = True,
) -> MagicMock:
    """Builds a `discord.TextChannel` mock with `permissions_for`."""
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.guild_id = guild_id
    channel.guild = MagicMock(spec=discord.Guild)
    channel.guild.id = guild_id
    channel.type = discord.ChannelType.text
    perms = discord.Permissions(view_channel=view_channel, send_messages=send_messages)
    channel.permissions_for = MagicMock(return_value=perms)
    return channel


def make_thread_channel(
    *,
    channel_id: int = CHANNEL_ID_1,
    guild_id: int = GUILD_ID,
    thread_type: discord.ChannelType = discord.ChannelType.public_thread,
    archived: bool = False,
    locked: bool = False,
    view_channel: bool = True,
    send_messages_in_threads: bool = True,
) -> MagicMock:
    """Builds a `discord.Thread` mock with archive/lock flags and thread permissions."""
    thread = MagicMock(spec=discord.Thread)
    thread.id = channel_id
    thread.guild_id = guild_id
    thread.guild = MagicMock(spec=discord.Guild)
    thread.guild.id = guild_id
    thread.type = thread_type
    thread.archived = archived
    thread.locked = locked
    perms = discord.Permissions(view_channel=view_channel, send_messages_in_threads=send_messages_in_threads)
    thread.permissions_for = MagicMock(return_value=perms)
    return thread


def make_guild_with_roles(
    *,
    guild_id: int = GUILD_ID,
    manage_roles: bool = True,
    bot_top_position: int = 50,
    divider_role_id: int | None = DIVIDER_ROLE_ID,
    divider_position: int = 20,
    created_role_id: int = 777000000000000001,
    members: Sequence[MagicMock] = (),
    channels: Sequence[MagicMock] = (),
) -> MagicMock:
    """Builds a `discord.Guild` mock supporting role creation, rename, delete, and member/channel lookup."""
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id

    bot_top_role = MagicMock(spec=discord.Role)
    bot_top_role.position = bot_top_position
    bot_top_role.__ge__ = lambda self, other: self.position >= other.position
    bot_member = MagicMock(spec=discord.Member)
    bot_member.guild_permissions = discord.Permissions(manage_roles=manage_roles)
    bot_member.top_role = bot_top_role
    guild.me = bot_member

    roles_by_id: dict[int, MagicMock] = {}
    if divider_role_id is not None:
        divider = MagicMock(spec=discord.Role)
        divider.id = divider_role_id
        divider.position = divider_position
        divider.mentionable = False
        divider.__ge__ = lambda self, other: self.position >= other.position
        roles_by_id[divider_role_id] = divider

    async def _create_role(**kwargs: Any) -> MagicMock:
        role = MagicMock(spec=discord.Role)
        role.id = created_role_id
        role.name = kwargs.get("name", "Rotation-test")
        role.mentionable = kwargs.get("mentionable", False)
        role.position = 1
        role.__ge__ = lambda self, other: self.position >= other.position
        role.edit = AsyncMock()
        role.delete = AsyncMock()
        roles_by_id[created_role_id] = role
        return role

    guild.create_role = AsyncMock(side_effect=_create_role)
    guild.edit_role_positions = AsyncMock()
    guild.get_role = MagicMock(side_effect=lambda rid: roles_by_id.get(rid))
    guild.fetch_role = AsyncMock(side_effect=lambda rid: roles_by_id.get(rid))

    members_by_id = {m.id: m for m in members}
    guild.get_member = MagicMock(side_effect=lambda uid: members_by_id.get(uid))
    guild.fetch_member = AsyncMock(side_effect=lambda uid: members_by_id.get(uid))

    channels_by_id = {c.id: c for c in channels}
    guild.get_channel_or_thread = MagicMock(side_effect=lambda cid: channels_by_id.get(cid))
    return guild
