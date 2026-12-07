from collections.abc import Iterable, Sequence
from datetime import datetime
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from data import client
from data.common.clock import pin_clock
from data.common.errors import (
    DuplicateRecordError,
    PartyCapacityError,
    PartyLeaderCapacityError,
    is_unique_violation,
)
from data.common.types import UNSET, SnowflakeInput, UnsetType, UUIDInput
from data.common.validators import (
    normalize_optional_snowflake,
    normalize_optional_uuid,
    normalize_snowflake,
    normalize_snowflakes,
    normalize_uuid,
)
from data.party import executors
from data.party.constants import (
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from data.party.models import Party, PartyLeader, PartyMember
from data.party.types import (
    CreatePartyLeadersResult,
    CreatePartyMemberInput,
    CreatePartyMembersResult,
    DeleteExpiredPartyMembersResult,
    DeletePartyLeadersResult,
    DeletePartyMemberResult,
    ExpiredPartyMembers,
    MovePartyMemberResult,
    PartyMembershipUpdate,
    UpdatePartyMemberResult,
)
from data.party.validators import (
    normalize_create_party_member_inputs,
    normalize_party_membership_update,
    validate_party_access,
    validate_party_alias,
    validate_party_bio,
    validate_party_category,
    validate_party_description,
    validate_party_name,
)


def _translate_party_unique_error(
    *,
    err: IntegrityError,
    server_id: int,
    alias: str | UnsetType = UNSET,
    role_id: int | UnsetType | None = UNSET,
) -> DuplicateRecordError | None:
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_id_alias"):
        alias_label = "" if isinstance(alias, UnsetType) else alias
        return DuplicateRecordError(f"Party alias '{alias_label}' already exists in server '{server_id}'")
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_role_id"):
        role_label = "" if isinstance(role_id, UnsetType) else role_id
        return DuplicateRecordError(f"Party role_id '{role_label}' is already assigned in server '{server_id}'")
    if is_unique_violation(exc=err):
        return DuplicateRecordError("Duplicate party record")
    return None


def _active_member_ids(*, party: Party, expired_user_ids: set[int], now: datetime) -> list[int]:
    return [
        member.user_id
        for member in party.members
        if member.user_id not in expired_user_ids and (member.expires_at is None or member.expires_at > now)
    ]


async def handle_create_party(
    *,
    server_id: SnowflakeInput,
    name: str,
    alias: str,
    category: PartyCategory | str,
    creator_id: SnowflakeInput,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
    creator_bio: str | None = None,
    role_id: SnowflakeInput | None = None,
) -> Party:
    """Validates party inputs and inserts a new party with the creator as initial leader and member."""
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    validated_name = validate_party_name(name)
    validated_alias = validate_party_alias(alias)
    validated_category = validate_party_category(category)
    normalized_creator_id = normalize_snowflake(creator_id, field_name="creator_id")
    validated_access = validate_party_access(access)
    validated_description = validate_party_description(description)
    validated_bio = validate_party_bio(creator_bio)
    normalized_role_id = normalize_optional_snowflake(role_id, field_name="role_id")

    with pin_clock() as now:
        party_id = uuid4()
        party = Party(
            id=party_id,
            server_id=normalized_server_id,
            name=validated_name,
            alias=validated_alias,
            category=validated_category,
            access=validated_access,
            description=validated_description,
            role_id=normalized_role_id,
            created_by=normalized_creator_id,
            created_at=now,
            updated_at=now,
            leaders=[
                PartyLeader(
                    party_id=party_id,
                    user_id=normalized_creator_id,
                    promoted_at=now,
                )
            ],
            members=[
                PartyMember(
                    party_id=party_id,
                    user_id=normalized_creator_id,
                    membership_type=PartyMembershipType.PERMANENT,
                    bio=validated_bio,
                    joined_at=now,
                    expires_at=None,
                )
            ],
        )

        async with client.get_transaction() as session:
            try:
                return await executors.insert_party(session=session, party=party)
            except IntegrityError as err:
                translated = _translate_party_unique_error(
                    err=err,
                    server_id=normalized_server_id,
                    alias=validated_alias,
                    role_id=normalized_role_id,
                )
                if translated is not None:
                    raise translated from err
                raise


async def handle_update_party(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    category: PartyCategory | str | UnsetType = UNSET,
    access: PartyAccess | str | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    role_id: SnowflakeInput | UnsetType | None = UNSET,
) -> Party | None:
    """Validates partial party edits, prunes expired members, and updates the party transactionally."""
    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")

    validated_name = UNSET if isinstance(name, UnsetType) else validate_party_name(name)
    validated_alias = UNSET if isinstance(alias, UnsetType) else validate_party_alias(alias)
    validated_category = UNSET if isinstance(category, UnsetType) else validate_party_category(category)
    validated_access = UNSET if isinstance(access, UnsetType) else validate_party_access(access)
    validated_description = UNSET if isinstance(description, UnsetType) else validate_party_description(description)
    normalized_role_id = (
        UNSET if isinstance(role_id, UnsetType) else normalize_optional_snowflake(role_id, field_name="role_id")
    )

    has_metadata_changes = any(
        not isinstance(val, UnsetType)
        for val in (
            validated_name,
            validated_alias,
            validated_category,
            validated_access,
            validated_description,
            normalized_role_id,
        )
    )

    with pin_clock():
        async with client.get_transaction() as session:
            locked = await executors.lock_party_for_update(
                session=session,
                party_id=normalized_party_id,
                server_id=normalized_server_id,
            )
            if locked is None:
                return None

            expired = await executors.delete_expired_party_member_rows(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
            )
            if not has_metadata_changes and not expired:
                return locked

            if has_metadata_changes:
                try:
                    await executors.update_party_row(
                        session=session,
                        party_id=normalized_party_id,
                        server_id=normalized_server_id,
                        name=validated_name,
                        alias=validated_alias,
                        category=validated_category,
                        access=validated_access,
                        description=validated_description,
                        role_id=normalized_role_id,
                    )
                except IntegrityError as err:
                    translated = _translate_party_unique_error(
                        err=err,
                        server_id=normalized_server_id,
                        alias=validated_alias,
                        role_id=normalized_role_id,
                    )
                    if translated is not None:
                        raise translated from err
                    raise

            return await executors.select_party(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
                include_expired=False,
            )


async def handle_delete_party(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
) -> Party | None:
    """Validates IDs and deletes a party transactionally."""
    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")

    async with client.get_transaction() as session:
        return await executors.delete_party_row(
            session=session,
            party_id=normalized_party_id,
            server_id=normalized_server_id,
        )


async def handle_create_party_members(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    members: Sequence[CreatePartyMemberInput],
) -> CreatePartyMembersResult | None:
    """Validates member inputs, enforces party capacity, and inserts new members transactionally."""
    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")

    with pin_clock() as now:
        normalized_members = normalize_create_party_member_inputs(members=members)

        async with client.get_transaction() as session:
            locked = await executors.lock_party_for_update(
                session=session,
                party_id=normalized_party_id,
                server_id=normalized_server_id,
            )
            if locked is None:
                return None

            expired = await executors.delete_expired_party_member_rows(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
            )
            expired_ids = set(expired[0].user_ids) if expired else set()
            active_ids = set(_active_member_ids(party=locked, expired_user_ids=expired_ids, now=now))

            to_create = [item for item in normalized_members if item.user_id not in active_ids]
            skipped_ids = tuple(item.user_id for item in normalized_members if item.user_id in active_ids)

            if to_create and len(active_ids) + len(to_create) > PARTY_MAX_MEMBERS:
                raise PartyCapacityError(
                    max_members=PARTY_MAX_MEMBERS,
                    current_count=len(active_ids),
                    requested_count=len(to_create),
                )

            if not to_create and not expired_ids:
                return CreatePartyMembersResult(
                    party=locked,
                    created_user_ids=(),
                    skipped_user_ids=skipped_ids,
                )

            if to_create:
                new_rows = [
                    PartyMember(
                        party_id=normalized_party_id,
                        user_id=item.user_id,
                        membership_type=item.membership_type,
                        bio=item.bio,
                        joined_at=now,
                        expires_at=item.expires_at,
                    )
                    for item in to_create
                ]
                await executors.insert_party_member_rows(session=session, members=new_rows)
                await executors.touch_party_updated_at(
                    session=session,
                    party_id=normalized_party_id,
                )

            refreshed = await executors.select_party(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
                include_expired=False,
            )

    assert refreshed is not None
    return CreatePartyMembersResult(
        party=refreshed,
        created_user_ids=tuple(item.user_id for item in to_create),
        skipped_user_ids=skipped_ids,
    )


async def handle_update_party_member(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    membership: PartyMembershipUpdate | UnsetType = UNSET,
    bio: str | UnsetType | None = UNSET,
) -> UpdatePartyMemberResult | None:
    """Validates coupled membership and bio updates for an active party member."""
    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_user_id = normalize_snowflake(user_id, field_name="user_id")

    with pin_clock() as now:
        if isinstance(membership, UnsetType):
            next_type: PartyMembershipType | UnsetType = UNSET
            next_expires_at: datetime | UnsetType | None = UNSET
        else:
            next_type, next_expires_at = normalize_party_membership_update(membership=membership)

        next_bio = UNSET if isinstance(bio, UnsetType) else validate_party_bio(bio)
        has_changes = not isinstance(next_type, UnsetType) or not isinstance(next_bio, UnsetType)

        async with client.get_transaction() as session:
            locked = await executors.lock_party_for_update(
                session=session,
                party_id=normalized_party_id,
                server_id=normalized_server_id,
            )
            if locked is None:
                return None

            expired = await executors.delete_expired_party_member_rows(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
            )
            expired_ids = set(expired[0].user_ids) if expired else set()
            active_ids = set(_active_member_ids(party=locked, expired_user_ids=expired_ids, now=now))
            found = normalized_user_id in active_ids

            if (not found or not has_changes) and not expired_ids:
                return UpdatePartyMemberResult(party=locked, found=found)

            if found and has_changes:
                await executors.update_party_member_row(
                    session=session,
                    party_id=normalized_party_id,
                    user_id=normalized_user_id,
                    membership_type=next_type,
                    expires_at=next_expires_at,
                    bio=next_bio,
                )
                await executors.touch_party_updated_at(
                    session=session,
                    party_id=normalized_party_id,
                )

            refreshed = await executors.select_party(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
                include_expired=False,
            )

    assert refreshed is not None
    return UpdatePartyMemberResult(party=refreshed, found=found)


async def handle_delete_party_member(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
) -> DeletePartyMemberResult | None:
    """Validates IDs and removes a member from a party while preserving party leaders."""
    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_user_id = normalize_snowflake(user_id, field_name="user_id")

    with pin_clock() as now:
        async with client.get_transaction() as session:
            locked = await executors.lock_party_for_update(
                session=session,
                party_id=normalized_party_id,
                server_id=normalized_server_id,
            )
            if locked is None:
                return None

            expired = await executors.delete_expired_party_member_rows(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
            )
            expired_ids = set(expired[0].user_ids) if expired else set()
            was_active = normalized_user_id in set(
                _active_member_ids(party=locked, expired_user_ids=expired_ids, now=now)
            )

            deleted = False
            if was_active:
                deleted = await executors.delete_party_member_row(
                    session=session,
                    party_id=normalized_party_id,
                    user_id=normalized_user_id,
                )
                if deleted:
                    await executors.touch_party_updated_at(
                        session=session,
                        party_id=normalized_party_id,
                    )

            if not deleted and not expired_ids:
                return DeletePartyMemberResult(party=locked, deleted=False)

            refreshed = await executors.select_party(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
                include_expired=False,
            )

    assert refreshed is not None
    return DeletePartyMemberResult(party=refreshed, deleted=deleted)


async def handle_create_party_leaders(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
) -> CreatePartyLeadersResult | None:
    """Validates leader IDs, enforces `PARTY_MAX_LEADERS`, and inserts new leader rows."""
    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    deduped_ids = normalize_snowflakes(user_ids, field_name="user_id", param_name="user_ids")
    if not deduped_ids:
        raise ValueError("user_ids must contain at least one user ID")

    with pin_clock() as now:
        async with client.get_transaction() as session:
            locked = await executors.lock_party_for_update(
                session=session,
                party_id=normalized_party_id,
                server_id=normalized_server_id,
            )
            if locked is None:
                return None

            expired = await executors.delete_expired_party_member_rows(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
            )
            existing_leader_ids = set(locked.leader_ids)
            to_create = [uid for uid in deduped_ids if uid not in existing_leader_ids]
            skipped_ids = tuple(uid for uid in deduped_ids if uid in existing_leader_ids)

            if to_create and len(existing_leader_ids) + len(to_create) > PARTY_MAX_LEADERS:
                raise PartyLeaderCapacityError(
                    max_leaders=PARTY_MAX_LEADERS,
                    current_count=len(existing_leader_ids),
                    requested_count=len(to_create),
                )

            if not to_create and not expired:
                return CreatePartyLeadersResult(
                    party=locked,
                    created_user_ids=(),
                    skipped_user_ids=skipped_ids,
                )

            if to_create:
                leader_rows = [
                    PartyLeader(
                        party_id=normalized_party_id,
                        user_id=uid,
                        promoted_at=now,
                    )
                    for uid in to_create
                ]
                await executors.insert_party_leader_rows(session=session, leaders=leader_rows)
                await executors.touch_party_updated_at(
                    session=session,
                    party_id=normalized_party_id,
                )

            refreshed = await executors.select_party(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
                include_expired=False,
            )

    assert refreshed is not None
    return CreatePartyLeadersResult(
        party=refreshed,
        created_user_ids=tuple(to_create),
        skipped_user_ids=skipped_ids,
    )


async def handle_delete_party_leaders(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
) -> DeletePartyLeadersResult | None:
    """Validates leader IDs and deletes matching leader rows from a party."""
    normalized_party_id = normalize_uuid(party_id, field_name="party_id")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    deduped_ids = normalize_snowflakes(user_ids, field_name="user_id", param_name="user_ids")
    if not deduped_ids:
        raise ValueError("user_ids must contain at least one user ID")

    with pin_clock():
        async with client.get_transaction() as session:
            locked = await executors.lock_party_for_update(
                session=session,
                party_id=normalized_party_id,
                server_id=normalized_server_id,
            )
            if locked is None:
                return None

            expired = await executors.delete_expired_party_member_rows(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
            )
            existing_leader_ids = set(locked.leader_ids)
            to_delete = [uid for uid in deduped_ids if uid in existing_leader_ids]
            skipped_ids = tuple(uid for uid in deduped_ids if uid not in existing_leader_ids)

            if not to_delete and not expired:
                return DeletePartyLeadersResult(
                    party=locked,
                    deleted_user_ids=(),
                    skipped_user_ids=skipped_ids,
                )

            deleted_ids: tuple[int, ...] = ()
            if to_delete:
                deleted_list = await executors.delete_party_leader_rows(
                    session=session,
                    party_id=normalized_party_id,
                    user_ids=to_delete,
                )
                deleted_set = set(deleted_list)
                deleted_ids = tuple(uid for uid in to_delete if uid in deleted_set)
                if deleted_ids:
                    await executors.touch_party_updated_at(
                        session=session,
                        party_id=normalized_party_id,
                    )

            refreshed = await executors.select_party(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_party_id,
                include_expired=False,
            )

    assert refreshed is not None
    return DeletePartyLeadersResult(
        party=refreshed,
        deleted_user_ids=deleted_ids,
        skipped_user_ids=skipped_ids,
    )


async def handle_delete_expired_party_members(
    *,
    server_id: SnowflakeInput | None = None,
    party_id: UUIDInput | None = None,
) -> DeleteExpiredPartyMembersResult:
    """Validates optional scope filters and deletes expired temporary party members."""
    normalized_server_id = normalize_optional_snowflake(server_id, field_name="server_id")
    normalized_party_id = normalize_optional_uuid(party_id, field_name="party_id")

    async with client.get_transaction() as session:
        expired_entries = await executors.delete_expired_party_member_rows(
            session=session,
            server_id=normalized_server_id,
            party_id=normalized_party_id,
        )

    return DeleteExpiredPartyMembersResult(
        parties_updated=len(expired_entries),
        members_deleted=sum(len(entry.user_ids) for entry in expired_entries),
        expired_by_party=expired_entries,
    )


async def handle_move_party_member(
    *,
    from_party_id: UUIDInput,
    to_party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
) -> MovePartyMemberResult | None:
    """Atomically moves a member between two parties in `server_id` within one transaction."""
    normalized_from_id = normalize_uuid(from_party_id, field_name="from_party_id")
    normalized_to_id = normalize_uuid(to_party_id, field_name="to_party_id")
    if normalized_from_id == normalized_to_id:
        raise ValueError("from_party_id and to_party_id must be different")
    normalized_server_id = normalize_snowflake(server_id, field_name="server_id")
    normalized_user_id = normalize_snowflake(user_id, field_name="user_id")

    with pin_clock() as now:
        async with client.get_transaction() as session:
            locked_by_id = await executors.lock_parties_for_update(
                session=session,
                server_id=normalized_server_id,
                party_ids=[normalized_from_id, normalized_to_id],
            )
            from_party = locked_by_id.get(normalized_from_id)
            to_party = locked_by_id.get(normalized_to_id)
            if from_party is None or to_party is None:
                return None

            from_expired = await executors.delete_expired_party_member_rows(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_from_id,
            )
            to_expired = await executors.delete_expired_party_member_rows(
                session=session,
                server_id=normalized_server_id,
                party_id=normalized_to_id,
            )

            from_expired_ids = set(from_expired[0].user_ids) if from_expired else set()
            to_expired_ids = set(to_expired[0].user_ids) if to_expired else set()
            from_active_ids = set(_active_member_ids(party=from_party, expired_user_ids=from_expired_ids, now=now))
            to_active_ids = set(_active_member_ids(party=to_party, expired_user_ids=to_expired_ids, now=now))

            removed_from_source = False
            if normalized_user_id in from_active_ids:
                removed_from_source = await executors.delete_party_member_row(
                    session=session,
                    party_id=normalized_from_id,
                    user_id=normalized_user_id,
                )
                if removed_from_source:
                    await executors.touch_party_updated_at(
                        session=session,
                        party_id=normalized_from_id,
                    )

            added_to_destination = normalized_user_id not in to_active_ids
            if added_to_destination:
                if len(to_active_ids) >= PARTY_MAX_MEMBERS:
                    raise PartyCapacityError(
                        max_members=PARTY_MAX_MEMBERS,
                        current_count=len(to_active_ids),
                        requested_count=1,
                    )
                await executors.insert_party_member_rows(
                    session=session,
                    members=[
                        PartyMember(
                            party_id=normalized_to_id,
                            user_id=normalized_user_id,
                            membership_type=PartyMembershipType.PERMANENT,
                            bio=None,
                            joined_at=now,
                            expires_at=None,
                        )
                    ],
                )
                await executors.touch_party_updated_at(
                    session=session,
                    party_id=normalized_to_id,
                )

            updated_from = from_party
            if removed_from_source or from_expired_ids:
                reloaded_from = await executors.select_party(
                    session=session,
                    server_id=normalized_server_id,
                    party_id=normalized_from_id,
                    include_expired=False,
                )
                assert reloaded_from is not None
                updated_from = reloaded_from

            updated_to = to_party
            if added_to_destination or to_expired_ids:
                reloaded_to = await executors.select_party(
                    session=session,
                    server_id=normalized_server_id,
                    party_id=normalized_to_id,
                    include_expired=False,
                )
                assert reloaded_to is not None
                updated_to = reloaded_to

    expired_entries: list[ExpiredPartyMembers] = []
    if from_expired:
        expired_entries.extend(from_expired)
    if to_expired:
        for entry in to_expired:
            filtered_ids = tuple(
                uid for uid in entry.user_ids if not (added_to_destination and uid == normalized_user_id)
            )
            if filtered_ids:
                expired_entries.append(
                    ExpiredPartyMembers(
                        server_id=entry.server_id,
                        party_id=entry.party_id,
                        alias=entry.alias,
                        role_id=entry.role_id,
                        user_ids=filtered_ids,
                    )
                )

    return MovePartyMemberResult(
        from_party=updated_from,
        to_party=updated_to,
        removed_from_source=removed_from_source,
        added_to_destination=added_to_destination,
        expired_entries=tuple(expired_entries),
    )
