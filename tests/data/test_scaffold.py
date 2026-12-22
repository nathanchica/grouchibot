import dataclasses
import importlib
import inspect
from datetime import UTC, date, datetime, timedelta
from typing import get_type_hints
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from data.availability.constants import AvailabilityClearScope, AvailabilityOverrideMode
from data.availability.types import (
    AvailabilityOverride,
    ClearUserAvailabilityResult,
    DeleteExpiredAvailabilityOverridesResult,
    OverrideAvailabilityWindow,
    ReplaceAvailabilityOverridesResult,
    ReplaceWeeklyAvailabilityResult,
    SetUserAvailabilityPausedResult,
    UserAvailabilityBatchEntry,
    UserAvailabilitySnapshot,
    WeeklyAvailabilityWindow,
)
from data.classicrank.types import (
    ClassicRankCharacter,
    ClassicRankGuild,
    ClassicRankGuildPower,
    ClassicRankGuildRosterMember,
)
from data.common.types import SnowflakeInput, UUIDInput
from data.daily_levelup.constants import (
    DAILY_LEVELUP_MAX_ALLOWED_ROLES,
    DAILY_LEVELUP_MESSAGE_MAX_LENGTH,
    DEFAULT_DAILY_LEVELUP_MESSAGE,
)
from data.fame.constants import DEFAULT_FAME_BOARD_PAGE_SIZE
from data.fame.types import FameMessageReactionResult, UserFameTotalEntry, UserFameTotalsPage
from data.metrics.constants import MetricActorType, MetricUserType
from data.metrics.types import (
    ActorActivityInput,
    ActorDayRecord,
    CounterIncrementInput,
    DomainUsageTotals,
    FlushUsageMetricsResult,
    GuildSnapshotInput,
)
from data.party.constants import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    PARTY_MEMBERS_PAGE_SIZE,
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
from data.rotation.constants import (
    DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    DEFAULT_ROTATION_PAGE_SIZE,
    ROTATION_MEMBERS_PAGE_SIZE,
    RotationCheckinStatus,
    RotationFillReason,
    RotationStatus,
)
from data.rotation.models import Rotation
from data.rotation.types import (
    ActiveRosterCharacterRef,
    CachedChannelBinding,
    ClaimableGapDescriptor,
    CreateRotationLeadersResult,
    CreateRotationMembersResult,
    DeleteRotationLeadersResult,
    ExpiredFillPromptRef,
    GuildRotationMemberEntry,
    RemoveRotationMemberResult,
    RotationHistoricalPruneResult,
    RotationListEntry,
    RotationListPage,
    RotationMembersPage,
    RotationSchedulerDueFillRequest,
    RotationSchedulerDueShift,
    RotationSchedulerHorizonCandidate,
    RotationStartupCatchUpResult,
    RotationStickySnapshot,
    RotationSummary,
    RotationTeamSummary,
    StickyChannelState,
    UserRotationRef,
    VacatedRotationShift,
    VacateRotationShiftsForUsersResult,
)
from utils.types import UNSET, UnsetType

EXPECTED_MODULE_FUNCTIONS: dict[str, set[str]] = {
    "data.availability.queries": {
        "get_user_availability",
        "get_users_availability",
    },
    "data.availability.mutations": {
        "replace_weekly_availability",
        "replace_availability_overrides",
        "clear_user_availability",
        "delete_expired_availability_overrides",
        "set_user_availability_paused",
    },
    "data.classicrank.queries": {
        "get_classicrank_character",
        "get_classicrank_characters",
        "get_classicrank_daily_history_for_day",
        "get_latest_prior_classicrank_history",
        "get_daily_levelup_post_server_ids",
        "get_classicrank_guild",
        "get_classicrank_guild_daily_snapshots_for_day",
        "get_latest_prior_classicrank_guild_daily_snapshots",
        "get_classicrank_guild_roster_snapshots_by_ids",
    },
    "data.classicrank.mutations": {
        "delete_classicrank_character",
        "delete_classicrank_characters",
        "upsert_classicrank_character",
        "upsert_classicrank_characters",
        "upsert_classicrank_daily_history",
        "create_classicrank_daily_histories",
        "create_classicrank_daily_history",
        "create_daily_levelup_post",
        "upsert_classicrank_guild",
        "record_classicrank_guild_daily_snapshot",
    },
    "data.guild_roster_watch.queries": {
        "get_guild_roster_watch_config",
        "get_active_guild_roster_watch_configs",
        "get_guild_roster_watch_post_server_ids",
    },
    "data.guild_roster_watch.mutations": {
        "update_guild_roster_watch_config",
        "register_watched_guild",
        "remove_watched_guild",
        "delete_guild_roster_watch_config",
        "create_guild_roster_watch_post",
    },
    "data.daily_levelup.queries": {
        "get_daily_levelup_config",
        "get_active_daily_levelup_configs",
    },
    "data.daily_levelup.mutations": {
        "update_daily_levelup_config",
        "delete_daily_levelup_config",
    },
    "data.server_config.queries": {
        "get_server_config",
    },
    "data.server_config.mutations": {
        "update_server_config",
        "delete_server_config",
    },
    "data.fame.queries": {
        "get_user_fame_total",
        "get_user_fame_totals",
        "has_fame_transaction",
        "get_fame_message",
    },
    "data.fame.mutations": {
        "increment_users_fame",
        "decrement_users_fame",
        "set_users_fame",
        "create_fame_message",
        "record_fame_message_reaction",
    },
    "data.party.queries": {
        "get_party",
        "get_parties",
        "get_party_summary",
        "get_party_members",
        "get_party_role_snapshot",
        "get_party_role_ids",
        "get_next_party_member_expiration",
    },
    "data.party.mutations": {
        "create_party",
        "update_party",
        "delete_party",
        "create_party_members",
        "update_party_member",
        "delete_party_member",
        "create_party_leaders",
        "delete_party_leaders",
        "delete_expired_party_members",
        "move_party_member",
    },
    "data.timeout.queries": {
        "get_user_timeout",
        "get_user_timeouts",
    },
    "data.timeout.mutations": {
        "update_user_timeout",
        "delete_user_timeout",
        "delete_expired_user_timeouts",
    },
    "data.user_characters.queries": {
        "get_user_characters",
        "get_user_character_by_name",
        "get_first_user_characters",
        "get_all_user_characters",
        "get_all_registered_character_user_ids",
    },
    "data.user_characters.mutations": {
        "create_user_character",
        "delete_user_character",
    },
    "data.user_settings.queries": {
        "get_user_settings",
    },
    "data.user_settings.mutations": {
        "update_user_settings",
        "delete_user_settings",
    },
    "data.metrics.queries": {
        "get_usage_counters",
        "get_usage_counter_totals",
        "get_usage_actors",
        "get_usage_actor_days",
        "get_usage_snapshots",
        "get_domain_usage_totals",
    },
    "data.metrics.mutations": {
        "flush_usage_metrics",
        "record_daily_guild_snapshots",
    },
    "data.rotation.queries": {
        "get_rotation",
        "get_rotations",
        "get_rotation_summary",
        "get_rotation_members",
        "get_rotation_teams",
        "get_rotation_team_inspector",
        "get_rotation_team_slots",
        "get_rotation_slots",
        "get_rotation_slot",
        "get_rotation_scheduling_snapshot",
        "get_running_rotations_for_server",
        "find_user_shift_overlap_conflict",
        "search_rotation_teams_autocomplete",
        "search_rotation_slots_autocomplete",
        "get_user_rotations",
        "get_guild_rotation_roster_members",
        "get_rotation_scheduled_holder_ids",
        "get_next_rotation_wake_utc",
        "get_due_checkin_shifts",
        "get_due_unconfirmed_checkin_shifts",
        "get_due_noshow_seeking_fill_shifts",
        "get_due_fill_escalation_requests",
        "get_running_rotations_needing_horizon_replenishment",
        "get_running_rotations_for_sticky_sync",
        "get_rotation_sticky_snapshot",
        "get_active_rotation_roster_first_characters",
    },
    "data.rotation.mutations": {
        "create_rotation",
        "update_rotation",
        "delete_rotation",
        "create_rotation_members",
        "remove_rotation_member",
        "create_rotation_leaders",
        "delete_rotation_leaders",
        "create_rotation_team",
        "rename_rotation_team",
        "delete_rotation_team",
        "create_rotation_slot",
        "rename_rotation_slot",
        "delete_rotation_slot",
        "set_rotation_slot_priorities",
        "sync_rotation_shifts",
        "start_rotation_schedule",
        "stop_rotation_schedule",
        "set_rotation_slot_seed",
        "clear_rotation_slot_seed",
        "apply_rotation_slot_assign",
        "apply_rotation_slot_unassign",
        "apply_rotation_slot_swap",
        "vacate_rotation_shifts_for_users",
        "run_rotation_startup_catch_up",
        "prune_rotation_history",
        "update_rotation_sticky_message_id",
    },
}

EXPECTED_EXECUTOR_FUNCTIONS: dict[str, set[str]] = {
    "data.availability.executors": {
        "select_user_availability_profile",
        "select_users_availability",
        "upsert_user_availability_profile_row",
        "update_user_availability_profile_row",
        "delete_user_availability_profile_row",
        "delete_user_availability_window_rows",
        "insert_user_availability_window_rows",
        "delete_user_availability_override_rows",
        "upsert_user_availability_override_rows",
        "select_expired_availability_override_user_ids",
        "delete_expired_availability_override_rows",
        "delete_empty_availability_profile_rows",
    },
    "data.classicrank.executors": {
        "delete_classicrank_character_row",
        "delete_classicrank_character_rows",
        "select_classicrank_character",
        "select_classicrank_characters",
        "upsert_classicrank_character_row",
        "upsert_classicrank_character_rows",
        "select_classicrank_daily_history_for_day",
        "select_latest_prior_classicrank_history",
        "select_daily_levelup_post_server_ids",
        "upsert_classicrank_daily_history_rows",
        "insert_classicrank_daily_history_rows",
        "insert_classicrank_daily_history_row",
        "insert_daily_levelup_post_row",
        "select_classicrank_guild",
        "upsert_classicrank_guild_row",
        "replace_classicrank_guild_roster_members",
        "insert_classicrank_guild_roster_snapshot_row",
        "select_classicrank_guild_daily_snapshots_for_day",
        "select_latest_prior_classicrank_guild_daily_snapshots",
        "select_classicrank_guild_roster_snapshots_by_ids",
    },
    "data.guild_roster_watch.executors": {
        "select_guild_roster_watch_config",
        "select_active_guild_roster_watch_configs",
        "lock_guild_roster_watch_for_update",
        "upsert_guild_roster_watch_config_row",
        "insert_watched_guild_row",
        "delete_watched_guild_row",
        "delete_guild_roster_watch_config_row",
        "select_guild_roster_watch_post_server_ids",
        "insert_guild_roster_watch_post_row",
    },
    "data.daily_levelup.executors": {
        "select_daily_levelup_config",
        "select_active_daily_levelup_configs",
        "upsert_daily_levelup_config_row",
        "sync_daily_levelup_roles",
        "delete_daily_levelup_config_row",
    },
    "data.server_config.executors": {
        "select_server_config",
        "select_all_server_configs",
        "upsert_server_config_row",
        "sync_server_config_roles",
        "delete_server_config_row",
    },
    "data.fame.executors": {
        "select_user_fame_total",
        "count_server_fame_totals",
        "select_server_fame_totals_page",
        "select_fame_deltas_for_users",
        "select_fame_transaction_exists",
        "select_fame_message",
        "insert_fame_transactions",
        "increment_user_fame_totals",
        "overwrite_user_fame_totals",
        "insert_fame_message",
        "increment_fame_message_join_count",
    },
    "data.party.executors": {
        "select_party",
        "count_parties",
        "select_parties_page",
        "select_party_summary",
        "resolve_party_id",
        "select_party_alias_by_channel_id",
        "count_party_members",
        "select_party_members_page",
        "select_party_role_snapshot",
        "select_party_role_ids",
        "select_next_party_member_expiration",
        "lock_party_for_update",
        "lock_parties_for_update",
        "insert_party",
        "update_party_row",
        "delete_party_row",
        "delete_expired_party_member_rows",
        "insert_party_member_rows",
        "update_party_member_row",
        "delete_party_member_row",
        "insert_party_leader_rows",
        "delete_party_leader_rows",
        "touch_party_updated_at",
    },
    "data.timeout.executors": {
        "select_user_timeout",
        "select_server_timeouts",
        "select_all_active_user_timeouts",
        "upsert_user_timeout_row",
        "delete_user_timeout_row",
        "delete_expired_user_timeout_rows",
    },
    "data.user_characters.executors": {
        "select_user_characters",
        "select_first_user_characters",
        "select_all_user_characters",
        "select_all_registered_character_user_ids",
        "select_user_character_by_normalized_name",
        "lock_user_characters_for_update",
        "insert_user_character_row",
        "delete_user_character_row",
    },
    "data.user_settings.executors": {
        "select_user_settings",
        "upsert_user_settings_row",
        "delete_user_settings_row",
        "lock_user_settings_for_update",
        "lock_user_settings_rows_for_update",
    },
    "data.metrics.executors": {
        "upsert_daily_counter_rows",
        "upsert_daily_actor_rows",
        "upsert_daily_snapshot_rows",
        "select_usage_counters",
        "select_usage_counter_totals",
        "select_usage_actors",
        "select_usage_actor_days",
        "select_usage_snapshots",
        "select_domain_usage_totals",
    },
    "data.rotation.executors.common": {
        "select_all_channel_bindings",
        "select_server_channel_bindings",
        "select_channel_binding_by_channel_id",
        "resolve_rotation_id",
        "lock_rotation_for_update",
        "touch_rotation_updated_at",
    },
    "data.rotation.executors.hooks": {
        "select_user_rotations",
        "select_guild_rotation_roster_members",
        "select_rotation_scheduled_holder_ids",
    },
    "data.rotation.executors.roster": {
        "count_rotation_members",
        "select_rotation_members_page",
        "insert_rotation_member_rows",
        "delete_rotation_member_row",
        "delete_rotation_slot_priorities_for_user",
        "clear_rotation_slot_seeds_for_user",
        "vacate_rotation_shifts_for_user",
        "vacate_rotation_shifts_for_users",
        "insert_rotation_leader_rows",
        "delete_rotation_leader_rows",
    },
    "data.rotation.executors.rotations": {
        "select_rotation",
        "select_rotation_summary",
        "count_rotations",
        "select_rotations_page",
        "insert_rotation",
        "update_rotation_party_row",
        "delete_rotation_row",
    },
    "data.rotation.executors.teams_slots": {
        "select_rotation_teams",
        "select_rotation_team_inspector",
        "select_rotation_team_slots",
        "select_rotation_slots",
        "select_rotation_slot",
        "select_rotation_teams_autocomplete",
        "select_rotation_slots_autocomplete",
        "insert_rotation_team",
        "update_rotation_team_name",
        "delete_rotation_team_row",
        "insert_rotation_slot",
        "update_rotation_slot_name",
        "delete_rotation_slot_row",
        "select_permanent_member_ids_in_set",
        "replace_rotation_slot_priorities",
    },
    "data.rotation.executors.overrides": {
        "select_user_shift_overlap_conflict",
        "select_slot_shifts_in_window",
        "update_rotation_slot_seed",
        "cancel_or_trim_overlapped_fill_requests",
        "insert_rotation_opt_out",
        "apply_slot_interval_override",
        "vacate_contiguous_slot_chain",
        "apply_two_slot_immediate_swap",
    },
    "data.rotation.executors.overrides.common": {
        "select_user_shift_overlap_conflict",
        "select_slot_shifts_in_window",
        "update_rotation_slot_seed",
        "cancel_or_trim_overlapped_fill_requests",
        "insert_rotation_opt_out",
    },
    "data.rotation.executors.overrides.assign": {
        "apply_slot_interval_override",
    },
    "data.rotation.executors.overrides.unassign": {
        "vacate_contiguous_slot_chain",
    },
    "data.rotation.executors.overrides.swap": {
        "apply_two_slot_immediate_swap",
    },
    "data.rotation.executors.scheduler": {
        "select_next_rotation_wake_utc",
        "select_due_checkin_shifts",
        "select_due_unconfirmed_checkin_shifts",
        "select_due_noshow_seeking_fill_shifts",
        "select_due_fill_escalation_requests",
        "select_running_rotations_needing_horizon_replenishment",
        "select_running_rotations_for_sticky_sync",
        "select_rotation_sticky_snapshot",
        "select_active_rotation_roster_first_characters",
        "expire_past_active_fill_requests",
        "mark_missed_pending_checkins_not_required",
        "delete_expired_rotation_history",
        "update_rotation_sticky_message_id",
    },
}


def _assert_google_docstring_complete(
    *, func: object, module_path: str, func_name: str, sig: inspect.Signature
) -> None:
    doc = inspect.getdoc(func)
    assert doc is not None, f"{module_path}.{func_name} must have a docstring"
    assert "Returns:" in doc, f"{module_path}.{func_name} docstring must document Returns:"
    if sig.parameters:
        assert "Args:" in doc, f"{module_path}.{func_name} docstring must document Args:"
        for param_name in sig.parameters:
            assert f"    {param_name}:" in doc, (
                f"{module_path}.{func_name} docstring missing Args entry for {param_name!r}"
            )
    else:
        assert "Args:" not in doc, f"{module_path}.{func_name} has no parameters so docstring should omit Args:"


@pytest.mark.parametrize("module_path", sorted(EXPECTED_MODULE_FUNCTIONS))
def test_scaffold_module_exports_expected_public_functions(module_path: str):
    module = importlib.import_module(module_path)
    public_functions = {
        name
        for name, obj in inspect.getmembers(module, inspect.isfunction)
        if obj.__module__ == module_path and not name.startswith("_")
    }
    assert public_functions == EXPECTED_MODULE_FUNCTIONS[module_path]


@pytest.mark.parametrize(
    ("module_path", "func_name"),
    sorted((module_path, func_name) for module_path, names in EXPECTED_MODULE_FUNCTIONS.items() for func_name in names),
)
def test_scaffold_functions_follow_public_async_keyword_only_contract(
    module_path: str,
    func_name: str,
):
    module = importlib.import_module(module_path)
    func = getattr(module, func_name)

    assert inspect.iscoroutinefunction(func)

    sig = inspect.signature(func)
    assert sig.return_annotation is not inspect.Signature.empty
    type_hints = get_type_hints(func)
    assert "return" in type_hints

    for param_name, param in sig.parameters.items():
        assert param.kind == inspect.Parameter.KEYWORD_ONLY, (
            f"{module_path}.{func_name} parameter {param_name!r} must be keyword-only"
        )
        assert param_name not in {"now", "cutoff", "active_after", "created_at", "updated_at"}
        assert param_name not in {"db", "session", "now"}
        if param_name == "curr_time":
            assert type_hints["curr_time"] is datetime
            assert param.default is inspect.Parameter.empty

    _assert_google_docstring_complete(func=func, module_path=module_path, func_name=func_name, sig=sig)


@pytest.mark.parametrize("module_path", sorted(EXPECTED_EXECUTOR_FUNCTIONS))
def test_executor_modules_export_expected_public_functions(module_path: str):
    module = importlib.import_module(module_path)
    public_functions = {
        name
        for name, obj in inspect.getmembers(module, inspect.isfunction)
        if (obj.__module__ == module_path or obj.__module__.startswith(f"{module_path}.")) and not name.startswith("_")
    }
    assert public_functions == EXPECTED_EXECUTOR_FUNCTIONS[module_path]


@pytest.mark.parametrize(
    ("module_path", "func_name"),
    sorted(
        (module_path, func_name) for module_path, names in EXPECTED_EXECUTOR_FUNCTIONS.items() for func_name in names
    ),
)
def test_executor_functions_follow_async_keyword_only_typed_contract(module_path: str, func_name: str):
    module = importlib.import_module(module_path)
    func = getattr(module, func_name)

    assert inspect.iscoroutinefunction(func)

    sig = inspect.signature(func)
    assert sig.return_annotation is not inspect.Signature.empty
    type_hints = get_type_hints(func)
    assert "return" in type_hints
    assert "session" in sig.parameters
    assert type_hints["session"] is AsyncSession

    for param_name, param in sig.parameters.items():
        assert param.kind == inspect.Parameter.KEYWORD_ONLY, (
            f"{module_path}.{func_name} parameter {param_name!r} must be keyword-only"
        )
        assert param_name not in {"now", "cutoff", "active_after", "created_at", "updated_at"}
        if param_name == "curr_time":
            assert type_hints["curr_time"] is datetime
            assert param.default is inspect.Parameter.empty

    _assert_google_docstring_complete(func=func, module_path=module_path, func_name=func_name, sig=sig)


def test_scaffold_constants_and_common_types():
    assert type(UNSET) is UnsetType
    assert SnowflakeInput == (int | str)
    assert UUIDInput == (UUID | str)

    assert DEFAULT_FAME_BOARD_PAGE_SIZE == 10
    assert DEFAULT_DAILY_LEVELUP_MESSAGE == "Gz to our guildies who've leveled up"
    assert DAILY_LEVELUP_MESSAGE_MAX_LENGTH == 500
    assert DAILY_LEVELUP_MAX_ALLOWED_ROLES == 25
    assert DEFAULT_PARTY_PAGE_SIZE == 25
    assert DEFAULT_PARTY_MEMBERS_PAGE_SIZE == PARTY_MEMBERS_PAGE_SIZE == 15
    assert DEFAULT_ROTATION_PAGE_SIZE == 25
    assert DEFAULT_ROTATION_MEMBERS_PAGE_SIZE == ROTATION_MEMBERS_PAGE_SIZE == 15
    assert PartyMembershipUpdate == (PermanentMembership | TemporaryMembership)


def test_fame_and_party_result_dataclasses_are_frozen():
    curr_time = datetime.now(UTC)
    party_id = uuid4()
    other_party_id = uuid4()

    entry = UserFameTotalEntry(user_id=222, total_fame=5, delta=2)
    fame_page = UserFameTotalsPage(entries=(entry,), page=0, page_size=25, total_count=1, total_pages=1)
    fame_reaction_res = FameMessageReactionResult(
        applied=True,
        message_id=999,
        reply_message_id=1000,
        server_id=111,
        channel_id=555,
        actor_id=222,
        display_target_ids=(333,),
        receiver_ids=(333,),
        emoji_display="👍",
        join_count=1,
    )

    party = Party(
        id=party_id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
    )
    other_party = Party(
        id=other_party_id,
        server_id=111,
        name="Quest Run",
        alias="quest1",
        category=PartyCategory.QUEST,
        access=PartyAccess.PRIVATE,
        created_by=222,
    )
    member = PartyMember(
        party_id=party_id,
        user_id=222,
        membership_type=PartyMembershipType.PERMANENT,
        joined_at=curr_time,
    )
    member_input = CreatePartyMemberInput(user_id=222)

    party_list_entry = PartyListEntry(
        party_id=party_id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=1,
        leader_ids=(222,),
    )
    party_list_page = PartyListPage(
        entries=(party_list_entry,),
        page=0,
        page_size=25,
        total_count=1,
        total_pages=1,
    )
    party_summary = PartySummary(
        party_id=party_id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(222,),
        member_count=1,
    )
    members_page = PartyMembersPage(
        members=(member,),
        page=0,
        page_size=15,
        total_count=1,
        total_pages=1,
    )
    expired = ExpiredPartyMembers(
        server_id=111,
        party_id=party_id,
        alias="boss1",
        role_id=None,
        user_ids=(333,),
    )

    instances: list[tuple[object, str, object]] = [
        (entry, "delta", 99),
        (fame_page, "total_count", 99),
        (fame_reaction_res, "join_count", 99),
        (PermanentMembership(), "expires_at", curr_time),
        (TemporaryMembership(expires_at=curr_time + timedelta(minutes=30)), "expires_at", curr_time),
        (member_input, "user_id", 999),
        (party_list_entry, "member_count", 99),
        (party_list_page, "total_count", 99),
        (party_summary, "member_count", 99),
        (party_summary, "channel_id", 555),
        (members_page, "total_count", 99),
        (PartyRoleSnapshot(alias="boss1", role_id=None, active_member_ids=frozenset({222})), "alias", "other"),
        (CreatePartyMembersResult(party=party, created_user_ids=(333,), skipped_user_ids=()), "created_user_ids", ()),
        (DeletePartyMemberResult(party=party, deleted=True), "deleted", False),
        (UpdatePartyMemberResult(party=party, found=True), "found", False),
        (
            CreatePartyLeadersResult(party=party, created_user_ids=(333,), skipped_user_ids=()),
            "created_user_ids",
            (),
        ),
        (
            DeletePartyLeadersResult(party=party, deleted_user_ids=(333,), skipped_user_ids=()),
            "deleted_user_ids",
            (),
        ),
        (expired, "alias", "other"),
        (
            DeleteExpiredPartyMembersResult(parties_updated=1, members_deleted=1, expired_by_party=(expired,)),
            "members_deleted",
            0,
        ),
        (
            UpdatePartyResult(
                party=party,
                expired_entries=(expired,),
            ),
            "expired_entries",
            (),
        ),
        (
            MovePartyMemberResult(
                from_party=party,
                to_party=other_party,
                removed_from_source=True,
                added_to_destination=True,
                expired_entries=(),
            ),
            "removed_from_source",
            False,
        ),
    ]

    for obj, field_name, new_value in instances:
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)


def test_metrics_result_and_input_dataclasses_are_frozen():
    curr_time = datetime.now(UTC)
    day = curr_time.date()
    counter_in = CounterIncrementInput(
        day=day,
        server_id=111,
        metric_key="cmd.slash.time.ok",
        user_type=MetricUserType.REGULAR,
        delta=1,
    )
    actor_in = ActorActivityInput(
        day=day,
        server_id=111,
        user_id=222,
        user_type=MetricActorType.ADMIN,
        seen_at=curr_time,
    )
    actor_day = ActorDayRecord(day=day, user_id=222, user_type=MetricActorType.REGULAR)
    guild_in = GuildSnapshotInput(server_id=111, member_count=50)
    flush_res = FlushUsageMetricsResult(counters_upserted=1, actors_upserted=1)
    domain_totals = DomainUsageTotals(
        fame_transactions_by_source=(("fame_raise_command", 3),),
        unique_fame_givers=2,
        unique_fame_receivers=2,
        fame_messages_created=1,
        avg_fame_message_joins=1.5,
        active_parties_by_category=(("boss", 1),),
        active_party_members=4,
    )

    for obj, field_name, new_value in (
        (
            ClassicRankCharacter(
                world="windia",
                name="Asianeu",
                display_name="Asianeu",
                level=94,
                fame=220,
            ),
            "level",
            95,
        ),
        (ClassicRankGuildPower(score=41.27, rank=415), "score", 99.0),
        (ClassicRankGuildRosterMember(name="Lumi", level=54), "level", 55),
        (ClassicRankGuild(world="windia", name="ChaneI", members=1), "members", 2),
        (counter_in, "delta", 5),
        (actor_in, "user_id", 999),
        (actor_day, "user_id", 999),
        (guild_in, "member_count", 100),
        (flush_res, "counters_upserted", 9),
        (domain_totals, "unique_fame_givers", 9),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)


def test_availability_dataclasses_are_frozen():
    curr_time = datetime.now(UTC)
    target_date = date(2026, 12, 18)
    weekly_win = WeeklyAvailabilityWindow(day_of_week=0, start_minute=1080, end_minute=1380)
    assert weekly_win.duration_minutes == 300

    same_day_override_win = OverrideAvailabilityWindow(start_minute=600, end_minute=900)
    assert same_day_override_win.duration_minutes == 300
    assert same_day_override_win.spills_overnight is False

    overnight_override_win = OverrideAvailabilityWindow(start_minute=1260, end_minute=1560)
    assert overnight_override_win.duration_minutes == 300
    assert overnight_override_win.spills_overnight is True

    add_override = AvailabilityOverride(
        override_date=target_date,
        override_mode=AvailabilityOverrideMode.ADD,
        windows=(overnight_override_win,),
    )
    assert add_override.is_day_off is False

    off_override = AvailabilityOverride(
        override_date=date(2026, 12, 24),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=(),
    )
    assert off_override.is_day_off is True

    empty_snapshot = UserAvailabilitySnapshot(user_id=222)
    assert empty_snapshot.has_weekly_windows is False
    assert empty_snapshot.has_overrides is False
    assert empty_snapshot.has_availability is False
    assert empty_snapshot.is_empty is True
    assert empty_snapshot.is_paused is False

    populated_snapshot = UserAvailabilitySnapshot(
        user_id=222,
        created_at=curr_time,
        updated_at=curr_time,
        weekly_windows=(weekly_win,),
        overrides=(add_override, off_override),
        is_paused=True,
    )
    assert populated_snapshot.has_weekly_windows is True
    assert populated_snapshot.has_overrides is True
    assert populated_snapshot.has_availability is True
    assert populated_snapshot.is_empty is False
    assert populated_snapshot.is_paused is True

    batch_entry = UserAvailabilityBatchEntry(
        user_id=222,
        timezone="America/Los_Angeles",
        availability=populated_snapshot,
    )
    replace_weekly_res = ReplaceWeeklyAvailabilityResult(availability=populated_snapshot, changed=True)
    replace_overrides_res = ReplaceAvailabilityOverridesResult(availability=populated_snapshot, changed=True)
    clear_res = ClearUserAvailabilityResult(
        availability=empty_snapshot,
        scope=AvailabilityClearScope.ALL,
        weekly_windows_deleted=1,
        overrides_deleted=2,
        profile_deleted=True,
    )
    assert clear_res.cleared_anything is True
    noop_clear_res = ClearUserAvailabilityResult(
        availability=empty_snapshot,
        scope=AvailabilityClearScope.SPECIAL,
        weekly_windows_deleted=0,
        overrides_deleted=0,
        profile_deleted=False,
    )
    assert noop_clear_res.cleared_anything is False
    sweep_res = DeleteExpiredAvailabilityOverridesResult(
        overrides_deleted=3,
        profiles_deleted=1,
        affected_user_ids=(222,),
    )
    pause_res = SetUserAvailabilityPausedResult(
        availability=populated_snapshot,
        changed=True,
        has_profile=True,
    )

    for obj, field_name, new_value in (
        (weekly_win, "end_minute", 1440),
        (same_day_override_win, "start_minute", 0),
        (add_override, "override_mode", AvailabilityOverrideMode.REPLACE),
        (populated_snapshot, "user_id", 333),
        (batch_entry, "timezone", "UTC"),
        (replace_weekly_res, "changed", False),
        (replace_overrides_res, "profile_deleted", True),
        (clear_res, "profile_deleted", False),
        (sweep_res, "overrides_deleted", 0),
        (pause_res, "changed", False),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)


def test_rotation_cache_dataclasses_are_frozen():
    curr_time = datetime.now(UTC)
    party_id = uuid4()
    slot_id = uuid4()
    binding = CachedChannelBinding(
        server_id=111,
        channel_id=555,
        party_id=party_id,
        party_kind=PartyKind.ROTATION,
        alias="rot1",
        rotation_status=RotationStatus.RUNNING,
    )
    gap = ClaimableGapDescriptor(
        slot_id=slot_id,
        team_name="Team 1",
        slot_name="Top",
        gap_start_utc=curr_time,
        gap_end_utc=curr_time + timedelta(hours=1),
    )
    sticky = StickyChannelState(
        server_id=111,
        channel_id=555,
        rotation_id=party_id,
        sticky_message_id=777,
        last_seen_message_id=777,
        claimable_gaps=(gap,),
    )

    for obj, field_name, new_value in (
        (binding, "alias", "other"),
        (gap, "slot_name", "Bottom"),
        (sticky, "last_seen_message_id", 888),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)


def test_rotation_result_dataclasses_are_frozen():
    curr_time = datetime.now(UTC)
    rotation_id = uuid4()
    team_id = uuid4()
    slot_id = uuid4()
    shift_id = uuid4()

    rotation = Rotation(
        id=rotation_id,
        server_id=111,
        party_kind=PartyKind.ROTATION,
        status=RotationStatus.STOPPED,
    )
    member = PartyMember(
        party_id=rotation_id,
        user_id=222,
        membership_type=PartyMembershipType.PERMANENT,
        joined_at=curr_time,
    )
    team_summary = RotationTeamSummary(team_id=team_id, name="Team 1", sort_order=1, slot_count=2)
    list_entry = RotationListEntry(
        rotation_id=rotation_id,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        channel_id=555,
        status=RotationStatus.STOPPED,
        team_count=1,
        slot_count=2,
        member_count=3,
        leader_ids=(222,),
    )
    list_page = RotationListPage(
        entries=(list_entry,),
        page=0,
        page_size=25,
        total_count=1,
        total_pages=1,
    )
    summary = RotationSummary(
        rotation_id=rotation_id,
        server_id=111,
        name="Henesys",
        alias="hene",
        access=PartyAccess.PUBLIC,
        description=None,
        role_id=None,
        channel_id=555,
        status=RotationStatus.STOPPED,
        horizon_end_utc=None,
        sticky_message_id=None,
        started_at=None,
        leader_ids=(222,),
        member_count=3,
        teams=(team_summary,),
        is_member=True,
    )
    assert summary.team_count == 1
    assert summary.slot_count == 2

    members_page = RotationMembersPage(
        members=(member,),
        page=0,
        page_size=15,
        total_count=1,
        total_pages=1,
    )
    vacated_shift = VacatedRotationShift(
        shift_id=shift_id,
        slot_id=slot_id,
        user_id=222,
        original_start_utc=curr_time - timedelta(hours=1),
        original_end_utc=curr_time + timedelta(hours=1),
        vacated_start_utc=curr_time,
        vacated_end_utc=curr_time + timedelta(hours=1),
        was_active=True,
        checkin_status=RotationCheckinStatus.CONFIRMED,
        checkin_message_id=999,
    )

    for obj, field_name, new_value in (
        (team_summary, "slot_count", 5),
        (list_entry, "member_count", 9),
        (list_page, "total_count", 9),
        (summary, "member_count", 9),
        (members_page, "total_count", 9),
        (
            CreateRotationMembersResult(rotation=rotation, created_user_ids=(222,), skipped_user_ids=()),
            "created_user_ids",
            (),
        ),
        (vacated_shift, "was_active", False),
        (
            RemoveRotationMemberResult(
                rotation=rotation,
                removed=True,
                priorities_deleted=1,
                cleared_seed_slot_ids=(slot_id,),
                vacated_shifts=(vacated_shift,),
            ),
            "removed",
            False,
        ),
        (
            CreateRotationLeadersResult(rotation=rotation, created_user_ids=(222,), skipped_user_ids=()),
            "created_user_ids",
            (),
        ),
        (
            DeleteRotationLeadersResult(rotation=rotation, deleted_user_ids=(222,), skipped_user_ids=()),
            "deleted_user_ids",
            (),
        ),
        (
            UserRotationRef(
                server_id=111,
                rotation_id=rotation_id,
                status=RotationStatus.RUNNING,
                started_at=curr_time,
                is_roster_member=True,
                has_active_or_future_shift=False,
            ),
            "is_roster_member",
            False,
        ),
        (
            GuildRotationMemberEntry(
                rotation_id=rotation_id,
                status=RotationStatus.STOPPED,
                started_at=None,
                user_id=222,
            ),
            "user_id",
            333,
        ),
        (
            VacateRotationShiftsForUsersResult(
                rotation=rotation,
                vacated_shifts=(vacated_shift,),
            ),
            "vacated_shifts",
            (),
        ),
        (
            RotationSchedulerDueShift(
                shift_id=shift_id,
                rotation_id=rotation_id,
                server_id=111,
                channel_id=555,
                alias="hene",
                team_id=team_id,
                team_name="Team 1",
                slot_id=slot_id,
                slot_name="Top",
                user_id=222,
                start_utc=curr_time,
                end_utc=curr_time + timedelta(hours=1),
                checkin_status=RotationCheckinStatus.PENDING,
                checkin_pinged_at=None,
                checkin_message_id=None,
            ),
            "alias",
            "other",
        ),
        (
            RotationSchedulerDueFillRequest(
                fill_request_id=uuid4(),
                rotation_id=rotation_id,
                server_id=111,
                channel_id=555,
                alias="hene",
                team_id=team_id,
                team_name="Team 1",
                slot_id=slot_id,
                slot_name="Top",
                shift_id=shift_id,
                requested_by_user_id=222,
                reason=RotationFillReason.COVER_REQUESTED,
                gap_start_utc=curr_time,
                gap_end_utc=curr_time + timedelta(hours=1),
                pinged_user_ids=(333,),
                next_escalation_at=curr_time + timedelta(minutes=5),
                prompt_message_id=888,
            ),
            "alias",
            "other",
        ),
        (
            RotationSchedulerHorizonCandidate(
                rotation_id=rotation_id,
                server_id=111,
                channel_id=555,
                alias="hene",
                horizon_end_utc=curr_time + timedelta(hours=12),
                sticky_message_id=777,
            ),
            "sticky_message_id",
            888,
        ),
        (
            ExpiredFillPromptRef(
                fill_request_id=uuid4(),
                rotation_id=rotation_id,
                server_id=111,
                channel_id=555,
                prompt_message_id=888,
            ),
            "prompt_message_id",
            999,
        ),
        (
            RotationStartupCatchUpResult(
                expired_fill_requests=(),
                skipped_pending_shift_count=2,
            ),
            "skipped_pending_shift_count",
            3,
        ),
        (
            RotationHistoricalPruneResult(
                deleted_shifts_count=1,
                deleted_fill_requests_count=2,
                deleted_opt_outs_count=3,
            ),
            "deleted_shifts_count",
            9,
        ),
        (
            RotationStickySnapshot(
                rotation_id=rotation_id,
                server_id=111,
                channel_id=555,
                alias="hene",
                name="Henesys",
                status=RotationStatus.RUNNING,
                horizon_end_utc=curr_time + timedelta(hours=24),
                sticky_message_id=777,
                teams=(),
                shifts=(),
                active_fill_requests=(),
            ),
            "alias",
            "other",
        ),
        (
            ActiveRosterCharacterRef(user_id=222, character_name="HeroOne"),
            "character_name",
            "HeroTwo",
        ),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)
