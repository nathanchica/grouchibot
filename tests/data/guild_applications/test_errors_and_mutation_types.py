"""Unit tests for guild applications data-layer exceptions and mutation result types."""

from datetime import UTC, datetime

import pytest

from data.common.errors import DuplicateRecordError, RoleOverlapError
from data.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    GuildApplicationRoleAction,
    GuildApplicationStatus,
)
from data.guild_applications.errors import (
    ActiveGuildApplicationExistsError,
    GuildApplicationChannelConflictError,
    GuildApplicationChannelImmutableError,
    GuildApplicationGuildConfigNotFoundError,
    GuildApplicationQuestionCapacityError,
    GuildApplicationRoleCapacityError,
    GuildApplicationRoleOverlapError,
    GuildApplicationsDataError,
    GuildApplicationsGuildCapacityError,
    GuildApplicationThreadAlreadyAssignedError,
    GuildApplicationWaitlistCapacityError,
    GuildApplicationWaitlistPositionError,
    GuildApplicationWaitlistRoleConflictError,
)
from data.guild_applications.models import GuildApplication
from data.guild_applications.types import (
    AttachDecisionThreadResult,
    ManualWaitlistResult,
    OfferWaitlistResult,
    RegisterApplicationGuildResult,
    RemoveApplicationGuildResult,
    ReorderWaitlistResult,
    ResetServerApplicationConfigResult,
    ResolveApplicationResult,
    WaitlistPositionRow,
    WaitlistPositionShift,
)
from tests.data.guild_applications.cache.helpers import make_config, make_guild


def _make_app(
    *,
    app_id: int = 10,
    server_id: int = 100,
    status: GuildApplicationStatus = GuildApplicationStatus.OPEN,
    waitlist_position: int | None = None,
) -> GuildApplication:
    now = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)
    return GuildApplication(
        id=app_id,
        guild_config_id=None if status == GuildApplicationStatus.GUILD_REMOVED else 1,
        server_id=server_id,
        world="windia",
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=200,
        status=status,
        waitlist_position=waitlist_position,
        last_activity_at=now,
        created_at=now,
        updated_at=now,
    )


def test_guild_application_errors_inherit_common_bases_and_store_context():
    guild_cap = GuildApplicationsGuildCapacityError(max_guilds=10, current_count=10)
    assert isinstance(guild_cap, GuildApplicationsDataError)
    assert isinstance(guild_cap, ValueError)
    assert guild_cap.max_guilds == 10 and guild_cap.current_count == 10 and guild_cap.requested_count == 1

    wl_cap = GuildApplicationWaitlistCapacityError(max_waitlist_size=100, current_count=100)
    assert isinstance(wl_cap, GuildApplicationsDataError) and isinstance(wl_cap, ValueError)
    assert wl_cap.max_waitlist_size == 100

    wl_pos = GuildApplicationWaitlistPositionError(requested_position=5, current_total=3)
    assert isinstance(wl_pos, ValueError)
    assert wl_pos.requested_position == 5 and wl_pos.current_total == 3

    imm = GuildApplicationChannelImmutableError(
        channel_slot="open_channel_id",
        current_channel_id=111,
        requested_channel_id=222,
    )
    assert isinstance(imm, ValueError)
    assert imm.channel_slot == "open_channel_id" and imm.current_channel_id == 111 and imm.requested_channel_id == 222

    conflict = GuildApplicationChannelConflictError(
        channel_id=111,
        target_slot="open_channel_id",
        conflicting_slot="landing_channel_id",
    )
    assert isinstance(conflict, DuplicateRecordError)
    assert "guild config" not in str(conflict)

    conflict_with_guild = GuildApplicationChannelConflictError(
        channel_id=111,
        target_slot="open_channel_id",
        conflicting_slot="waitlist_channel_id",
        conflicting_guild_config_id=7,
    )
    assert "guild config '7'" in str(conflict_with_guild)

    role_cap = GuildApplicationRoleCapacityError(
        action_kind=GuildApplicationRoleAction.ACCEPT_ADD,
        max_roles=25,
        requested_count=26,
    )
    assert isinstance(role_cap, ValueError)
    assert role_cap.action_kind == GuildApplicationRoleAction.ACCEPT_ADD

    role_overlap = GuildApplicationRoleOverlapError(outcome="accept", overlapping_role_ids=(10, 11))
    assert isinstance(role_overlap, RoleOverlapError)
    assert "10, 11" in str(role_overlap)

    q_cap = GuildApplicationQuestionCapacityError(max_questions=50, requested_count=51)
    assert isinstance(q_cap, ValueError) and q_cap.requested_count == 51

    active_dup = ActiveGuildApplicationExistsError(
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        applicant_user_id=200,
    )
    assert isinstance(active_dup, DuplicateRecordError)

    thread_dup = GuildApplicationThreadAlreadyAssignedError(thread_id=777)
    assert isinstance(thread_dup, DuplicateRecordError) and thread_dup.thread_id == 777

    missing_guild = GuildApplicationGuildConfigNotFoundError(
        guild_config_id=9,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
    )
    assert isinstance(missing_guild, ValueError)
    assert missing_guild.guild_config_id == 9 and "windia:hive" in str(missing_guild)


def test_config_mutation_result_dataclasses_validate_server_and_status():
    guild = make_guild(guild_config_id=1, server_id=100)
    other_guild = make_guild(guild_config_id=2, server_id=999)
    cfg = make_config(server_id=100, guilds=[guild])
    removed_app = _make_app(app_id=1, server_id=100, status=GuildApplicationStatus.GUILD_REMOVED)
    open_app = _make_app(app_id=2, server_id=100, status=GuildApplicationStatus.OPEN)

    reg = RegisterApplicationGuildResult(config=cfg, guild=guild)
    assert reg.guild.id == 1

    with pytest.raises(ValueError, match="expected '100'"):
        RegisterApplicationGuildResult(config=cfg, guild=other_guild)

    rem = RemoveApplicationGuildResult(
        removed_guild=guild,
        updated_config=cfg,
        transitioned_applications=(removed_app,),
    )
    assert len(rem.transitioned_applications) == 1

    with pytest.raises(ValueError, match="guild_removed"):
        RemoveApplicationGuildResult(
            removed_guild=guild,
            updated_config=cfg,
            transitioned_applications=(open_app,),
        )

    reset = ResetServerApplicationConfigResult(removed_config=cfg, transitioned_applications=(removed_app,))
    assert len(reset.transitioned_applications) == 1

    with pytest.raises(ValueError, match="expected '100'"):
        ResetServerApplicationConfigResult(
            removed_config=cfg,
            transitioned_applications=(_make_app(server_id=999, status=GuildApplicationStatus.GUILD_REMOVED),),
        )


def test_application_mutation_result_dataclasses_validate_invariants():
    app = _make_app(status=GuildApplicationStatus.WAITLISTED, waitlist_position=2)
    accepted_app = _make_app(status=GuildApplicationStatus.ACCEPTED)
    shift = WaitlistPositionShift(
        application_id=11,
        status=GuildApplicationStatus.WAITLIST_PENDING,
        old_position=3,
        new_position=2,
        thread_id=800,
    )
    assert shift.old_position == 3 and shift.new_position == 2

    with pytest.raises(ValueError, match="waitlist status"):
        WaitlistPositionShift(
            application_id=11,
            status=GuildApplicationStatus.OPEN,
            old_position=2,
            new_position=1,
        )

    with pytest.raises(ValueError, match="must differ"):
        WaitlistPositionShift(
            application_id=11,
            status=GuildApplicationStatus.WAITLISTED,
            old_position=2,
            new_position=2,
        )

    pending_app = _make_app(
        status=GuildApplicationStatus.WAITLIST_PENDING,
        waitlist_position=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    )
    offer = OfferWaitlistResult(application=pending_app, waitlist_total=GUILD_APPLICATIONS_MAX_WAITLIST_SIZE)
    assert offer.waitlist_total == 100

    with pytest.raises(ValueError, match="waitlist_pending"):
        OfferWaitlistResult(application=app, waitlist_total=1)

    with pytest.raises(ValueError, match="between 1 and 100"):
        OfferWaitlistResult(application=pending_app, waitlist_total=101)

    with pytest.raises(ValueError, match="must equal waitlist_total"):
        OfferWaitlistResult(application=pending_app, waitlist_total=5)

    noop = ReorderWaitlistResult(
        application=app,
        old_position=2,
        new_position=2,
        total=3,
        shifted_entries=(),
    )
    assert noop.is_noop is True

    with pytest.raises(ValueError, match="waitlist status"):
        ReorderWaitlistResult(
            application=accepted_app,
            old_position=2,
            new_position=2,
            total=3,
            shifted_entries=(),
        )

    with pytest.raises(ValueError, match="must equal new_position"):
        ReorderWaitlistResult(
            application=app,
            old_position=3,
            new_position=1,
            total=3,
            shifted_entries=(shift,),
        )

    with pytest.raises(ValueError, match="shifted_entries must be empty"):
        ReorderWaitlistResult(
            application=app,
            old_position=2,
            new_position=2,
            total=3,
            shifted_entries=(shift,),
        )

    moved = ReorderWaitlistResult(
        application=app,
        old_position=3,
        new_position=2,
        total=3,
        shifted_entries=(shift,),
    )
    assert moved.is_noop is False

    with pytest.raises(ValueError, match="shifted_entries cannot be empty"):
        ReorderWaitlistResult(
            application=app,
            old_position=3,
            new_position=2,
            total=3,
            shifted_entries=(),
        )

    with pytest.raises(ValueError, match="cannot exceed total"):
        ReorderWaitlistResult(
            application=app,
            old_position=4,
            new_position=2,
            total=3,
            shifted_entries=(),
        )

    resolved_wl = ResolveApplicationResult(
        application=accepted_app,
        previous_status=GuildApplicationStatus.WAITLISTED,
        previous_waitlist_position=2,
        compacted_waitlist_shifts=(shift,),
    )
    assert resolved_wl.previous_waitlist_position == 2

    with pytest.raises(ValueError, match="accepted, rejected, or user_cancelled"):
        ResolveApplicationResult(
            application=app,
            previous_status=GuildApplicationStatus.WAITLISTED,
            previous_waitlist_position=2,
        )

    with pytest.raises(ValueError, match="previous_status must be an active status"):
        ResolveApplicationResult(
            application=accepted_app,
            previous_status=GuildApplicationStatus.REJECTED,
        )

    with pytest.raises(ValueError, match="previous_waitlist_position is required"):
        ResolveApplicationResult(application=accepted_app, previous_status=GuildApplicationStatus.WAITLISTED)

    with pytest.raises(ValueError, match="must be None"):
        ResolveApplicationResult(
            application=accepted_app,
            previous_status=GuildApplicationStatus.OPEN,
            previous_waitlist_position=1,
        )

    with pytest.raises(ValueError, match="must be empty"):
        ResolveApplicationResult(
            application=accepted_app,
            previous_status=GuildApplicationStatus.OPEN,
            compacted_waitlist_shifts=(shift,),
        )

    attach_ok = AttachDecisionThreadResult(application=accepted_app, attached=True)
    assert attach_ok.attached is True and attach_ok.blocked_by_reapply is False

    with pytest.raises(ValueError, match="accepted or rejected"):
        AttachDecisionThreadResult(application=app, attached=True)

    with pytest.raises(ValueError, match="cannot both be True"):
        AttachDecisionThreadResult(application=accepted_app, attached=True, blocked_by_reapply=True)


def test_waitlist_position_row_validation():
    row = WaitlistPositionRow(
        application_id=1,
        status=GuildApplicationStatus.WAITLISTED,
        waitlist_position=1,
        thread_id=10,
        thread_status_message_id=20,
        waitlist_prompt_message_id=30,
    )
    assert row.application_id == 1 and row.waitlist_position == 1

    with pytest.raises(ValueError, match="waitlist status"):
        WaitlistPositionRow(
            application_id=1,
            status=GuildApplicationStatus.OPEN,
            waitlist_position=1,
        )

    for bad_pos in (0, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1):
        with pytest.raises(ValueError):
            WaitlistPositionRow(
                application_id=1,
                status=GuildApplicationStatus.WAITLISTED,
                waitlist_position=bad_pos,
            )

    with pytest.raises(ValueError, match="application_id"):
        WaitlistPositionRow(
            application_id=0,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
        )

    with pytest.raises(ValueError, match="thread_id"):
        WaitlistPositionRow(
            application_id=1,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            thread_id=0,
        )

    with pytest.raises(ValueError, match="thread_status_message_id"):
        WaitlistPositionRow(
            application_id=1,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            thread_status_message_id=-1,
        )

    with pytest.raises(ValueError, match="waitlist_prompt_message_id"):
        WaitlistPositionRow(
            application_id=1,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            waitlist_prompt_message_id=True,
        )


def test_result_dataclasses_reject_transient_none_status_with_value_error():
    guild = make_guild(guild_config_id=1, server_id=100)
    cfg = make_config(server_id=100, guilds=[guild])
    # Simulate an unpersisted ORM row whose status has not been populated yet.
    transient_app = GuildApplication(id=99, server_id=100, status=None)

    with pytest.raises(ValueError, match="got None"):
        RemoveApplicationGuildResult(
            removed_guild=guild,
            updated_config=cfg,
            transitioned_applications=(transient_app,),
        )

    with pytest.raises(ValueError, match="got None"):
        ResetServerApplicationConfigResult(
            removed_config=cfg,
            transitioned_applications=(transient_app,),
        )

    with pytest.raises(ValueError, match="got None"):
        OfferWaitlistResult(application=transient_app, waitlist_total=1)

    with pytest.raises(ValueError, match="got None"):
        ReorderWaitlistResult(
            application=transient_app,
            old_position=1,
            new_position=1,
            total=1,
            shifted_entries=(),
        )

    with pytest.raises(ValueError, match="got None"):
        ResolveApplicationResult(
            application=transient_app,
            previous_status=GuildApplicationStatus.OPEN,
        )

    with pytest.raises(ValueError, match="got None"):
        AttachDecisionThreadResult(application=transient_app, attached=True)

    wl_conflict = GuildApplicationWaitlistRoleConflictError(
        role_id=888,
        conflicting_guild_config_id=5,
        conflicting_action_kind=GuildApplicationRoleAction.ACCEPT_ADD,
    )
    assert wl_conflict.role_id == 888
    assert wl_conflict.conflicting_guild_config_id == 5
    assert "accept_add" in str(wl_conflict)

    manual_app = _make_app(status=GuildApplicationStatus.WAITLISTED, waitlist_position=2)
    manual_app.is_manual_waitlist = True
    manual_ok = ManualWaitlistResult(
        application=manual_app,
        waitlist_total=2,
        previous_status=GuildApplicationStatus.OPEN,
    )
    assert manual_ok.previous_status == GuildApplicationStatus.OPEN
    with pytest.raises(ValueError, match="is_manual_waitlist=True"):
        non_manual = _make_app(status=GuildApplicationStatus.WAITLISTED, waitlist_position=1)
        non_manual.is_manual_waitlist = False
        ManualWaitlistResult(application=non_manual, waitlist_total=1)
    with pytest.raises(ValueError, match="must equal waitlist_total"):
        ManualWaitlistResult(application=manual_app, waitlist_total=3)
    with pytest.raises(ValueError, match="None, draft, or open"):
        ManualWaitlistResult(
            application=manual_app,
            waitlist_total=2,
            previous_status=GuildApplicationStatus.WAITLIST_PENDING,
        )
