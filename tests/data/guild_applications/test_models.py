"""Domain-specific model behavior, parity, and PostgreSQL DDL feature tests for guild applications.

Global ORM, identifier-length, UTCDateTime, JSONB null-binding, lazy='raise', and
import-boundary checks live in `tests/data/test_models.py`.
"""

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from data.common.models import Base
from data.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
    GUILD_APPLICATION_TEMPLATE_MAX_LENGTH,
    GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH,
    GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH,
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    MANUAL_WAITLIST_ALLOWED_STATUSES,
    RESOLVED_DECISION_GUILD_APPLICATION_STATUSES,
    SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    TERMINAL_GUILD_APPLICATION_STATUSES,
    THREAD_AUTO_DELETE_GUILD_APPLICATION_STATUSES,
    WAITLIST_GUILD_APPLICATION_STATUSES,
    GuildApplicationRoleAction,
    GuildApplicationStatus,
)
from data.guild_applications.models import (
    ServerApplicationGuild,
    ServerApplicationGuildRole,
)
from services.guild_applications.templates import (
    MAX_TEMPLATE_LENGTH,
    MAX_TRANSCRIPT_FILENAME_LENGTH,
    PREFERRED_NAME_MAX_LENGTH,
)
from services.guild_applications.waitlist import MAX_WAITLIST_SIZE


def _compile_table_ddl(table_name: str) -> str:
    table = Base.metadata.tables[table_name]
    return str(CreateTable(table).compile(dialect=postgresql.dialect()))


def test_guild_applications_status_group_partition_invariants():
    active = set(ACTIVE_GUILD_APPLICATION_STATUSES)
    submitted_active = set(SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES)
    waitlist = set(WAITLIST_GUILD_APPLICATION_STATUSES)
    terminal = set(TERMINAL_GUILD_APPLICATION_STATUSES)

    # Active and terminal status groups must form an exact disjoint partition of all statuses.
    assert active | terminal == set(GuildApplicationStatus)
    assert not (active & terminal)
    assert submitted_active == active - {GuildApplicationStatus.DRAFT}
    assert waitlist < submitted_active
    assert set(RESOLVED_DECISION_GUILD_APPLICATION_STATUSES) < terminal
    assert set(MANUAL_WAITLIST_ALLOWED_STATUSES) == {GuildApplicationStatus.WAITLISTED} | terminal
    assert set(THREAD_AUTO_DELETE_GUILD_APPLICATION_STATUSES) == {
        GuildApplicationStatus.WAITLISTED,
        GuildApplicationStatus.ACCEPTED,
        GuildApplicationStatus.REJECTED,
    }


def test_guild_applications_deferrable_and_fk_delete_policies():
    # Guild deletion must be blocked by ClassicRank guild RESTRICT, while deleting a guild config
    # preserves historical application rows via SET NULL.
    guilds_sql = _compile_table_ddl("server_application_guilds")
    assert (
        "CONSTRAINT fk_app_guilds_classicrank_guild FOREIGN KEY(world, normalized_guild_name) "
        "REFERENCES classicrank_guilds (world, normalized_name) ON DELETE RESTRICT"
    ) in guilds_sql

    # Question and waitlist position unique constraints must be deferrable for in-place renumbering.
    questions_sql = _compile_table_ddl("server_application_guild_questions")
    assert (
        "CONSTRAINT uq_app_guild_questions_guild_pos UNIQUE (guild_config_id, position) DEFERRABLE INITIALLY DEFERRED"
    ) in questions_sql

    apps_sql = _compile_table_ddl("guild_applications")
    assert "REFERENCES server_application_guilds (id) ON DELETE SET NULL" in apps_sql
    assert (
        "CONSTRAINT uq_guild_apps_waitlist_pos UNIQUE "
        "(server_id, world, normalized_guild_name, waitlist_position) DEFERRABLE INITIALLY DEFERRED"
    ) in apps_sql


def test_server_application_guild_role_id_properties():
    guild = ServerApplicationGuild(
        server_id=1,
        world="windia",
        normalized_guild_name="test",
        guild_name="Test",
        roles=[
            ServerApplicationGuildRole(action_kind=GuildApplicationRoleAction.ACCEPT_ADD, role_id=10),
            ServerApplicationGuildRole(action_kind=GuildApplicationRoleAction.ACCEPT_ADD, role_id=11),
            ServerApplicationGuildRole(action_kind=GuildApplicationRoleAction.ACCEPT_REMOVE, role_id=20),
            ServerApplicationGuildRole(action_kind=GuildApplicationRoleAction.REJECT_ADD, role_id=30),
            ServerApplicationGuildRole(action_kind=GuildApplicationRoleAction.REJECT_REMOVE, role_id=40),
            ServerApplicationGuildRole(action_kind=GuildApplicationRoleAction.REJECT_REMOVE, role_id=41),
        ],
    )
    assert guild.accept_add_role_ids == [10, 11]
    assert guild.accept_remove_role_ids == [20]
    assert guild.reject_add_role_ids == [30]
    assert guild.reject_remove_role_ids == [40, 41]


def test_guild_applications_data_and_service_constant_parity():
    assert GUILD_APPLICATIONS_MAX_WAITLIST_SIZE == MAX_WAITLIST_SIZE
    assert GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH == PREFERRED_NAME_MAX_LENGTH
    assert GUILD_APPLICATION_TEMPLATE_MAX_LENGTH == MAX_TEMPLATE_LENGTH
    assert GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH == MAX_TRANSCRIPT_FILENAME_LENGTH
    assert GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH == 1_000


def test_guild_applications_waitlist_v2_constraints_and_indexes():
    configs_sql = _compile_table_ddl("server_application_configs")
    assert "ck_server_application_configs_waitlist_status_ch_positive" in configs_sql
    assert "ck_server_application_configs_waitlist_status_msg_positive" in configs_sql
    assert "ck_server_application_configs_waitlist_role_id_positive" in configs_sql
    assert "ck_server_application_configs_channels_distinct" in configs_sql
    assert "ck_server_application_configs_waitlist_status_msg_ch_req" in configs_sql

    apps_sql = _compile_table_ddl("guild_applications")
    assert "card_resend_pending BOOLEAN DEFAULT false NOT NULL" in apps_sql
    assert "is_manual_waitlist BOOLEAN DEFAULT false NOT NULL" in apps_sql
    assert "waitlist_note VARCHAR(1000)" in apps_sql
    assert "ck_guild_applications_manual_waitlist_added_by_pair" in apps_sql
    assert "ck_guild_applications_waitlist_added_by_positive" in apps_sql
    assert "ck_guild_applications_manual_waitlist_status" in apps_sql
    assert "ck_guild_applications_waitlist_note_valid" in apps_sql
    assert "ck_guild_applications_assigned_waitlist_role_pos" in apps_sql
    assert "ck_guild_applications_removal_waitlist_role_valid" in apps_sql
    assert "ck_guild_applications_removal_wl_role_cleanup_valid" in apps_sql
    assert "status = 'waitlisted' AND (submitted_at IS NOT NULL OR is_manual_waitlist)" in apps_sql
    assert "status = 'waitlisted' AND thread_id IS NOT NULL" in apps_sql

    apps_indexes = {
        str(idx.name): str(idx.dialect_options["postgresql"]["where"])
        for idx in Base.metadata.tables["guild_applications"].indexes
    }
    assert apps_indexes["ix_guild_apps_keepalive"] == "status = 'open'"
    assert (
        apps_indexes["ix_guild_apps_thread_delete_after"] == "status IN ('waitlisted', 'accepted', 'rejected') "
        "AND thread_id IS NOT NULL AND thread_delete_after IS NOT NULL AND thread_deleted_at IS NULL"
    )
    assert apps_indexes["ix_guild_apps_removal_wl_role_pending"] == "removal_waitlist_role_cleanup_pending"
