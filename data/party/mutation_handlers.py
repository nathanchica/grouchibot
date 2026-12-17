from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from data.client import ClientCacheScope
from data.common.errors import (
    DuplicateRecordError,
    PartyCapacityError,
    PartyChannelAlreadyAssignedError,
    PartyLeaderCapacityError,
    is_check_violation,
    is_unique_violation,
)
from data.common.retry import run_transaction
from data.common.types import SnowflakeInput, UUIDInput
from data.common.validators import ensure_utc_datetime
from data.party import executors
from data.party.constants import (
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyKind,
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
    UpdatePartyResult,
)
from data.party.validators import (
    CreatePartyInput,
    CreatePartyMembersInput,
    DeleteExpiredPartyMembersInput,
    DeletePartyInput,
    DeletePartyMemberInput,
    MovePartyMemberInput,
    PartyLeadersInput,
    UpdatePartyInput,
    UpdatePartyMemberInput,
)
from data.rotation.cache import (
    delete_cached_channel_binding,
    run_rotation_channel_mutation,
    sync_cached_party_channel_binding,
)
from utils.types import UNSET, UnsetType


def _translate_party_unique_error(
    *,
    err: IntegrityError,
    server_id: int,
    alias: str | UnsetType = UNSET,
    role_id: int | UnsetType | None = UNSET,
    channel_id: int | UnsetType | None = UNSET,
) -> DuplicateRecordError | None:
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_id_alias"):
        alias_label = "" if isinstance(alias, UnsetType) else alias
        return DuplicateRecordError(f"Party alias '{alias_label}' already exists in server '{server_id}'")
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_role_id"):
        role_label = "" if isinstance(role_id, UnsetType) else role_id
        return DuplicateRecordError(f"Party role_id '{role_label}' is already assigned in server '{server_id}'")
    if is_unique_violation(exc=err, constraint_name="uq_parties_server_channel_id"):
        if isinstance(channel_id, int) and not isinstance(channel_id, bool):
            return PartyChannelAlreadyAssignedError(channel_id=channel_id, owner_alias=None)
        return DuplicateRecordError(f"Party channel_id is already assigned in server '{server_id}'")
    if is_unique_violation(exc=err):
        return DuplicateRecordError("Duplicate party record")
    return None


def _active_member_ids(*, party: Party, expired_user_ids: set[int], curr_time: datetime) -> list[int]:
    return [
        member.user_id
        for member in party.members
        if member.user_id not in expired_user_ids and (member.expires_at is None or member.expires_at > curr_time)
    ]


def _extract_expired_user_ids(entries: tuple[ExpiredPartyMembers, ...]) -> set[int]:
    return {uid for entry in entries for uid in entry.user_ids}


def _filter_expired_entries(
    *,
    entries: tuple[ExpiredPartyMembers, ...],
    exclude_user_ids: set[int],
) -> tuple[ExpiredPartyMembers, ...]:
    if not entries or not exclude_user_ids:
        return entries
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


@dataclass(frozen=True, slots=True)
class _LockedPartyContext:
    session: AsyncSession
    curr_time: datetime
    party: Party
    expired: tuple[ExpiredPartyMembers, ...]
    expired_ids: set[int]
    active_ids: set[int]


async def _run_locked_party_tx[T](
    *,
    party_id: UUID,
    server_id: int,
    curr_time: datetime,
    operation: Callable[[_LockedPartyContext], Awaitable[T]],
    channel_cache_on_commit: Callable[[T | None, ClientCacheScope], None] | None = None,
) -> T | None:
    async def _write(session: AsyncSession) -> T | None:
        locked = await executors.lock_party_for_update(
            session=session,
            party_id=party_id,
            server_id=server_id,
        )
        if locked is None:
            return None

        expired = await executors.delete_expired_party_member_rows(
            session=session,
            curr_time=curr_time,
            server_id=server_id,
            party_id=party_id,
        )
        expired_ids = _extract_expired_user_ids(expired)
        active_ids = set(_active_member_ids(party=locked, expired_user_ids=expired_ids, curr_time=curr_time))
        ctx = _LockedPartyContext(
            session=session,
            curr_time=curr_time,
            party=locked,
            expired=expired,
            expired_ids=expired_ids,
            active_ids=active_ids,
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


async def _reload_party_after_write(
    *,
    session: AsyncSession,
    server_id: int,
    party_id: UUID,
    curr_time: datetime,
) -> Party:
    session.expire_all()
    reloaded = await executors.select_party(
        session=session,
        curr_time=curr_time,
        server_id=server_id,
        party_id=party_id,
        include_expired=False,
    )
    if reloaded is None:
        raise NoResultFound(f"Party missing after write for party_id={party_id}, server_id={server_id}")
    return reloaded


async def handle_create_party(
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
    """Validates party inputs and inserts a new party with the creator as initial leader and member."""
    params = CreatePartyInput(
        server_id=server_id,
        name=name,
        alias=alias,
        category=category,
        creator_id=creator_id,
        curr_time=curr_time,
        access=access,
        description=description,
        creator_bio=creator_bio,
        role_id=role_id,
        channel_id=channel_id,
    )

    party_id = uuid4()

    async def _write(session: AsyncSession) -> Party:
        party = Party(
            id=party_id,
            server_id=params.server_id,
            name=params.name,
            alias=params.alias,
            category=params.category,
            access=params.access,
            party_kind=PartyKind.STANDARD,
            description=params.description,
            role_id=params.role_id,
            channel_id=params.channel_id,
            created_by=params.creator_id,
            created_at=params.curr_time,
            updated_at=params.curr_time,
            leaders=[
                PartyLeader(
                    party_id=party_id,
                    user_id=params.creator_id,
                    promoted_at=params.curr_time,
                )
            ],
            members=[
                PartyMember(
                    party_id=party_id,
                    user_id=params.creator_id,
                    membership_type=PartyMembershipType.PERMANENT,
                    bio=params.creator_bio,
                    joined_at=params.curr_time,
                    expires_at=None,
                )
            ],
        )
        try:
            return await executors.insert_party(session=session, party=party)
        except IntegrityError as err:
            translated = _translate_party_unique_error(
                err=err,
                server_id=params.server_id,
                alias=params.alias,
                role_id=params.role_id,
                channel_id=params.channel_id,
            )
            if translated is not None:
                raise translated from err
            raise

    if params.channel_id is not None:
        return await run_rotation_channel_mutation(
            server_id=params.server_id,
            operation=_write,
            on_commit=lambda created, scope: sync_cached_party_channel_binding(party=created, scope=scope),
        )
    return await run_transaction(_write)


async def handle_update_party(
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
    """Validates partial party edits, prunes expired members, and updates the party transactionally."""
    params = UpdatePartyInput(
        party_id=party_id,
        server_id=server_id,
        curr_time=curr_time,
        name=name,
        alias=alias,
        category=category,
        access=access,
        description=description,
        role_id=role_id,
        channel_id=channel_id,
    )

    async def _operation(ctx: _LockedPartyContext) -> UpdatePartyResult:
        if not params.has_metadata_changes and not ctx.expired_ids:
            return UpdatePartyResult(party=ctx.party, expired_entries=())

        if params.has_metadata_changes:
            # Look up any existing party holding this channel so callers get its alias before hitting the unique index.
            if not isinstance(params.channel_id, UnsetType) and params.channel_id is not None:
                conflict_alias = await executors.select_party_alias_by_channel_id(
                    session=ctx.session,
                    server_id=params.server_id,
                    channel_id=params.channel_id,
                    exclude_party_id=params.party_id,
                )
                if conflict_alias is not None:
                    raise PartyChannelAlreadyAssignedError(
                        channel_id=params.channel_id,
                        owner_alias=conflict_alias,
                    )
            try:
                await executors.update_party_row(
                    session=ctx.session,
                    party_id=params.party_id,
                    server_id=params.server_id,
                    curr_time=params.curr_time,
                    name=params.name,
                    alias=params.alias,
                    category=params.category,
                    access=params.access,
                    description=params.description,
                    role_id=params.role_id,
                    channel_id=params.channel_id,
                )
            except IntegrityError as err:
                translated = _translate_party_unique_error(
                    err=err,
                    server_id=params.server_id,
                    alias=params.alias,
                    role_id=params.role_id,
                    channel_id=params.channel_id,
                )
                if translated is not None:
                    raise translated from err
                raise

        refreshed = await _reload_party_after_write(
            session=ctx.session,
            server_id=params.server_id,
            party_id=params.party_id,
            curr_time=params.curr_time,
        )
        return UpdatePartyResult(party=refreshed, expired_entries=ctx.expired)

    touches_channel_cache = not isinstance(params.channel_id, UnsetType) or not isinstance(params.alias, UnsetType)

    def _sync_channel_cache(result: UpdatePartyResult | None, scope: ClientCacheScope) -> None:
        if result is not None:
            sync_cached_party_channel_binding(party=result.party, scope=scope)

    return await _run_locked_party_tx(
        party_id=params.party_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
        channel_cache_on_commit=_sync_channel_cache if touches_channel_cache else None,
    )


async def handle_delete_party(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
) -> Party | None:
    """Validates IDs and deletes a party transactionally."""
    params = DeletePartyInput(party_id=party_id, server_id=server_id)

    async def _write(session: AsyncSession) -> Party | None:
        return await executors.delete_party_row(
            session=session,
            party_id=params.party_id,
            server_id=params.server_id,
        )

    def _on_commit(deleted: Party | None, scope: ClientCacheScope) -> None:
        if deleted is not None and deleted.channel_id is not None:
            delete_cached_channel_binding(
                server_id=deleted.server_id,
                party_id=deleted.id,
                channel_id=deleted.channel_id,
                scope=scope,
            )

    return await run_rotation_channel_mutation(
        server_id=params.server_id,
        operation=_write,
        on_commit=_on_commit,
    )


async def handle_create_party_members(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    members: Sequence[CreatePartyMemberInput],
    curr_time: datetime,
) -> CreatePartyMembersResult | None:
    """Validates member inputs, enforces party capacity, and inserts new members transactionally."""
    params = CreatePartyMembersInput(
        party_id=party_id,
        server_id=server_id,
        members=members,
        curr_time=curr_time,
    )

    async def _operation(ctx: _LockedPartyContext) -> CreatePartyMembersResult:
        to_create = [item for item in params.members if item.user_id not in ctx.active_ids]
        skipped_ids = tuple(item.user_id for item in params.members if item.user_id in ctx.active_ids)

        if to_create and len(ctx.active_ids) + len(to_create) > PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(ctx.active_ids),
                requested_count=len(to_create),
            )

        if not to_create and not ctx.expired_ids:
            return CreatePartyMembersResult(
                party=ctx.party,
                created_user_ids=(),
                skipped_user_ids=skipped_ids,
                expired_entries=(),
            )

        if to_create:
            new_rows = [
                PartyMember(
                    party_id=params.party_id,
                    user_id=item.user_id,
                    membership_type=item.membership_type,
                    bio=item.bio,
                    joined_at=params.curr_time,
                    expires_at=item.expires_at,
                )
                for item in to_create
            ]
            await executors.insert_party_member_rows(session=ctx.session, members=new_rows)
            if not ctx.expired_ids:
                await executors.touch_party_updated_at(
                    session=ctx.session,
                    party_id=params.party_id,
                    curr_time=params.curr_time,
                )

        refreshed = await _reload_party_after_write(
            session=ctx.session,
            server_id=params.server_id,
            party_id=params.party_id,
            curr_time=params.curr_time,
        )
        created_ids = tuple(item.user_id for item in to_create)
        expired_entries = _filter_expired_entries(entries=ctx.expired, exclude_user_ids=set(created_ids))
        return CreatePartyMembersResult(
            party=refreshed,
            created_user_ids=created_ids,
            skipped_user_ids=skipped_ids,
            expired_entries=expired_entries,
        )

    return await _run_locked_party_tx(
        party_id=params.party_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_update_party_member(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
    membership: PartyMembershipUpdate | UnsetType = UNSET,
    bio: str | UnsetType | None = UNSET,
) -> UpdatePartyMemberResult | None:
    """Validates coupled membership and bio updates for an active party member."""
    params = UpdatePartyMemberInput(
        party_id=party_id,
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
        membership=membership,
        bio=bio,
    )
    next_type, next_expires_at = params.resolved_membership()

    async def _operation(ctx: _LockedPartyContext) -> UpdatePartyMemberResult:
        found = params.user_id in ctx.active_ids
        if found and isinstance(next_expires_at, datetime):
            existing_member = next((m for m in ctx.party.members if m.user_id == params.user_id), None)
            if (
                existing_member is not None
                and existing_member.joined_at is not None
                and next_expires_at <= ensure_utc_datetime(existing_member.joined_at)
            ):
                raise ValueError("expires_at must be after joined_at")

        if (not found or not params.has_changes) and not ctx.expired_ids:
            return UpdatePartyMemberResult(party=ctx.party, found=found, expired_entries=())

        updated = False
        if found and params.has_changes:
            try:
                updated = await executors.update_party_member_row(
                    session=ctx.session,
                    party_id=params.party_id,
                    user_id=params.user_id,
                    membership_type=next_type,
                    expires_at=next_expires_at,
                    bio=params.bio,
                )
            except IntegrityError as err:
                if is_check_violation(
                    exc=err,
                    constraint_name="ck_party_members_membership_expiration_consistency",
                ):
                    raise ValueError("expires_at must be after joined_at") from err
                raise
            found = updated
            if updated and not ctx.expired_ids:
                await executors.touch_party_updated_at(
                    session=ctx.session,
                    party_id=params.party_id,
                    curr_time=params.curr_time,
                )

        if not updated and not ctx.expired_ids:
            return UpdatePartyMemberResult(party=ctx.party, found=found, expired_entries=())

        refreshed = await _reload_party_after_write(
            session=ctx.session,
            server_id=params.server_id,
            party_id=params.party_id,
            curr_time=params.curr_time,
        )
        return UpdatePartyMemberResult(party=refreshed, found=found, expired_entries=ctx.expired)

    return await _run_locked_party_tx(
        party_id=params.party_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_delete_party_member(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> DeletePartyMemberResult | None:
    """Validates IDs and removes a member from a party while preserving party leaders."""
    params = DeletePartyMemberInput(party_id=party_id, server_id=server_id, user_id=user_id, curr_time=curr_time)

    async def _operation(ctx: _LockedPartyContext) -> DeletePartyMemberResult:
        was_active = params.user_id in ctx.active_ids
        deleted = False
        if was_active:
            deleted = await executors.delete_party_member_row(
                session=ctx.session,
                party_id=params.party_id,
                user_id=params.user_id,
            )
            if deleted and not ctx.expired_ids:
                await executors.touch_party_updated_at(
                    session=ctx.session,
                    party_id=params.party_id,
                    curr_time=params.curr_time,
                )

        if not deleted and not ctx.expired_ids:
            return DeletePartyMemberResult(party=ctx.party, deleted=False, expired_entries=())

        refreshed = await _reload_party_after_write(
            session=ctx.session,
            server_id=params.server_id,
            party_id=params.party_id,
            curr_time=params.curr_time,
        )
        return DeletePartyMemberResult(party=refreshed, deleted=deleted, expired_entries=ctx.expired)

    return await _run_locked_party_tx(
        party_id=params.party_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_create_party_leaders(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> CreatePartyLeadersResult | None:
    """Validates leader IDs, enforces `PARTY_MAX_LEADERS`, and inserts new leader rows."""
    params = PartyLeadersInput(party_id=party_id, server_id=server_id, user_ids=user_ids, curr_time=curr_time)

    async def _operation(ctx: _LockedPartyContext) -> CreatePartyLeadersResult:
        existing_leader_ids = set(ctx.party.leader_ids)
        to_create = [uid for uid in params.user_ids if uid not in existing_leader_ids]
        skipped_ids = tuple(uid for uid in params.user_ids if uid in existing_leader_ids)

        if to_create and len(existing_leader_ids) + len(to_create) > PARTY_MAX_LEADERS:
            raise PartyLeaderCapacityError(
                max_leaders=PARTY_MAX_LEADERS,
                current_count=len(existing_leader_ids),
                requested_count=len(to_create),
            )

        if not to_create and not ctx.expired_ids:
            return CreatePartyLeadersResult(
                party=ctx.party,
                created_user_ids=(),
                skipped_user_ids=skipped_ids,
                expired_entries=(),
            )

        if to_create:
            leader_rows = [
                PartyLeader(
                    party_id=params.party_id,
                    user_id=uid,
                    promoted_at=params.curr_time,
                )
                for uid in to_create
            ]
            await executors.insert_party_leader_rows(session=ctx.session, leaders=leader_rows)
            if not ctx.expired_ids:
                await executors.touch_party_updated_at(
                    session=ctx.session,
                    party_id=params.party_id,
                    curr_time=params.curr_time,
                )

        refreshed = await _reload_party_after_write(
            session=ctx.session,
            server_id=params.server_id,
            party_id=params.party_id,
            curr_time=params.curr_time,
        )
        return CreatePartyLeadersResult(
            party=refreshed,
            created_user_ids=tuple(to_create),
            skipped_user_ids=skipped_ids,
            expired_entries=ctx.expired,
        )

    return await _run_locked_party_tx(
        party_id=params.party_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_delete_party_leaders(
    *,
    party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_ids: Iterable[SnowflakeInput],
    curr_time: datetime,
) -> DeletePartyLeadersResult | None:
    """Validates leader IDs and deletes matching leader rows from a party."""
    params = PartyLeadersInput(party_id=party_id, server_id=server_id, user_ids=user_ids, curr_time=curr_time)

    async def _operation(ctx: _LockedPartyContext) -> DeletePartyLeadersResult:
        existing_leader_ids = set(ctx.party.leader_ids)
        to_delete = [uid for uid in params.user_ids if uid in existing_leader_ids]
        skipped_ids = tuple(uid for uid in params.user_ids if uid not in existing_leader_ids)

        if not to_delete and not ctx.expired_ids:
            return DeletePartyLeadersResult(
                party=ctx.party,
                deleted_user_ids=(),
                skipped_user_ids=skipped_ids,
                expired_entries=(),
            )

        deleted_ids: tuple[int, ...] = ()
        if to_delete:
            deleted_list = await executors.delete_party_leader_rows(
                session=ctx.session,
                party_id=params.party_id,
                user_ids=to_delete,
            )
            deleted_set = set(deleted_list)
            deleted_ids = tuple(uid for uid in to_delete if uid in deleted_set)
            skipped_ids = tuple(uid for uid in params.user_ids if uid not in deleted_set)
            if deleted_ids and not ctx.expired_ids:
                await executors.touch_party_updated_at(
                    session=ctx.session,
                    party_id=params.party_id,
                    curr_time=params.curr_time,
                )

        if not deleted_ids and not ctx.expired_ids:
            return DeletePartyLeadersResult(
                party=ctx.party,
                deleted_user_ids=(),
                skipped_user_ids=skipped_ids,
                expired_entries=(),
            )

        refreshed = await _reload_party_after_write(
            session=ctx.session,
            server_id=params.server_id,
            party_id=params.party_id,
            curr_time=params.curr_time,
        )
        return DeletePartyLeadersResult(
            party=refreshed,
            deleted_user_ids=deleted_ids,
            skipped_user_ids=skipped_ids,
            expired_entries=ctx.expired,
        )

    return await _run_locked_party_tx(
        party_id=params.party_id,
        server_id=params.server_id,
        curr_time=params.curr_time,
        operation=_operation,
    )


async def handle_delete_expired_party_members(
    *,
    curr_time: datetime,
    server_id: SnowflakeInput | None = None,
    party_id: UUIDInput | None = None,
) -> DeleteExpiredPartyMembersResult:
    """Validates optional scope filters and deletes expired temporary party members."""
    params = DeleteExpiredPartyMembersInput(curr_time=curr_time, server_id=server_id, party_id=party_id)

    async def _write(session: AsyncSession) -> DeleteExpiredPartyMembersResult:
        expired_entries = await executors.delete_expired_party_member_rows(
            session=session,
            curr_time=params.curr_time,
            server_id=params.server_id,
            party_id=params.party_id,
        )
        return DeleteExpiredPartyMembersResult(
            parties_updated=len(expired_entries),
            members_deleted=sum(len(entry.user_ids) for entry in expired_entries),
            expired_by_party=expired_entries,
        )

    return await run_transaction(_write)


async def handle_move_party_member(
    *,
    from_party_id: UUIDInput,
    to_party_id: UUIDInput,
    server_id: SnowflakeInput,
    user_id: SnowflakeInput,
    curr_time: datetime,
) -> MovePartyMemberResult | None:
    """Atomically moves a member between two parties in `server_id` within one transaction."""
    params = MovePartyMemberInput(
        from_party_id=from_party_id,
        to_party_id=to_party_id,
        server_id=server_id,
        user_id=user_id,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> MovePartyMemberResult | None:
        locked_by_id = await executors.lock_parties_for_update(
            session=session,
            server_id=params.server_id,
            party_ids=sorted((params.from_party_id, params.to_party_id)),
        )
        from_party = locked_by_id.get(params.from_party_id)
        to_party = locked_by_id.get(params.to_party_id)
        if from_party is None or to_party is None:
            return None

        from_expired = await executors.delete_expired_party_member_rows(
            session=session,
            curr_time=params.curr_time,
            server_id=params.server_id,
            party_id=params.from_party_id,
        )
        to_expired = await executors.delete_expired_party_member_rows(
            session=session,
            curr_time=params.curr_time,
            server_id=params.server_id,
            party_id=params.to_party_id,
        )

        from_expired_ids = _extract_expired_user_ids(from_expired)
        to_expired_ids = _extract_expired_user_ids(to_expired)
        from_active_ids = set(
            _active_member_ids(party=from_party, expired_user_ids=from_expired_ids, curr_time=params.curr_time)
        )
        to_active_ids = set(
            _active_member_ids(party=to_party, expired_user_ids=to_expired_ids, curr_time=params.curr_time)
        )

        added_to_destination = params.user_id not in to_active_ids
        if added_to_destination and len(to_active_ids) >= PARTY_MAX_MEMBERS:
            raise PartyCapacityError(
                max_members=PARTY_MAX_MEMBERS,
                current_count=len(to_active_ids),
                requested_count=1,
            )

        removed_from_source = False
        if params.user_id in from_active_ids:
            removed_from_source = await executors.delete_party_member_row(
                session=session,
                party_id=params.from_party_id,
                user_id=params.user_id,
            )
            if removed_from_source and not from_expired_ids:
                await executors.touch_party_updated_at(
                    session=session,
                    party_id=params.from_party_id,
                    curr_time=params.curr_time,
                )

        if added_to_destination:
            await executors.insert_party_member_rows(
                session=session,
                members=[
                    PartyMember(
                        party_id=params.to_party_id,
                        user_id=params.user_id,
                        membership_type=PartyMembershipType.PERMANENT,
                        bio=None,
                        joined_at=params.curr_time,
                        expires_at=None,
                    )
                ],
            )
            if not to_expired_ids:
                await executors.touch_party_updated_at(
                    session=session,
                    party_id=params.to_party_id,
                    curr_time=params.curr_time,
                )

        reload_from = removed_from_source or bool(from_expired_ids)
        reload_to = added_to_destination or bool(to_expired_ids)

        updated_from = from_party
        if reload_from:
            session.expire(from_party)
            reloaded_from = await executors.select_party(
                session=session,
                curr_time=params.curr_time,
                server_id=params.server_id,
                party_id=params.from_party_id,
                include_expired=False,
            )
            if reloaded_from is None:
                raise NoResultFound(
                    f"Source party missing after move for party_id={params.from_party_id}, server_id={params.server_id}"
                )
            updated_from = reloaded_from

        updated_to = to_party
        if reload_to:
            session.expire(to_party)
            reloaded_to = await executors.select_party(
                session=session,
                curr_time=params.curr_time,
                server_id=params.server_id,
                party_id=params.to_party_id,
                include_expired=False,
            )
            if reloaded_to is None:
                raise NoResultFound(
                    f"Destination party missing after move for party_id={params.to_party_id}, "
                    f"server_id={params.server_id}"
                )
            updated_to = reloaded_to

        expired_entries: list[ExpiredPartyMembers] = list(from_expired)
        expired_entries.extend(
            _filter_expired_entries(
                entries=to_expired,
                exclude_user_ids={params.user_id} if added_to_destination else set(),
            )
        )

        return MovePartyMemberResult(
            from_party=updated_from,
            to_party=updated_to,
            removed_from_source=removed_from_source,
            added_to_destination=added_to_destination,
            expired_entries=tuple(expired_entries),
        )

    return await run_transaction(_write)
