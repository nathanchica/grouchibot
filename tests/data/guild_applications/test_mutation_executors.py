"""PostgreSQL SQL compilation and behavior tests for guild applications mutation executors."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.ext.asyncio import AsyncSession

from data.guild_applications import mutation_executors
from data.guild_applications.models import GuildApplication
from domain.guild_applications.constants import (
    GuildApplicationResolutionReason,
    GuildApplicationRoleAction,
    GuildApplicationStatus,
)
from domain.guild_applications.models import GuildApplicationKey
from tests.data.helpers import compile_pg

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.execute = AsyncMock()
    session.scalar = AsyncMock(return_value=None)
    scalars_result = MagicMock()
    scalars_result.all.return_value = []
    session.scalars = AsyncMock(return_value=scalars_result)
    session.flush = AsyncMock()
    session.expunge = MagicMock()
    return session


def _make_app(
    *,
    app_id: int,
    status: GuildApplicationStatus = GuildApplicationStatus.OPEN,
    submitted_at: datetime | None = NOW,
    thread_id: int | None = 700,
    waitlist_position: int | None = None,
    is_manual_waitlist: bool = False,
    assigned_waitlist_role_id: int | None = None,
    thread_delete_after: datetime | None = None,
    card_resend_pending: bool = False,
) -> GuildApplication:
    return GuildApplication(
        id=app_id,
        guild_config_id=5,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=200,
        status=status,
        submitted_at=submitted_at,
        thread_id=thread_id,
        waitlist_position=waitlist_position,
        is_manual_waitlist=is_manual_waitlist,
        assigned_waitlist_role_id=assigned_waitlist_role_id,
        thread_delete_after=thread_delete_after,
        card_resend_pending=card_resend_pending,
        card_revision=2,
        last_activity_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


async def test_advisory_locks_compile_distinct_server_and_guild_keys():
    session = _mock_session()
    await mutation_executors.lock_application_config_for_update(session=session, server_id=100)
    server_sql, server_params = compile_pg(session.execute.await_args.args[0])
    assert "pg_advisory_xact_lock" in server_sql
    assert "guild_applications_config:100" in server_params.values()

    await mutation_executors.lock_guild_applications_for_update(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
    )
    guild_sql, guild_params = compile_pg(session.execute.await_args.args[0])
    assert "pg_advisory_xact_lock" in guild_sql
    assert "guild_applications_guild:100:windia:hive" in guild_params.values()


async def test_config_mutation_executors_compile_expected_postgres_sql():
    session = _mock_session()
    execute_result = MagicMock()
    execute_result.scalar_one.return_value = MagicMock()
    session.execute = AsyncMock(return_value=execute_result)

    await mutation_executors.upsert_server_application_config_row(
        session=session,
        server_id=100,
        curr_time=NOW,
        landing_channel_id=500,
        waitlist_status_channel_id=510,
        waitlist_status_message_id=610,
        waitlist_role_id=710,
    )
    upsert_sql, upsert_params = compile_pg(session.execute.await_args.args[0])
    assert "ON CONFLICT (server_id) DO UPDATE" in upsert_sql
    assert "waitlist_status_channel_id" in upsert_sql
    assert "waitlist_status_message_id" in upsert_sql
    assert "waitlist_role_id" in upsert_sql
    assert {500, 510, 610, 710}.issubset(set(upsert_params.values()))

    await mutation_executors.upsert_server_application_config_row(
        session=session,
        server_id=100,
        curr_time=NOW,
        load_guilds=False,
    )
    touch_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "DO UPDATE SET updated_at =" in touch_sql

    await mutation_executors.replace_application_guild_roles_rows(
        session=session,
        guild_config_id=7,
        role_ids_by_action={GuildApplicationRoleAction.ACCEPT_ADD: (10, 20)},
        curr_time=NOW,
    )
    delete_roles_sql, _ = compile_pg(session.execute.await_args_list[-2].args[0])
    assert "DELETE FROM server_application_guild_roles" in delete_roles_sql
    assert session.execute.await_args_list[-1].args[1] == [
        {
            "guild_config_id": 7,
            "action_kind": GuildApplicationRoleAction.ACCEPT_ADD,
            "role_id": 10,
            "created_at": NOW,
        },
        {
            "guild_config_id": 7,
            "action_kind": GuildApplicationRoleAction.ACCEPT_ADD,
            "role_id": 20,
            "created_at": NOW,
        },
    ]

    await mutation_executors.replace_application_guild_questions_rows(
        session=session,
        guild_config_id=7,
        prompts=("Q1", "Q2"),
        curr_time=NOW,
    )
    delete_q_sql, _ = compile_pg(session.execute.await_args_list[-2].args[0])
    assert "DELETE FROM server_application_guild_questions" in delete_q_sql
    inserted_qs = session.execute.await_args_list[-1].args[1]
    assert [row["position"] for row in inserted_qs] == [1, 2]
    assert [row["prompt"] for row in inserted_qs] == ["Q1", "Q2"]


async def test_waitlist_case_update_and_compaction_executors():
    session = _mock_session()
    await mutation_executors.apply_waitlist_positions_update(
        session=session,
        positions_by_app_id={11: 2, 12: 3},
        curr_time=NOW,
    )
    case_sql, case_params = compile_pg(session.execute.await_args.args[0])
    assert "UPDATE guild_applications SET waitlist_position=CASE" in case_sql
    assert 11 in case_params.values() and 12 in case_params.values()

    row_3 = SimpleNamespace(
        id=13,
        status=GuildApplicationStatus.WAITLIST_PENDING,
        waitlist_position=3,
        thread_id=700,
        thread_status_message_id=None,
        waitlist_prompt_message_id=None,
    )
    row_4 = SimpleNamespace(
        id=14,
        status=GuildApplicationStatus.WAITLISTED,
        waitlist_position=4,
        thread_id=701,
        thread_status_message_id=None,
        waitlist_prompt_message_id=None,
    )
    exec_result = MagicMock()
    exec_result.all.return_value = [row_3, row_4]
    session.execute = AsyncMock(return_value=exec_result)

    shifts = await mutation_executors.compact_waitlist_after_removal(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        removed_position=2,
        curr_time=NOW,
    )
    assert [(s.application_id, s.old_position, s.new_position) for s in shifts] == [
        (13, 3, 2),
        (14, 4, 3),
    ]
    select_compact_sql, _ = compile_pg(session.execute.await_args_list[0].args[0])
    assert "SELECT guild_applications.id, guild_applications.status, guild_applications.waitlist_position" in (
        select_compact_sql
    )
    assert "ORDER BY guild_applications.waitlist_position ASC, guild_applications.id ASC FOR UPDATE" in (
        select_compact_sql
    )
    compact_sql, _ = compile_pg(session.execute.await_args_list[1].args[0])
    assert "waitlist_position=(guild_applications.waitlist_position -" in compact_sql


async def test_select_identity_and_transition_to_guild_removed_flush_before_delete():
    session = _mock_session()
    execute_result = MagicMock()
    execute_result.one_or_none.return_value = SimpleNamespace(world="windia", normalized_guild_name="hive")
    session.execute = AsyncMock(return_value=execute_result)

    key = await mutation_executors.select_application_guild_identity(session=session, application_id=10, server_id=100)
    assert key == GuildApplicationKey(world="windia", normalized_guild_name="hive")
    assert key is not None

    draft_app = _make_app(app_id=1, status=GuildApplicationStatus.DRAFT, submitted_at=None, thread_id=701)
    waitlisted_app = _make_app(
        app_id=2,
        status=GuildApplicationStatus.WAITLISTED,
        submitted_at=NOW,
        thread_id=None,
        waitlist_position=1,
        assigned_waitlist_role_id=888,
        card_resend_pending=True,
    )
    manual_wl_app = _make_app(
        app_id=3,
        status=GuildApplicationStatus.WAITLISTED,
        submitted_at=None,
        thread_id=703,
        waitlist_position=2,
        is_manual_waitlist=True,
        thread_delete_after=NOW,
    )
    waitlist_pending_app = _make_app(
        app_id=4,
        status=GuildApplicationStatus.WAITLIST_PENDING,
        submitted_at=NOW,
        thread_id=704,
        waitlist_position=3,
        assigned_waitlist_role_id=888,
    )
    snapshots = await mutation_executors.transition_applications_to_guild_removed(
        session=session,
        applications=(draft_app, waitlisted_app, manual_wl_app, waitlist_pending_app),
        archive_channel_by_guild_key={key: 999},
        curr_time=NOW,
    )
    session.flush.assert_awaited_once()
    assert len(snapshots) == 4

    draft_snap, wl_snap, manual_snap, pending_snap = snapshots
    assert draft_snap.status == GuildApplicationStatus.GUILD_REMOVED
    assert draft_snap.guild_config_id is None
    assert draft_snap.resolution_reason == GuildApplicationResolutionReason.GUILD_REMOVED
    assert draft_snap.card_revision == 3
    assert draft_snap.removal_card_cleanup_pending is False
    assert draft_snap.removal_thread_cleanup_pending is True
    assert draft_snap.removal_archive_channel_id is None
    assert draft_snap.removal_waitlist_role_cleanup_pending is False
    assert draft_snap.removal_waitlist_role_id is None

    assert wl_snap.status == GuildApplicationStatus.GUILD_REMOVED
    assert wl_snap.guild_config_id is None
    assert wl_snap.waitlist_position is None
    assert wl_snap.card_revision == 3
    assert wl_snap.card_resend_pending is False
    assert wl_snap.removal_card_cleanup_pending is True
    assert wl_snap.removal_thread_cleanup_pending is False
    assert wl_snap.removal_archive_channel_id == 999
    assert wl_snap.removal_waitlist_role_cleanup_pending is True
    assert wl_snap.removal_waitlist_role_id == 888

    assert manual_snap.status == GuildApplicationStatus.GUILD_REMOVED
    assert manual_snap.thread_delete_after is None
    assert manual_snap.removal_card_cleanup_pending is True
    assert manual_snap.removal_archive_channel_id == 999
    assert manual_snap.removal_thread_cleanup_pending is True
    assert manual_snap.removal_waitlist_role_cleanup_pending is False
    assert manual_snap.removal_waitlist_role_id is None

    assert pending_snap.status == GuildApplicationStatus.GUILD_REMOVED
    assert pending_snap.removal_card_cleanup_pending is True
    assert pending_snap.removal_archive_channel_id == 999
    assert pending_snap.removal_thread_cleanup_pending is True
    assert pending_snap.removal_waitlist_role_cleanup_pending is False
    assert pending_snap.removal_waitlist_role_id is None


async def test_remaining_mutation_executors_compile_postgres_sql():
    session = _mock_session()
    execute_result = MagicMock()
    execute_result.scalar_one.return_value = MagicMock()
    session.execute = AsyncMock(return_value=execute_result)

    await mutation_executors.insert_application_guild_row(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        guild_name="Hive",
        sort_order=0,
        curr_time=NOW,
    )
    insert_guild_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO server_application_guilds" in insert_guild_sql

    await mutation_executors.update_application_guild_row(
        session=session,
        guild_config_id=5,
        server_id=100,
        values={"is_paused": True},
        curr_time=NOW,
        reload=False,
    )
    update_guild_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "UPDATE server_application_guilds SET is_paused=" in update_guild_sql

    assert (
        await mutation_executors.delete_application_guild_row(
            session=session,
            server_id=100,
            guild_config_id=5,
        )
        is None
    )
    del_guild_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "DELETE FROM server_application_guilds" in del_guild_sql

    assert (
        await mutation_executors.delete_server_application_config_row(
            session=session,
            server_id=100,
        )
        is None
    )
    del_cfg_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "DELETE FROM server_application_configs" in del_cfg_sql

    session.scalar = AsyncMock(return_value=5)
    assert (
        await mutation_executors.select_application_guild_exists_matching(
            session=session,
            guild_config_id=5,
            server_id=100,
            world="windia",
            normalized_guild_name="hive",
        )
        is True
    )
    exists_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "SELECT server_application_guilds.id" in exists_sql

    await mutation_executors.select_active_guild_applications_for_update(session=session, server_id=100)
    active_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "ORDER BY guild_applications.id ASC FOR UPDATE" in active_sql

    session.scalar = AsyncMock(return_value=4)
    assert (
        await mutation_executors.count_guild_waitlist_rows(
            session=session,
            server_id=100,
            world="windia",
            normalized_guild_name="hive",
        )
        == 4
    )
    count_sql, _ = compile_pg(session.scalar.await_args.args[0])
    assert "SELECT count(guild_applications.id)" in count_sql

    wl_row_result = MagicMock()
    wl_row_result.all.return_value = [
        SimpleNamespace(
            id=21,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            thread_id=710,
            thread_status_message_id=None,
            waitlist_prompt_message_id=None,
        )
    ]
    session.execute = AsyncMock(return_value=wl_row_result)
    positions = await mutation_executors.select_guild_waitlist_positions_for_update(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
    )
    assert len(positions) == 1 and positions[0].application_id == 21 and positions[0].waitlist_position == 1
    wl_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "SELECT guild_applications.id, guild_applications.status, guild_applications.waitlist_position" in wl_sql
    assert "ORDER BY guild_applications.waitlist_position ASC, guild_applications.id ASC FOR UPDATE" in wl_sql

    await mutation_executors.insert_guild_application_row(
        session=session,
        values={"server_id": 100, "world": "windia", "normalized_guild_name": "hive"},
    )
    ins_app_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "INSERT INTO guild_applications" in ins_app_sql
