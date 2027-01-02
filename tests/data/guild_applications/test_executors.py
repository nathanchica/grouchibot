"""PostgreSQL SQL compilation and projection tests for guild applications query executors."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.ext.asyncio import AsyncSession

from data.guild_applications import executors
from domain.guild_applications.constants import ACTIVE_GUILD_APPLICATION_STATUSES, GuildApplicationStatus
from domain.guild_applications.models import GuildApplicationKey, GuildApplicationStatusCounts
from tests.data.helpers import compile_pg


def _mock_session() -> MagicMock:
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock(return_value=None)
    scalars_result = MagicMock()
    scalars_result.all.return_value = []
    session.scalars = AsyncMock(return_value=scalars_result)
    execute_result = MagicMock()
    execute_result.all.return_value = []
    session.execute = AsyncMock(return_value=execute_result)
    return session


async def test_config_executors_eager_load_order_and_for_update():
    session = _mock_session()

    await executors.select_all_application_configs(session=session)
    all_stmt = session.scalars.await_args.args[0]
    all_sql, _ = compile_pg(all_stmt)
    assert "FROM server_application_configs" in all_sql
    assert "ORDER BY server_application_configs.server_id ASC" in all_sql
    assert all_stmt._execution_options.get("populate_existing") is True
    assert len(all_stmt._with_options) == 2

    await executors.select_application_config(session=session, server_id=100, for_update=True)
    one_stmt = session.scalar.await_args.args[0]
    one_sql, one_params = compile_pg(one_stmt)
    assert "server_application_configs.server_id =" in one_sql
    assert "FOR UPDATE" in one_sql
    assert 100 in one_params.values()
    assert one_stmt._execution_options.get("populate_existing") is True

    await executors.select_application_guild_by_id(session=session, server_id=100, guild_config_id=7, for_update=True)
    guild_id_stmt = session.scalar.await_args.args[0]
    guild_id_sql, guild_id_params = compile_pg(guild_id_stmt)
    assert "server_application_guilds.id =" in guild_id_sql
    assert "server_application_guilds.server_id =" in guild_id_sql
    assert "FOR UPDATE" in guild_id_sql
    assert set(guild_id_params.values()) == {7, 100}
    assert len(guild_id_stmt._with_options) == 2

    await executors.select_application_guild_by_key(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        for_update=True,
    )
    guild_key_sql, guild_key_params = compile_pg(session.scalar.await_args.args[0])
    assert "server_application_guilds.world =" in guild_key_sql
    assert "server_application_guilds.normalized_guild_name =" in guild_key_sql
    assert "FOR UPDATE" in guild_key_sql
    assert set(guild_key_params.values()) == {100, "windia", "hive"}


async def test_single_application_and_applicant_executors():
    session = _mock_session()

    await executors.select_guild_application(session=session, application_id=55)
    sql, params = compile_pg(session.scalar.await_args.args[0])
    assert "guild_applications.id =" in sql
    assert "guild_applications.server_id =" not in sql
    assert "FOR UPDATE" not in sql
    assert set(params.values()) == {55}

    await executors.select_guild_application(session=session, application_id=55, server_id=100, for_update=True)
    sql, params = compile_pg(session.scalar.await_args.args[0])
    assert "guild_applications.id =" in sql
    assert "guild_applications.server_id =" in sql
    assert "FOR UPDATE" in sql
    assert set(params.values()) == {55, 100}

    await executors.select_guild_application_by_thread(session=session, thread_id=999, for_update=True)
    sql, params = compile_pg(session.scalar.await_args.args[0])
    assert "guild_applications.thread_id =" in sql
    assert "guild_applications.server_id =" not in sql
    assert "FOR UPDATE" in sql
    assert set(params.values()) == {999}

    await executors.select_guild_application_by_thread(session=session, thread_id=999, server_id=100)
    sql, params = compile_pg(session.scalar.await_args.args[0])
    assert "guild_applications.thread_id =" in sql
    assert "guild_applications.server_id =" in sql
    assert set(params.values()) == {999, 100}

    await executors.select_active_guild_application(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        applicant_user_id=200,
        for_update=True,
    )
    sql, params = compile_pg(session.scalar.await_args.args[0])
    assert "guild_applications.status IN" in sql
    assert "FOR UPDATE" in sql
    assert 200 in params.values()

    await executors.select_resolved_applications_with_open_threads(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        applicant_user_id=200,
    )
    sql, params = compile_pg(session.scalars.await_args.args[0])
    assert "guild_applications.thread_id IS NOT NULL" in sql
    assert "guild_applications.thread_delete_after IS NOT NULL" in sql
    assert "guild_applications.thread_deleted_at IS NULL" in sql
    assert "ORDER BY guild_applications.resolved_at DESC, guild_applications.id DESC" in sql
    status_param = next(val for val in params.values() if isinstance(val, tuple | list))
    assert set(status_param) == {GuildApplicationStatus.ACCEPTED, GuildApplicationStatus.REJECTED}

    scalars_ids = MagicMock()
    scalars_ids.all.return_value = [11, 22]
    session.scalars.return_value = scalars_ids
    ids = await executors.select_indexed_applicant_application_ids(
        session=session,
        server_id=100,
        applicant_user_id=200,
    )
    assert ids == frozenset({11, 22})
    id_sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "SELECT guild_applications.id FROM guild_applications" in id_sql
    assert "guild_applications.thread_deleted_at IS NULL" in id_sql

    # Empty status filter short-circuits with zero DB calls.
    session.scalars.reset_mock()
    assert (
        await executors.select_applicant_applications(
            session=session,
            server_id=100,
            applicant_user_id=200,
            statuses=(),
        )
        == []
    )
    assert (
        await executors.select_guild_applications_by_status(
            session=session,
            server_id=100,
            world="windia",
            normalized_guild_name="hive",
            statuses=(),
        )
        == []
    )
    session.scalars.assert_not_awaited()

    empty_scalars = MagicMock()
    empty_scalars.all.return_value = []
    session.scalars.return_value = empty_scalars

    await executors.select_applicant_applications(
        session=session,
        server_id=100,
        applicant_user_id=200,
        statuses=None,
    )
    sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "guild_applications.status IN" not in sql
    assert "ORDER BY guild_applications.created_at ASC, guild_applications.id ASC" in sql

    await executors.select_applicant_applications(
        session=session,
        server_id=100,
        applicant_user_id=200,
        statuses=(GuildApplicationStatus.OPEN,),
    )
    sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "guild_applications.status IN" in sql
    assert "ORDER BY guild_applications.created_at ASC, guild_applications.id ASC" in sql

    await executors.select_applicant_indexed_applications(
        session=session,
        server_id=100,
        applicant_user_id=200,
    )
    sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "guild_applications.thread_delete_after IS NOT NULL" in sql
    assert "ORDER BY guild_applications.created_at ASC, guild_applications.id ASC" in sql

    await executors.select_guild_applications_by_status(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        statuses=(GuildApplicationStatus.OPEN, GuildApplicationStatus.DRAFT),
    )
    sql, _ = compile_pg(session.scalars.await_args.args[0])
    assert "guild_applications.status IN" in sql
    assert "ORDER BY guild_applications.created_at ASC, guild_applications.id ASC" in sql


async def test_waitlist_entries_projection_and_blank_character_normalization():
    session = _mock_session()
    offered = datetime(2026, 12, 31, 10, 0, 0, tzinfo=UTC)
    execute_result = MagicMock()
    execute_result.all.return_value = [
        SimpleNamespace(
            id=1,
            server_id=100,
            world="windia",
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            applicant_username_snapshot="alice",
            applicant_display_name_snapshot="Alice",
            character_name="   ",
            preferred_name_snapshot="Ali",
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=1,
            card_channel_id=500,
            card_message_id=600,
            thread_id=700,
            thread_status_message_id=701,
            waitlist_prompt_message_id=None,
            waitlist_offered_at=offered,
        ),
        SimpleNamespace(
            id=2,
            server_id=100,
            world="windia",
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=201,
            applicant_username_snapshot="bob",
            applicant_display_name_snapshot="Bob",
            character_name=None,
            preferred_name_snapshot=None,
            status=GuildApplicationStatus.WAITLIST_PENDING,
            waitlist_position=2,
            card_channel_id=None,
            card_message_id=None,
            thread_id=None,
            thread_status_message_id=None,
            waitlist_prompt_message_id=None,
            waitlist_offered_at=offered,
        ),
        SimpleNamespace(
            id=3,
            server_id=100,
            world="windia",
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=202,
            applicant_username_snapshot="carol",
            applicant_display_name_snapshot="Carol",
            character_name="  Lumi  ",
            preferred_name_snapshot=None,
            status=GuildApplicationStatus.WAITLISTED,
            waitlist_position=3,
            card_channel_id=None,
            card_message_id=None,
            thread_id=None,
            thread_status_message_id=None,
            waitlist_prompt_message_id=None,
            waitlist_offered_at=offered,
        ),
    ]
    session.execute.return_value = execute_result

    entries = await executors.select_guild_waitlist_entries(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
    )
    assert [entry.character_name for entry in entries] == [None, None, "Lumi"]
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "jsonb_extract_path_text" in sql
    assert "guild_applications.waitlist_position IS NOT NULL" in sql
    assert "ORDER BY guild_applications.waitlist_position ASC, guild_applications.id ASC" in sql
    pending_param = next(val for val in params.values() if isinstance(val, tuple | list))
    assert set(pending_param) == {GuildApplicationStatus.WAITLIST_PENDING, GuildApplicationStatus.WAITLISTED}

    execute_result.all.return_value = []
    await executors.select_guild_waitlist_entries(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
        include_pending=False,
    )
    _, only_waitlisted_params = compile_pg(session.execute.await_args.args[0])
    waitlisted_param = next(val for val in only_waitlisted_params.values() if isinstance(val, tuple | list))
    assert tuple(waitlisted_param) == (GuildApplicationStatus.WAITLISTED,)


async def test_count_executors_group_aggregate_and_empty_results():
    session = _mock_session()
    empty_result = MagicMock()
    empty_result.all.return_value = []
    session.execute.return_value = empty_result

    assert (
        await executors.select_guild_application_status_counts(
            session=session,
            server_id=100,
            world="windia",
            normalized_guild_name="hive",
        )
        == GuildApplicationStatusCounts()
    )
    empty_server = await executors.select_server_active_application_counts(session=session, server_id=100)
    assert empty_server.by_guild == {}
    assert empty_server.totals == GuildApplicationStatusCounts()

    guild_result = MagicMock()
    guild_result.all.return_value = [
        SimpleNamespace(status=GuildApplicationStatus.OPEN, status_count=3),
        SimpleNamespace(status=GuildApplicationStatus.WAITLISTED, status_count=2),
    ]
    session.execute.return_value = guild_result

    guild_counts = await executors.select_guild_application_status_counts(
        session=session,
        server_id=100,
        world="windia",
        normalized_guild_name="hive",
    )
    assert guild_counts == GuildApplicationStatusCounts(draft=0, open=3, waitlist_pending=0, waitlisted=2)
    guild_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "GROUP BY guild_applications.status" in guild_sql

    server_result = MagicMock()
    server_result.all.return_value = [
        SimpleNamespace(
            world="windia",
            normalized_guild_name="hive",
            status=GuildApplicationStatus.DRAFT,
            status_count=1,
        ),
        SimpleNamespace(
            world="windia",
            normalized_guild_name="hive",
            status=GuildApplicationStatus.OPEN,
            status_count=2,
        ),
        SimpleNamespace(
            world="windia",
            normalized_guild_name="other",
            status=GuildApplicationStatus.WAITLIST_PENDING,
            status_count=4,
        ),
    ]
    session.execute.return_value = server_result

    server_counts = await executors.select_server_active_application_counts(session=session, server_id=100)
    assert server_counts.server_id == 100
    assert server_counts.by_guild[GuildApplicationKey(world="windia", normalized_guild_name="hive")] == (
        GuildApplicationStatusCounts(draft=1, open=2)
    )
    assert server_counts.by_guild[GuildApplicationKey(world="windia", normalized_guild_name="other")] == (
        GuildApplicationStatusCounts(waitlist_pending=4)
    )
    assert server_counts.totals == GuildApplicationStatusCounts(draft=1, open=2, waitlist_pending=4)
    server_sql, _ = compile_pg(session.execute.await_args.args[0])
    assert (
        "GROUP BY guild_applications.world, guild_applications.normalized_guild_name, guild_applications.status"
        in server_sql
    )


async def test_maintenance_executors_compile_expected_predicates_and_hydrate_rows():
    session = _mock_session()
    cutoff = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)

    await executors.select_applications_pending_removal_card_cleanup(session=session, server_id=100, limit=10)
    sql, params = compile_pg(session.scalars.await_args.args[0])
    assert "guild_applications.removal_card_cleanup_pending = true" in sql
    assert "IS true" not in sql
    assert "LIMIT" in sql
    assert 100 in params.values()
    assert 10 in params.values()

    await executors.select_applications_pending_removal_thread_cleanup(session=session, server_id=100, limit=5)
    sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "guild_applications.removal_thread_cleanup_pending = true" in sql
    assert "IS true" not in sql
    assert "questions_snapshot" not in sql
    assert "LIMIT" in sql

    await executors.select_applications_pending_removal_waitlist_role_cleanup(session=session, server_id=100, limit=7)
    sql, _ = compile_pg(session.execute.await_args.args[0])
    assert "guild_applications.removal_waitlist_role_cleanup_pending = true" in sql
    assert "IS true" not in sql
    assert "removal_waitlist_role_id" in sql
    assert "LIMIT" in sql

    session.scalar = AsyncMock(return_value=42)
    assert (
        await executors.select_has_active_waitlist_with_role(
            session=session,
            server_id=100,
            applicant_user_id=200,
            role_id=888,
            exclude_application_id=10,
        )
        is True
    )
    has_role_sql, has_role_params = compile_pg(session.scalar.await_args.args[0])
    assert "guild_applications.status =" in has_role_sql
    assert "guild_applications.assigned_waitlist_role_id =" in has_role_sql
    assert "guild_applications.id !=" in has_role_sql
    assert GuildApplicationStatus.WAITLISTED in has_role_params.values()
    assert 888 in has_role_params.values()
    assert 10 in has_role_params.values()

    await executors.select_active_applications_for_thread_health_check(
        session=session,
        null_thread_created_before=cutoff,
        server_id=100,
        limit=20,
    )
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "guild_applications.thread_id IS NOT NULL" in sql
    assert "guild_applications.status !=" in sql
    assert "guild_applications.created_at <=" in sql
    assert "LIMIT" in sql
    assert "ORDER BY guild_applications.created_at ASC, guild_applications.id ASC" in sql
    status_param = next(val for val in params.values() if isinstance(val, tuple | list))
    assert set(status_param) == set(ACTIVE_GUILD_APPLICATION_STATUSES)
    assert GuildApplicationStatus.WAITLISTED in params.values()
    assert 100 in params.values()
    assert 20 in params.values()

    await executors.select_expired_draft_applications(session=session, inactive_before=cutoff, limit=15)
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "guild_applications.status =" in sql
    assert GuildApplicationStatus.DRAFT in params.values()
    assert "guild_applications.last_activity_at <=" in sql
    assert "ORDER BY guild_applications.last_activity_at ASC, guild_applications.id ASC" in sql

    await executors.select_expired_waitlist_pending_applications(session=session, offered_before=cutoff)
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "guild_applications.status =" in sql
    assert GuildApplicationStatus.WAITLIST_PENDING in params.values()
    assert "guild_applications.waitlist_offered_at <=" in sql
    assert "ORDER BY guild_applications.waitlist_offered_at ASC, guild_applications.id ASC" in sql

    await executors.select_waitlist_pending_applications_needing_reminder(session=session, offered_before=cutoff)
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "guild_applications.status =" in sql
    assert GuildApplicationStatus.WAITLIST_PENDING in params.values()
    assert "guild_applications.waitlist_offered_at <=" in sql
    assert "guild_applications.waitlist_reminder_sent_at IS NULL" in sql

    await executors.select_applications_due_for_keepalive(session=session, keepalive_before=cutoff, limit=30)
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "guild_applications.status =" in sql
    assert GuildApplicationStatus.OPEN in params.values()
    assert "guild_applications.last_keepalive_at IS NOT NULL" in sql
    assert "guild_applications.last_keepalive_at <=" in sql
    assert "LIMIT" in sql
    assert 30 in params.values()
    assert "ORDER BY guild_applications.last_keepalive_at ASC, guild_applications.id ASC" in sql

    hydrated_result = MagicMock()
    hydrated_result.all.return_value = [
        SimpleNamespace(
            id=99,
            server_id=100,
            guild_config_id=None,
            world="windia",
            normalized_guild_name="hive",
            guild_name_snapshot="Hive",
            applicant_user_id=200,
            status=GuildApplicationStatus.ACCEPTED,
            thread_id=700,
            prereqs_launcher_message_id=701,
            questions_message_id=702,
            edit_prompt_message_id=None,
            thread_status_message_id=703,
            waitlist_prompt_message_id=None,
            card_channel_id=500,
            card_message_id=600,
            card_revision=4,
            waitlist_position=None,
            waitlist_offered_at=None,
            waitlist_reminder_sent_at=None,
            last_keepalive_at=cutoff,
            last_activity_at=cutoff,
            thread_delete_after=cutoff,
            removal_waitlist_role_id=None,
            created_at=cutoff,
        )
    ]
    session.execute.return_value = hydrated_result
    targets = await executors.select_applications_due_for_thread_deletion(
        session=session,
        delete_before=cutoff,
        limit=40,
    )
    assert len(targets) == 1
    assert targets[0].application_id == 99
    assert targets[0].card_channel_id == 500
    assert targets[0].card_message_id == 600
    assert targets[0].card_revision == 4
    assert targets[0].thread_delete_after == cutoff
    sql, params = compile_pg(session.execute.await_args.args[0])
    assert "guild_applications.thread_id IS NOT NULL" in sql
    assert "guild_applications.thread_delete_after IS NOT NULL" in sql
    assert "guild_applications.thread_delete_after <=" in sql
    assert "guild_applications.thread_deleted_at IS NULL" in sql
    assert "ORDER BY guild_applications.thread_delete_after ASC, guild_applications.id ASC" in sql
    status_param = next(val for val in params.values() if isinstance(val, tuple | list))
    assert set(status_param) == {
        GuildApplicationStatus.WAITLISTED,
        GuildApplicationStatus.ACCEPTED,
        GuildApplicationStatus.REJECTED,
    }
