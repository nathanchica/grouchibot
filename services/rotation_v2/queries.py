"""Rotation v2 read queries, projections, and autocomplete services."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from data.common.validators import normalize_single_line, validate_positive_snowflake
from data.rotation_v2.cache import get_rotation_channel_cache
from data.rotation_v2.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    MAX_AUTOCOMPLETE_LIMIT,
    RotationStatus,
)
from data.rotation_v2.grid import floor_30m
from data.rotation_v2.protocols import (
    ChannelBindingsLoader,
    RotationChannelCacheProtocol,
    RotationUnitOfWork,
    RotationUnitOfWorkFactory,
)
from data.rotation_v2.types import (
    CachedRotationChannelBinding,
    RotationBlockRecord,
    RotationListEntry,
    RotationListPage,
    RotationRecord,
    RotationSlotAutocompleteEntry,
    RotationSlotRecord,
    RotationSummary,
    RotationTeamAutocompleteEntry,
    RotationTeamRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import (
    GetBlocksInput,
    ListRotationMembersInput,
    ListRotationsInput,
    SearchSlotsInput,
    SearchTeamsInput,
)
from data.user_characters.queries import get_first_user_characters
from data.user_settings.queries import get_user_settings
from services.availability.errors import AvailabilityError
from services.availability.find_parser import parse_availability_find_time
from services.availability.projection import resolve_available_users_at_utc
from services.availability.types import AVAILABILITY_FIND_LOOKAHEAD_DAYS
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    TeamRef,
    build_get_rotation_input,
    ensure_leader_or_admin_in_uow,
    raise_rotation_not_found,
    resolve_rotation_in_uow,
    resolve_team_from_list,
)
from services.rotation_v2.constants import SCHEDULE_VIEW_HOURS
from services.rotation_v2.eligibility import load_character_levels_by_user
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.grid import BlockGapSpan, compute_open_block_gaps, derive_shift_runs, resolve_utc_now
from services.rotation_v2.types import RotationShiftRun
from utils.constants import MAX_BIGINT
from utils.validation import is_enum_member, is_strict_int


@dataclass(frozen=True, slots=True)
class RotationRosterEntry:
    """One roster row enriched with leader status, primary character, and cumulative playtime."""

    user_id: int
    joined_at: datetime
    is_leader: bool
    primary_character_name: str | None = None
    primary_character_level: int | None = None
    total_playtime_seconds: int = 0


@dataclass(frozen=True, slots=True)
class RotationRosterPageResult:
    """Paginated rotation roster listing with display metadata."""

    rotation: RotationRecord
    entries: tuple[RotationRosterEntry, ...]
    page: int
    page_size: int
    total_count: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class RotationAvailableMemberEntry:
    """One available roster member enriched with character name and level."""

    user_id: int
    available_until_utc: datetime
    remaining: timedelta
    extends_beyond_lookahead: bool
    character_name: str | None = None
    character_level: int | None = None


@dataclass(frozen=True, slots=True)
class RotationAvailabilityResult:
    """Result of querying which rotation roster members are available at a target time."""

    rotation: RotationRecord
    target_utc: datetime
    is_now: bool
    requester_timezone: str
    lookahead_days: int
    total_member_count: int
    entries: tuple[RotationAvailableMemberEntry, ...]


@dataclass(frozen=True, slots=True)
class RotationScheduleSlotRow:
    """Schedule timeline row for one slot containing merged runs and open gaps."""

    slot: RotationSlotRecord
    runs: tuple[RotationShiftRun, ...]
    open_gaps: tuple[BlockGapSpan, ...]


@dataclass(frozen=True, slots=True)
class RotationScheduleViewResult:
    """Schedule timeline projection for one team inside a rotation."""

    rotation: RotationRecord
    teams: tuple[RotationTeamRecord, ...]
    selected_team: RotationTeamRecord | None
    window_start_utc: datetime
    window_end_utc: datetime
    now_utc: datetime
    rows: tuple[RotationScheduleSlotRow, ...]


def _clamp_autocomplete_limit(*, limit: int) -> int:
    """Validates a positive autocomplete limit and clamps it to Discord's 25-choice ceiling."""
    if not is_strict_int(limit) or limit < 1:
        raise ValueError("limit must be a positive integer")
    return min(limit, MAX_AUTOCOMPLETE_LIMIT)


def _validate_optional_status(*, status: RotationStatus | None) -> RotationStatus | None:
    """Rejects non-`RotationStatus` values upfront before opening a UoW or short-circuiting."""
    if status is not None and not is_enum_member(status, RotationStatus):
        raise ValueError(f"Unsupported rotation status: {status!r}")
    return status


def _validate_channel_autocomplete_actor(
    *,
    actor: RotationActor | None,
    leader_or_admin_only: bool,
) -> None:
    if leader_or_admin_only and actor is None:
        raise ValueError("actor is required when leader_or_admin_only is True")


def _availability_sort_key(
    entry: RotationAvailableMemberEntry,
) -> tuple[int, int, int, float, int]:
    """Ranks known character level descending, then unscanned chars, then longest remaining."""
    if entry.character_level is not None:
        tier = 0
        neg_level = -entry.character_level
    elif entry.character_name is not None:
        tier = 1
        neg_level = 0
    else:
        tier = 2
        neg_level = 0
    beyond_rank = 0 if entry.extends_beyond_lookahead else 1
    return (
        tier,
        neg_level,
        beyond_rank,
        -entry.remaining.total_seconds(),
        entry.user_id,
    )


def _make_channel_bindings_loader(
    *,
    server_id: int,
    uow_factory: RotationUnitOfWorkFactory | None,
) -> ChannelBindingsLoader | None:
    """Builds a cache-miss loader bound to `uow_factory` when callers inject one."""
    if uow_factory is None:
        return None

    async def _load() -> tuple[CachedRotationChannelBinding, ...]:
        return await run_uow_with_retry(
            lambda uow: uow.rotations.list_channel_bindings(server_id=server_id),
            uow_factory=uow_factory,
            idempotent=True,
            operation_name="rotation_v2.load_server_channel_bindings",
        )

    return _load


async def _resolve_channel_autocomplete_rotation(
    *,
    uow: RotationUnitOfWork,
    server_id: int,
    channel_id: int,
    actor: RotationActor | None,
    leader_or_admin_only: bool,
) -> RotationRecord | None:
    """Authoritatively resolves the channel-bound rotation in DB and enforces leader/admin access."""
    try:
        rotation = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=RotationRef.by_channel(channel_id),
            lock=False,
        )
        if leader_or_admin_only:
            assert actor is not None
            await ensure_leader_or_admin_in_uow(
                uow=uow,
                rotation=rotation,
                actor=actor,
                action="autocomplete",
            )
    except RotationV2ServiceError as err:
        if err.code in (
            RotationV2ErrorCode.PERMISSION_DENIED,
            RotationV2ErrorCode.ROTATION_NOT_FOUND,
            RotationV2ErrorCode.CHANNEL_NOT_BOUND,
        ):
            return None
        raise
    return rotation


async def list_rotations(
    *,
    server_id: int,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_PAGE_SIZE,
    alias_prefix: str = "",
    status: RotationStatus | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationListPage:
    """Returns a paginated, alias-sorted list of rotations for `server_id`."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validated_status = _validate_optional_status(status=status)
    payload = ListRotationsInput(
        server_id=server_id,
        page=page,
        page_size=page_size,
        alias_prefix=alias_prefix,
        status=validated_status,
    )
    # Invalid alias prefixes coerce to None; return empty without opening a DB session.
    if payload.alias_prefix is None:
        return RotationListPage(
            entries=(),
            page=0,
            page_size=payload.page_size,
            total_count=0,
            total_pages=1,
        )
    return await run_uow_with_retry(
        lambda uow: uow.rotations.list_page(payload),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.list_rotations",
    )


async def get_rotation_view(
    *,
    server_id: int,
    rotation: RotationRef,
    viewer_user_id: int | None = None,
    now_utc: datetime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationSummary:
    """Loads a full overview summary for a rotation including optional viewer membership and active holders."""
    _, normalized_alias = build_get_rotation_input(server_id=server_id, ref=rotation)
    if viewer_user_id is not None:
        validate_positive_snowflake(value=viewer_user_id, field_name="viewer_user_id")

    async def _operation(uow: RotationUnitOfWork) -> RotationSummary:
        now = resolve_utc_now(curr_time=now_utc)
        # Skip the extra rotation lookup when the caller already passed a rotation UUID.
        if rotation.rotation_id is not None:
            target_rotation_id = rotation.rotation_id
            resolved_alias = normalized_alias
        else:
            loaded = await resolve_rotation_in_uow(
                uow=uow,
                server_id=server_id,
                ref=rotation,
                lock=False,
                action="view",
            )
            target_rotation_id = loaded.id
            resolved_alias = loaded.alias
        summary = await uow.rotations.get_summary(
            server_id=server_id,
            rotation_id=target_rotation_id,
            member_user_id=viewer_user_id,
            as_of_utc=now,
        )
        if summary is None:
            raise_rotation_not_found(ref=rotation, normalized_alias=resolved_alias, action="view")
        return summary

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.get_rotation_view",
    )


async def list_rotation_roster_page(
    *,
    server_id: int,
    rotation: RotationRef,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    leaders_first: bool = True,
    include_character_info: bool = True,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationRosterPageResult:
    """Returns a paginated roster view enriched with leader flags, playtime totals, and characters."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    if not is_strict_int(page) or page < 0 or page > MAX_BIGINT:
        raise ValueError("page must be a non-negative integer")
    if not is_strict_int(page_size) or page_size < 1 or page_size > MAX_BIGINT:
        raise ValueError("page_size must be a positive integer")

    async def _load_page(
        uow: RotationUnitOfWork,
    ) -> tuple[RotationRecord, tuple[int, ...], dict[int, int], tuple[tuple[int, datetime], ...], int, int, int, int]:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="view",
        )
        members_page = await uow.roster.list_members_page(
            ListRotationMembersInput(
                rotation_id=loaded.id,
                server_id=server_id,
                page=page,
                page_size=page_size,
                leaders_first=leaders_first,
            )
        )
        member_ids = tuple(member.user_id for member in members_page.members)
        leader_ids: tuple[int, ...] = ()
        totals_by_user: dict[int, int] = {}
        if member_ids:
            leaders = await uow.roster.list_leaders(rotation_id=loaded.id)
            leader_ids = tuple(leader.user_id for leader in leaders)
            totals = await uow.playtime.get_totals(rotation_id=loaded.id, user_ids=member_ids)
            totals_by_user = {total.user_id: total.total_seconds for total in totals}
        raw_members = tuple((member.user_id, member.joined_at) for member in members_page.members)
        return (
            loaded,
            leader_ids,
            totals_by_user,
            raw_members,
            members_page.page,
            members_page.page_size,
            members_page.total_count,
            members_page.total_pages,
        )

    (
        loaded_rotation,
        leader_ids,
        totals_by_user,
        raw_members,
        resolved_page,
        resolved_page_size,
        total_count,
        total_pages,
    ) = await run_uow_with_retry(
        _load_page,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.list_rotation_roster_page",
    )

    if not raw_members:
        return RotationRosterPageResult(
            rotation=loaded_rotation,
            entries=(),
            page=resolved_page,
            page_size=resolved_page_size,
            total_count=total_count,
            total_pages=total_pages,
        )

    # Enrich with primary characters and cached ClassicRank levels outside the DB transaction.
    char_names_by_user: dict[int, str] = {}
    levels_by_user: dict[int, int] = {}
    if include_character_info:
        member_ids = tuple(uid for uid, _ in raw_members)
        first_chars = await get_first_user_characters(user_ids=member_ids)
        char_names_by_user = {uid: char.name for uid, char in first_chars.items()}
        levels_by_user = await load_character_levels_by_user(
            character_names_by_user=char_names_by_user,
            log_context=f"rotation v2 roster page in server {server_id}",
        )

    leader_id_set = set(leader_ids)
    entries = tuple(
        RotationRosterEntry(
            user_id=uid,
            joined_at=joined_at,
            is_leader=(uid in leader_id_set),
            primary_character_name=char_names_by_user.get(uid),
            primary_character_level=levels_by_user.get(uid),
            total_playtime_seconds=totals_by_user.get(uid, 0),
        )
        for uid, joined_at in raw_members
    )
    return RotationRosterPageResult(
        rotation=loaded_rotation,
        entries=entries,
        page=resolved_page,
        page_size=resolved_page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


async def get_rotation_availability(
    *,
    server_id: int,
    rotation: RotationRef,
    requester_user_id: int,
    raw_when: str | None = None,
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS,
    now_utc: datetime | None = None,
    use_cache: bool = True,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationAvailabilityResult:
    """Lists roster members available at `raw_when` (default now), ranked by character level."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    validate_positive_snowflake(value=requester_user_id, field_name="requester_user_id")
    if not is_strict_int(lookahead_days) or lookahead_days < 1:
        raise ValueError("lookahead_days must be a positive integer")

    now = resolve_utc_now(curr_time=now_utc)
    settings = await get_user_settings(user_id=requester_user_id, use_cache=use_cache)
    if settings.timezone is None:
        raise AvailabilityError.timezone_required(user_id=requester_user_id, action="find")

    parsed_when = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=now,
        timezone=settings.timezone,
    )

    async def _load_roster(uow: RotationUnitOfWork) -> tuple[RotationRecord, tuple[int, ...]]:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="availability",
        )
        members = await uow.roster.list_all_members(rotation_id=loaded.id)
        return loaded, tuple(member.user_id for member in members)

    loaded_rotation, member_ids = await run_uow_with_retry(
        _load_roster,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.get_rotation_availability",
    )
    if not member_ids:
        return RotationAvailabilityResult(
            rotation=loaded_rotation,
            target_utc=parsed_when.target_utc,
            is_now=parsed_when.is_now,
            requester_timezone=settings.timezone,
            lookahead_days=lookahead_days,
            total_member_count=0,
            entries=(),
        )

    available_windows = await resolve_available_users_at_utc(
        user_ids=member_ids,
        target_utc=parsed_when.target_utc,
        lookahead_days=lookahead_days,
    )
    if not available_windows:
        return RotationAvailabilityResult(
            rotation=loaded_rotation,
            target_utc=parsed_when.target_utc,
            is_now=parsed_when.is_now,
            requester_timezone=settings.timezone,
            lookahead_days=lookahead_days,
            total_member_count=len(member_ids),
            entries=(),
        )

    available_ids = tuple(window.user_id for window in available_windows)
    first_chars = await get_first_user_characters(user_ids=available_ids)
    char_names_by_user = {uid: char.name for uid, char in first_chars.items()}
    levels_by_user = await load_character_levels_by_user(
        character_names_by_user=char_names_by_user,
        log_context=f"rotation v2 availability query in server {server_id}",
    )

    entries = [
        RotationAvailableMemberEntry(
            user_id=window.user_id,
            available_until_utc=window.available_until_utc,
            remaining=window.remaining,
            extends_beyond_lookahead=window.extends_beyond_lookahead,
            character_name=char_names_by_user.get(window.user_id),
            character_level=levels_by_user.get(window.user_id),
        )
        for window in available_windows
    ]
    entries.sort(key=_availability_sort_key)
    return RotationAvailabilityResult(
        rotation=loaded_rotation,
        target_utc=parsed_when.target_utc,
        is_now=parsed_when.is_now,
        requester_timezone=settings.timezone,
        lookahead_days=lookahead_days,
        total_member_count=len(member_ids),
        entries=tuple(entries),
    )


async def get_rotation_schedule(
    *,
    server_id: int,
    rotation: RotationRef,
    team: TeamRef | str | None = None,
    now_utc: datetime | None = None,
    window_hours: int = SCHEDULE_VIEW_HOURS,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> RotationScheduleViewResult:
    """Projects a team's schedule window into merged player shift runs and OPEN gaps."""
    build_get_rotation_input(server_id=server_id, ref=rotation)
    if not is_strict_int(window_hours) or window_hours < 1:
        raise ValueError("window_hours must be a positive integer")

    now = resolve_utc_now(curr_time=now_utc)
    window_start = floor_30m(ts=now)
    window_end = window_start + timedelta(hours=window_hours)

    async def _operation(uow: RotationUnitOfWork) -> RotationScheduleViewResult:
        loaded = await resolve_rotation_in_uow(
            uow=uow,
            server_id=server_id,
            ref=rotation,
            lock=False,
            action="schedule",
        )
        teams = await uow.structure.list_teams(server_id=server_id, rotation_id=loaded.id)
        if not teams:
            if team is not None:
                resolve_team_from_list(teams=(), team=team, alias=loaded.alias)
            return RotationScheduleViewResult(
                rotation=loaded,
                teams=(),
                selected_team=None,
                window_start_utc=window_start,
                window_end_utc=window_end,
                now_utc=now,
                rows=(),
            )

        selected_team = teams[0] if team is None else resolve_team_from_list(teams=teams, team=team, alias=loaded.alias)
        slots = await uow.structure.list_slots(
            server_id=server_id,
            rotation_id=loaded.id,
            team_id=selected_team.id,
        )
        if not slots:
            return RotationScheduleViewResult(
                rotation=loaded,
                teams=teams,
                selected_team=selected_team,
                window_start_utc=window_start,
                window_end_utc=window_end,
                now_utc=now,
                rows=(),
            )

        # Stopped rotations display every slot as fully open alongside any pre-start seed metadata on `row.slot`.
        if loaded.status is not RotationStatus.RUNNING:
            full_open_gap = (BlockGapSpan(start_utc=window_start, end_utc=window_end),)
            rows = tuple(RotationScheduleSlotRow(slot=slot, runs=(), open_gaps=full_open_gap) for slot in slots)
            return RotationScheduleViewResult(
                rotation=loaded,
                teams=teams,
                selected_team=selected_team,
                window_start_utc=window_start,
                window_end_utc=window_end,
                now_utc=now,
                rows=rows,
            )

        blocks = await uow.schedule.get_blocks(
            GetBlocksInput(
                rotation_id=loaded.id,
                server_id=server_id,
                start_utc=window_start,
                end_utc=window_end,
                team_id=selected_team.id,
            )
        )
        blocks_by_slot: dict[UUID, list[RotationBlockRecord]] = {}
        for block in blocks:
            blocks_by_slot.setdefault(block.slot_id, []).append(block)

        rows_list: list[RotationScheduleSlotRow] = []
        for slot in slots:
            slot_blocks: Sequence[RotationBlockRecord] = blocks_by_slot.get(slot.id, ())
            runs = derive_shift_runs(blocks=slot_blocks, split_on_new_stint=False)
            occupied = tuple(block.block_start_utc for block in slot_blocks)
            open_gaps = compute_open_block_gaps(
                start_utc=window_start,
                end_utc=window_end,
                occupied_block_starts=occupied,
            )
            rows_list.append(
                RotationScheduleSlotRow(
                    slot=slot,
                    runs=runs,
                    open_gaps=open_gaps,
                )
            )

        return RotationScheduleViewResult(
            rotation=loaded,
            teams=teams,
            selected_team=selected_team,
            window_start_utc=window_start,
            window_end_utc=window_end,
            now_utc=now,
            rows=tuple(rows_list),
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.get_rotation_schedule",
    )


async def search_rotations_autocomplete(
    *,
    server_id: int,
    actor: RotationActor,
    admin_only: bool = False,
    prefix: str = "",
    limit: int = MAX_AUTOCOMPLETE_LIMIT,
    status: RotationStatus | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> tuple[RotationListEntry, ...]:
    """Returns up to 25 matching rotation autocomplete entries respecting `admin_only` gating."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    effective_limit = _clamp_autocomplete_limit(limit=limit)
    validated_status = _validate_optional_status(status=status)
    if admin_only and not actor.is_server_admin:
        return ()
    payload = ListRotationsInput(
        server_id=server_id,
        page=0,
        page_size=effective_limit,
        alias_prefix=prefix,
        status=validated_status,
    )
    # Invalid alias prefixes coerce to None; return empty without opening a DB session.
    if payload.alias_prefix is None:
        return ()

    page = await run_uow_with_retry(
        lambda uow: uow.rotations.list_page(payload),
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.search_rotations_autocomplete",
    )
    return page.entries


async def search_teams_autocomplete(
    *,
    server_id: int,
    channel_id: int,
    actor: RotationActor | None = None,
    leader_or_admin_only: bool = False,
    query: str = "",
    limit: int = MAX_AUTOCOMPLETE_LIMIT,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> tuple[RotationTeamAutocompleteEntry, ...]:
    """Returns team autocomplete entries for a bound rotation channel with cache fast-exit."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_positive_snowflake(value=channel_id, field_name="channel_id")
    _validate_channel_autocomplete_actor(actor=actor, leader_or_admin_only=leader_or_admin_only)
    effective_limit = _clamp_autocomplete_limit(limit=limit)

    resolved_cache = channel_cache if channel_cache is not None else get_rotation_channel_cache()
    binding = await resolved_cache.get_or_load_binding(
        server_id=server_id,
        channel_id=channel_id,
        loader=_make_channel_bindings_loader(server_id=server_id, uow_factory=uow_factory),
    )
    if binding is None:
        return ()

    async def _operation(uow: RotationUnitOfWork) -> tuple[RotationTeamAutocompleteEntry, ...]:
        # Re-resolve authoritatively by channel_id for non-admin leader checks so cache drift
        # cannot authorize the wrong rotation. Server admins bypass leader lookup and search_teams
        # already scopes by (server_id, channel_id).
        needs_auth = leader_or_admin_only and not (actor is not None and actor.is_server_admin)
        if needs_auth:
            authorized = await _resolve_channel_autocomplete_rotation(
                uow=uow,
                server_id=server_id,
                channel_id=channel_id,
                actor=actor,
                leader_or_admin_only=True,
            )
            if authorized is None:
                return ()
        return await uow.structure.search_teams(
            SearchTeamsInput(
                server_id=server_id,
                channel_id=channel_id,
                query=query,
                limit=effective_limit,
            )
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.search_teams_autocomplete",
    )


async def search_slots_autocomplete(
    *,
    server_id: int,
    channel_id: int,
    actor: RotationActor | None = None,
    leader_or_admin_only: bool = False,
    query: str = "",
    team: TeamRef | str | None = None,
    limit: int = MAX_AUTOCOMPLETE_LIMIT,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> tuple[RotationSlotAutocompleteEntry, ...]:
    """Returns slot autocomplete entries for a bound rotation channel with optional team scoping."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_positive_snowflake(value=channel_id, field_name="channel_id")
    _validate_channel_autocomplete_actor(actor=actor, leader_or_admin_only=leader_or_admin_only)
    effective_limit = _clamp_autocomplete_limit(limit=limit)

    resolved_cache = channel_cache if channel_cache is not None else get_rotation_channel_cache()
    binding = await resolved_cache.get_or_load_binding(
        server_id=server_id,
        channel_id=channel_id,
        loader=_make_channel_bindings_loader(server_id=server_id, uow_factory=uow_factory),
    )
    if binding is None:
        return ()

    async def _operation(uow: RotationUnitOfWork) -> tuple[RotationSlotAutocompleteEntry, ...]:
        # Treat blank or invisible-only team names as unfiltered whether passed as str or TeamRef.
        raw_team_name = team if isinstance(team, str) else (team.name if team is not None else None)
        if isinstance(team, str) or (team is not None and team.team_id is None):
            normalized_team = normalize_single_line(text=raw_team_name or "")
            team_ref = TeamRef.by_name(normalized_team) if normalized_team is not None else None
        else:
            team_ref = team
        needs_auth = leader_or_admin_only and not (actor is not None and actor.is_server_admin)
        needs_rotation = needs_auth or (team_ref is not None and team_ref.team_id is None)
        rotation: RotationRecord | None = None
        if needs_rotation:
            # Resolve authoritatively by channel_id so auth, team name lookup, and search stay aligned.
            rotation = await _resolve_channel_autocomplete_rotation(
                uow=uow,
                server_id=server_id,
                channel_id=channel_id,
                actor=actor,
                leader_or_admin_only=needs_auth,
            )
            if rotation is None:
                return ()

        team_id: UUID | None = None
        if team_ref is not None:
            if team_ref.team_id is not None:
                team_id = team_ref.team_id
            else:
                assert rotation is not None
                teams = await uow.structure.list_teams(server_id=server_id, rotation_id=rotation.id)
                try:
                    matched = resolve_team_from_list(teams=teams, team=team_ref, alias=rotation.alias)
                except RotationV2ServiceError as err:
                    if err.code is RotationV2ErrorCode.TEAM_NOT_FOUND:
                        return ()
                    raise
                team_id = matched.id

        return await uow.structure.search_slots(
            SearchSlotsInput(
                server_id=server_id,
                channel_id=channel_id,
                query=query,
                team_id=team_id,
                limit=effective_limit,
            )
        )

    return await run_uow_with_retry(
        _operation,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.search_slots_autocomplete",
    )
