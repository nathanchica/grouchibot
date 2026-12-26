"""Discord-free eligibility evaluation and batch candidate loading for rotation v2."""

import asyncio
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from data.availability.queries import get_users_availability
from data.availability.types import UserAvailabilityBatchEntry
from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.grid import floor_30m, require_30m_grid
from data.rotation_v2.types import RotationMemberRecord, RotationOptOutRecord
from data.server_config.queries import get_server_config
from data.timeout.queries import get_user_timeouts
from data.user_characters.models import UserCharacter
from data.user_characters.queries import get_first_user_characters
from services.availability.projection import has_active_overrides, project_user_availability_in_utc
from services.classicrank.snapshots import load_cached_classicrank_characters, lookup_cached_classicrank_record
from services.rotation_v2.engine import EngineCandidateSpec
from services.rotation_v2.grid import index_opt_out_blocks_by_user, project_full_30m_blocks
from utils.timezone import try_parse_zoneinfo

_OVERRIDE_DATE_BUFFER_DAYS: Final[int] = 2


class RotationEligibilityFailure(StrEnum):
    """Specific eligibility requirements a player can fail for a rotation."""

    MISSING_TIMEZONE = "missing_timezone"
    MISSING_CHARACTER = "missing_character"
    MISSING_AVAILABILITY = "missing_availability"
    AVAILABILITY_PAUSED = "availability_paused"
    NOT_IN_SERVER = "not_in_server"
    TIMED_OUT = "timed_out"
    BLOCKED_ROLE = "blocked_role"


HARD_INELIGIBILITY_FAILURES: Final[frozenset[RotationEligibilityFailure]] = frozenset(
    {
        RotationEligibilityFailure.NOT_IN_SERVER,
        RotationEligibilityFailure.TIMED_OUT,
        RotationEligibilityFailure.BLOCKED_ROLE,
    }
)
SOFT_INELIGIBILITY_FAILURES: Final[frozenset[RotationEligibilityFailure]] = frozenset(
    {
        RotationEligibilityFailure.MISSING_TIMEZONE,
        RotationEligibilityFailure.MISSING_CHARACTER,
        RotationEligibilityFailure.MISSING_AVAILABILITY,
        RotationEligibilityFailure.AVAILABILITY_PAUSED,
    }
)


def _empty_role_map() -> Mapping[int, frozenset[int]]:
    return {}


@dataclass(frozen=True, slots=True)
class ServerMembershipSnapshot:
    """Discord-free snapshot of server member presence and role IDs."""

    server_id: int
    is_complete: bool = False
    member_role_ids_by_user: Mapping[int, frozenset[int]] = field(default_factory=_empty_role_map)

    def __post_init__(self) -> None:
        """Validates snowflake IDs and freezes the membership/role mapping."""
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        frozen: dict[int, frozenset[int]] = {}
        for uid, role_ids in self.member_role_ids_by_user.items():
            validate_positive_snowflake(value=uid, field_name="member user_id")
            for role_id in role_ids:
                validate_positive_snowflake(value=role_id, field_name="role_id")
            frozen[uid] = frozenset(role_ids)
        object.__setattr__(self, "member_role_ids_by_user", MappingProxyType(frozen))

    def check_membership(
        self,
        *,
        user_id: int,
        blocked_role_ids: frozenset[int],
    ) -> tuple[RotationEligibilityFailure, ...]:
        """Returns hard server-membership failures for `user_id` using this snapshot."""
        role_ids = self.member_role_ids_by_user.get(user_id)
        if role_ids is None:
            # Only treat absent users as departed when the caller guarantees a complete member list.
            if self.is_complete:
                return (RotationEligibilityFailure.NOT_IN_SERVER,)
            return ()
        if blocked_role_ids and (role_ids & blocked_role_ids):
            return (RotationEligibilityFailure.BLOCKED_ROLE,)
        return ()


@dataclass(frozen=True, slots=True)
class MemberEligibilityResult:
    """Eligibility evaluation outcome and display metadata for one user."""

    user_id: int
    failures: tuple[RotationEligibilityFailure, ...] = ()
    timezone: str | None = None
    primary_character_name: str | None = None
    primary_character_level: int | None = None
    blocked_role_check_skipped: bool = False

    @property
    def is_eligible(self) -> bool:
        """Returns True when all eligibility requirements are satisfied."""
        return not self.failures

    @property
    def has_hard_restriction(self) -> bool:
        """Returns True when the user left the server, is timed out, or holds a blocked role."""
        return any(failure in HARD_INELIGIBILITY_FAILURES for failure in self.failures)

    @property
    def has_soft_failure(self) -> bool:
        """Returns True when the user is missing timezone, character, or active availability."""
        return any(failure in SOFT_INELIGIBILITY_FAILURES for failure in self.failures)


@dataclass(frozen=True, slots=True)
class LoadedSchedulingCandidates:
    """Batch-loaded eligible solver candidates paired with per-user eligibility outcomes."""

    candidates: tuple[EngineCandidateSpec, ...]
    eligibility_by_user: Mapping[int, MemberEligibilityResult]
    ineligible_user_ids: frozenset[int]
    window_start_utc: datetime | None = None
    availability_end_utc: datetime | None = None

    def __post_init__(self) -> None:
        """Validates optional preloaded availability window bounds when supplied."""
        if (self.window_start_utc is None) != (self.availability_end_utc is None):
            raise ValueError("window_start_utc and availability_end_utc must both be provided or both be None")
        if self.window_start_utc is not None and self.availability_end_utc is not None:
            start_utc = require_30m_grid(value=self.window_start_utc, field_name="window_start_utc")
            end_utc = require_30m_grid(value=self.availability_end_utc, field_name="availability_end_utc")
            if end_utc <= start_utc:
                raise ValueError("availability_end_utc must be after window_start_utc")
            object.__setattr__(self, "window_start_utc", start_utc)
            object.__setattr__(self, "availability_end_utc", end_utc)
        # Freeze mutable caller containers to match sibling immutable snapshots.
        candidates_tuple = tuple(self.candidates)
        seen_candidate_ids: set[int] = set()
        for candidate in candidates_tuple:
            if candidate.user_id in seen_candidate_ids:
                raise ValueError("candidates must have unique user_id values")
            seen_candidate_ids.add(candidate.user_id)
        object.__setattr__(self, "candidates", candidates_tuple)
        object.__setattr__(self, "eligibility_by_user", MappingProxyType(dict(self.eligibility_by_user)))
        object.__setattr__(self, "ineligible_user_ids", frozenset(self.ineligible_user_ids))

    def covers_window(self, *, window_start_utc: datetime, availability_end_utc: datetime) -> bool:
        """Returns True when stored bounds cover `[window_start_utc, availability_end_utc]` (or are unspecified)."""
        start_utc = require_30m_grid(value=window_start_utc, field_name="window_start_utc")
        end_utc = require_30m_grid(value=availability_end_utc, field_name="availability_end_utc")
        if end_utc <= start_utc:
            raise ValueError("availability_end_utc must be after window_start_utc")
        if self.window_start_utc is None or self.availability_end_utc is None:
            return True
        return self.window_start_utc <= start_utc and self.availability_end_utc >= end_utc


class SchedulingCandidateLoaderProtocol(Protocol):
    """Async callable interface for loading eligible scheduling candidates for a rotation."""

    async def __call__(
        self,
        *,
        server_id: int,
        members: Sequence[RotationMemberRecord],
        opt_outs: Sequence[RotationOptOutRecord],
        window_start_utc: datetime,
        availability_end_utc: datetime,
        now_utc: datetime,
        membership: ServerMembershipSnapshot | None = None,
        use_cache: bool = True,
    ) -> LoadedSchedulingCandidates: ...


def _dedupe_and_validate_user_ids(*, user_ids: Sequence[int]) -> tuple[int, ...]:
    """Deduplicates `user_ids` preserving order and validates positive Discord snowflakes."""
    deduped_ids = tuple(dict.fromkeys(user_ids))
    for uid in deduped_ids:
        validate_positive_snowflake(value=uid, field_name="user_id")
    return deduped_ids


def _has_active_availability_snapshot(
    *,
    entry: UserAvailabilityBatchEntry,
    tz_info: ZoneInfo | None,
    now_utc: datetime,
) -> bool:
    """Returns True when the user has recurring weekly windows or an active non-day-off override."""
    snapshot = entry.availability
    if snapshot.has_weekly_windows:
        return True
    # Require non-empty windows as well so synthetic empty ADD overrides never count as active.
    non_day_off_overrides = [ov for ov in snapshot.overrides if not ov.is_day_off and ov.windows]
    if not non_day_off_overrides:
        return False
    if tz_info is not None:
        return has_active_overrides(
            overrides=non_day_off_overrides,
            local_now=now_utc.astimezone(tz_info),
        )
    # Without a valid timezone, fall back to UTC date proximity so missing timezone alone
    # does not falsely report missing availability for users with upcoming special dates.
    cutoff_date = now_utc.date() - timedelta(days=1)
    return any(ov.override_date >= cutoff_date for ov in non_day_off_overrides)


async def load_character_levels_by_user(
    *,
    character_names_by_user: Mapping[int, str],
    log_context: str,
) -> dict[int, int]:
    """Looks up cached ClassicRank levels only (never performs upstream HTTP requests)."""
    if not character_names_by_user:
        return {}
    records_by_key = await load_cached_classicrank_characters(
        character_names=tuple(character_names_by_user.values()),
        log_context=log_context,
    )
    levels: dict[int, int] = {}
    for uid, char_name in character_names_by_user.items():
        record = lookup_cached_classicrank_record(records_by_key=records_by_key, character_name=char_name)
        if record is not None:
            levels[uid] = record.level
    return levels


async def _fetch_eligibility_snapshots(
    *,
    server_id: int,
    user_ids: Sequence[int],
    override_anchor_utc: datetime,
    now_utc: datetime,
    use_cache: bool,
    override_end_date: date | None = None,
) -> tuple[dict[int, UserAvailabilityBatchEntry], dict[int, UserCharacter], frozenset[int], frozenset[int]]:
    """Concurrently loads availability, primary characters, active timeouts, and blocked role IDs."""
    override_start_date = override_anchor_utc.date() - timedelta(days=_OVERRIDE_DATE_BUFFER_DAYS)
    availability_entries, first_chars, active_timeouts, server_config = await asyncio.gather(
        get_users_availability(
            user_ids=user_ids,
            override_start_date=override_start_date,
            override_end_date=override_end_date,
            include_paused=True,
        ),
        get_first_user_characters(user_ids=user_ids),
        get_user_timeouts(server_id=server_id, curr_time=now_utc, use_cache=use_cache),
        get_server_config(server_id=server_id, use_cache=use_cache),
    )
    return (
        {entry.user_id: entry for entry in availability_entries},
        first_chars,
        frozenset(timeout.user_id for timeout in active_timeouts),
        frozenset(server_config.blocked_role_ids),
    )


def validate_membership_server(
    *,
    server_id: int,
    membership: ServerMembershipSnapshot | None,
) -> None:
    """Ensures an optional membership snapshot belongs to the requested server."""
    if membership is not None and membership.server_id != server_id:
        raise ValueError(f"membership.server_id ({membership.server_id}) does not match server_id ({server_id})")


def evaluate_member_eligibility_from_snapshots(
    *,
    server_id: int,
    user_ids: Sequence[int],
    availability_entries_by_user: Mapping[int, UserAvailabilityBatchEntry],
    first_characters_by_user: Mapping[int, UserCharacter],
    active_timeout_user_ids: Collection[int],
    blocked_role_ids: Collection[int],
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None = None,
    character_levels_by_user: Mapping[int, int] | None = None,
) -> dict[int, MemberEligibilityResult]:
    """Evaluates all four rotation eligibility rules from preloaded snapshots."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    now = ensure_utc_datetime(now_utc)
    deduped_ids = _dedupe_and_validate_user_ids(user_ids=user_ids)
    timeout_set = frozenset(active_timeout_user_ids)
    for uid in timeout_set:
        validate_positive_snowflake(value=uid, field_name="active_timeout_user_id")
    blocked_roles = frozenset(blocked_role_ids)
    for role_id in blocked_roles:
        validate_positive_snowflake(value=role_id, field_name="blocked_role_id")
    if not deduped_ids:
        return {}

    results: dict[int, MemberEligibilityResult] = {}

    for uid in deduped_ids:
        failures: list[RotationEligibilityFailure] = []
        entry = availability_entries_by_user.get(uid)

        # Rule 1: Personal IANA timezone configured and valid.
        tz_info = try_parse_zoneinfo(timezone=entry.timezone if entry is not None else None)
        valid_tz = entry.timezone if (tz_info is not None and entry is not None) else None
        if tz_info is None:
            failures.append(RotationEligibilityFailure.MISSING_TIMEZONE)

        # Rule 2: At least one registered character (oldest/primary represents the player).
        first_char = first_characters_by_user.get(uid)
        if first_char is None:
            failures.append(RotationEligibilityFailure.MISSING_CHARACTER)

        # Rule 3: Active, unpaused availability (weekly window or active non-day-off override).
        if entry is None or not _has_active_availability_snapshot(entry=entry, tz_info=tz_info, now_utc=now):
            failures.append(RotationEligibilityFailure.MISSING_AVAILABILITY)
        elif entry.availability.is_paused:
            failures.append(RotationEligibilityFailure.AVAILABILITY_PAUSED)

        # Rule 4: Unrestricted server member (present if complete, not timed out, no blocked role).
        if membership is not None:
            failures.extend(membership.check_membership(user_id=uid, blocked_role_ids=blocked_roles))
        if uid in timeout_set:
            failures.append(RotationEligibilityFailure.TIMED_OUT)

        # Flag per user when blocked roles exist and this user's roles could not be verified.
        user_blocked_role_check_skipped = bool(
            blocked_roles
            and (membership is None or (not membership.is_complete and uid not in membership.member_role_ids_by_user))
        )

        results[uid] = MemberEligibilityResult(
            user_id=uid,
            failures=tuple(failures),
            timezone=valid_tz,
            primary_character_name=first_char.name if first_char is not None else None,
            primary_character_level=(
                character_levels_by_user.get(uid) if character_levels_by_user is not None else None
            ),
            blocked_role_check_skipped=user_blocked_role_check_skipped,
        )

    return results


async def load_member_eligibility(
    *,
    server_id: int,
    user_ids: Sequence[int],
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None = None,
    include_character_levels: bool = False,
    use_cache: bool = True,
) -> dict[int, MemberEligibilityResult]:
    """Batch-loads eligibility data from caches/DB and evaluates all rules for `user_ids`."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    now = ensure_utc_datetime(now_utc)
    # Validate user IDs upfront so invalid snowflakes never trigger concurrent DB/cache calls.
    deduped_ids = _dedupe_and_validate_user_ids(user_ids=user_ids)
    if not deduped_ids:
        return {}

    (
        availability_entries_by_user,
        first_chars,
        active_timeout_user_ids,
        blocked_role_ids,
    ) = await _fetch_eligibility_snapshots(
        server_id=server_id,
        user_ids=deduped_ids,
        override_anchor_utc=now,
        now_utc=now,
        use_cache=use_cache,
    )

    levels_by_user: dict[int, int] | None = None
    if include_character_levels and first_chars:
        levels_by_user = await load_character_levels_by_user(
            character_names_by_user={uid: char.name for uid, char in first_chars.items()},
            log_context=f"rotation v2 eligibility check in server {server_id}",
        )

    return evaluate_member_eligibility_from_snapshots(
        server_id=server_id,
        user_ids=deduped_ids,
        availability_entries_by_user=availability_entries_by_user,
        first_characters_by_user=first_chars,
        active_timeout_user_ids=active_timeout_user_ids,
        blocked_role_ids=blocked_role_ids,
        now_utc=now,
        membership=membership,
        character_levels_by_user=levels_by_user,
    )


async def load_scheduling_candidates(
    *,
    server_id: int,
    members: Sequence[RotationMemberRecord],
    opt_outs: Sequence[RotationOptOutRecord],
    window_start_utc: datetime,
    availability_end_utc: datetime,
    now_utc: datetime,
    membership: ServerMembershipSnapshot | None = None,
    use_cache: bool = True,
) -> LoadedSchedulingCandidates:
    """Batch-loads eligible roster members with projected full 30-minute availability and opt-outs."""
    validate_positive_snowflake(value=server_id, field_name="server_id")
    validate_membership_server(server_id=server_id, membership=membership)
    now = ensure_utc_datetime(now_utc)
    window_start = require_30m_grid(value=window_start_utc, field_name="window_start_utc")
    availability_end = require_30m_grid(value=availability_end_utc, field_name="availability_end_utc")
    if availability_end <= window_start:
        raise ValueError("availability_end_utc must be after window_start_utc")

    if not members:
        return LoadedSchedulingCandidates(
            candidates=(),
            eligibility_by_user=MappingProxyType({}),
            ineligible_user_ids=frozenset(),
            window_start_utc=window_start,
            availability_end_utc=availability_end,
        )

    members_by_id: dict[int, RotationMemberRecord] = {}
    for member in members:
        members_by_id.setdefault(member.user_id, member)
    member_user_ids = _dedupe_and_validate_user_ids(user_ids=tuple(members_by_id.keys()))

    # Anchor override loading at or before `now` so future `window_start_utc` values
    # never drop currently active overrides, and bound the upper date to the projection
    # horizon so far-future overrides are not loaded for every roster member on every refill.
    override_anchor_utc = min(window_start, floor_30m(ts=now))
    override_end_date = max(availability_end, now).date() + timedelta(days=_OVERRIDE_DATE_BUFFER_DAYS)

    # Phase 1: Batch-load raw availability entries, primary characters, timeouts, and blocked roles.
    (
        availability_entries_by_user,
        first_chars,
        active_timeout_user_ids,
        blocked_role_ids,
    ) = await _fetch_eligibility_snapshots(
        server_id=server_id,
        user_ids=member_user_ids,
        override_anchor_utc=override_anchor_utc,
        now_utc=now,
        use_cache=use_cache,
        override_end_date=override_end_date,
    )

    eligibility_by_user = evaluate_member_eligibility_from_snapshots(
        server_id=server_id,
        user_ids=member_user_ids,
        availability_entries_by_user=availability_entries_by_user,
        first_characters_by_user=first_chars,
        active_timeout_user_ids=active_timeout_user_ids,
        blocked_role_ids=blocked_role_ids,
        now_utc=now,
        membership=membership,
    )

    # Fallback: members with a persisted availability profile, no weekly windows, and no
    # active override inside the bounded horizon may still have a special-date override
    # further out. Skip profile-less members (updated_at is None) because overrides require
    # a profile FK row, avoiding a wasted DB round-trip on every scheduling pass.
    future_override_check_ids = tuple(
        uid
        for uid, result in eligibility_by_user.items()
        if RotationEligibilityFailure.MISSING_AVAILABILITY in result.failures
        and (entry := availability_entries_by_user.get(uid)) is not None
        and entry.availability.updated_at is not None
    )
    if future_override_check_ids:
        future_entries = await get_users_availability(
            user_ids=future_override_check_ids,
            override_start_date=override_end_date + timedelta(days=1),
            override_end_date=None,
            include_paused=True,
        )
        recheck_entries: dict[int, UserAvailabilityBatchEntry] = {}
        for future_entry in future_entries:
            if not future_entry.availability.overrides:
                continue
            base_entry = availability_entries_by_user.get(future_entry.user_id)
            if base_entry is None:
                continue
            recheck_entries[future_entry.user_id] = replace(
                base_entry,
                availability=replace(
                    base_entry.availability,
                    overrides=(*base_entry.availability.overrides, *future_entry.availability.overrides),
                ),
            )
        if recheck_entries:
            refreshed = evaluate_member_eligibility_from_snapshots(
                server_id=server_id,
                user_ids=tuple(recheck_entries),
                availability_entries_by_user=recheck_entries,
                first_characters_by_user=first_chars,
                active_timeout_user_ids=active_timeout_user_ids,
                blocked_role_ids=blocked_role_ids,
                now_utc=now,
                membership=membership,
            )
            eligibility_by_user.update(refreshed)

    ineligible_user_ids = frozenset(uid for uid, result in eligibility_by_user.items() if not result.is_eligible)

    # Phase 2: Project UTC availability strictly over [window_start, availability_end) and only
    # for eligible members to avoid wasted interval work on the e2-micro host.
    available_blocks_by_user: dict[int, frozenset[datetime]] = {}
    character_names_to_lookup: dict[int, str] = {}
    for uid, result in eligibility_by_user.items():
        if not result.is_eligible or result.timezone is None:
            continue
        # When an incomplete membership snapshot was provided, skip members whose blocked roles
        # could not be verified so they are never auto-scheduled.
        if membership is not None and result.blocked_role_check_skipped:
            continue
        entry = availability_entries_by_user.get(uid)
        if entry is None:
            continue
        intervals = project_user_availability_in_utc(
            weekly_windows=entry.availability.weekly_windows,
            overrides=entry.availability.overrides,
            timezone=result.timezone,
            window_start_utc=window_start,
            window_end_utc=availability_end,
        )
        blocks = project_full_30m_blocks(
            intervals=intervals,
            start_utc=window_start,
            end_utc=availability_end,
        )
        if not blocks:
            continue
        available_blocks_by_user[uid] = blocks
        if result.primary_character_name is not None:
            character_names_to_lookup[uid] = result.primary_character_name

    # Phase 3: Fetch cached ClassicRank levels only for eligible members with available blocks.
    levels_by_user = await load_character_levels_by_user(
        character_names_by_user=character_names_to_lookup,
        log_context=f"rotation v2 scheduling in server {server_id}",
    )
    if levels_by_user:
        for uid, level in levels_by_user.items():
            eligibility_by_user[uid] = replace(eligibility_by_user[uid], primary_character_level=level)

    # Phase 4: Index discrete opt-out blocks and construct immutable solver candidate specs.
    opt_out_blocks_by_user = index_opt_out_blocks_by_user(opt_outs=opt_outs)

    candidates = tuple(
        EngineCandidateSpec(
            user_id=uid,
            joined_at=members_by_id[uid].joined_at,
            sort_order=members_by_id[uid].sort_order,
            character_level=levels_by_user.get(uid),
            available_blocks=blocks,
            opt_out_blocks=opt_out_blocks_by_user.get(uid, frozenset()),
        )
        for uid, blocks in available_blocks_by_user.items()
    )
    return LoadedSchedulingCandidates(
        candidates=candidates,
        eligibility_by_user=MappingProxyType(eligibility_by_user),
        ineligible_user_ids=ineligible_user_ids,
        window_start_utc=window_start,
        availability_end_utc=availability_end,
    )
