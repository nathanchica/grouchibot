import importlib
import io
import json
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import render
from alembic.autogenerate.api import AutogenContext
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import BigInteger
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateIndex, CreateTable

from data.client import (
    DATABASE_URL_ENV_VAR,
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    UnsupportedPostgreSQLVersionError,
)
from data.common.models import UTCDateTime
from data.migrations.config import (
    DIRECT_DATABASE_URL_ENV_VAR,
    MIGRATION_REPORT_FILE_ENV_VAR,
    build_migration_connect_args,
    build_migration_report,
    get_migration_report_path,
    render_migration_item,
    resolve_migration_database_url,
    write_migration_report,
)
from data.models import Base

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI_PATH = REPO_ROOT / "alembic.ini"


def _make_alembic_config(*, output_buffer: io.StringIO | None = None, configure_logger: bool = False) -> Config:
    cfg = Config(str(ALEMBIC_INI_PATH), output_buffer=output_buffer)
    cfg.attributes["configure_logger"] = configure_logger
    return cfg


def _parse_create_table_ddl(stmt: str) -> tuple[str, list[str], list[str]]:
    match = re.match(r"^CREATE TABLE (\w+) \((.*)\)$", stmt)
    assert match is not None, f"Unexpected CREATE TABLE DDL: {stmt}"
    table_name, body = match.group(1), match.group(2)
    parts: list[str] = []
    depth = 0
    in_quotes = False
    current: list[str] = []
    for ch in body:
        # Ignore parens and commas inside SQL string literals like '[)' in tstzrange.
        if ch == "'":
            in_quotes = not in_quotes
        elif not in_quotes:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append("".join(current).strip())
                current = []
                continue
        current.append(ch)
    if current:
        parts.append("".join(current).strip())
    columns = sorted(part for part in parts if not part.startswith("CONSTRAINT "))
    constraints = sorted(part for part in parts if part.startswith("CONSTRAINT "))
    return table_name, columns, constraints


def _extract_migration_ddl(sql_text: str) -> tuple[dict[str, tuple[list[str], list[str]]], set[str]]:
    cleaned = "\n".join(line for line in sql_text.splitlines() if not line.strip().startswith("--"))
    statements = [re.sub(r"\s+", " ", stmt).strip() for stmt in cleaned.split(";") if stmt.strip()]
    tables: dict[str, tuple[list[str], list[str]]] = {}
    indexes_by_name: dict[str, str] = {}
    for stmt in statements:
        if stmt.startswith("CREATE TABLE ") and not stmt.startswith("CREATE TABLE alembic_version"):
            table_name, columns, constraints = _parse_create_table_ddl(stmt)
            tables[table_name] = (columns, constraints)
        elif stmt.startswith(("CREATE INDEX ", "CREATE UNIQUE INDEX ")):
            idx_match = re.match(r"^CREATE (?:UNIQUE )?INDEX (\w+) ", stmt)
            assert idx_match is not None, f"Unexpected CREATE INDEX DDL: {stmt}"
            indexes_by_name[idx_match.group(1)] = stmt
        elif stmt.startswith("DROP TABLE "):
            drop_match = re.match(r"^DROP TABLE (\w+)$", stmt)
            assert drop_match is not None, f"Unexpected DROP TABLE DDL: {stmt}"
            tables.pop(drop_match.group(1), None)
        elif stmt.startswith("DROP INDEX "):
            drop_idx_match = re.match(r"^DROP INDEX (\w+)$", stmt)
            assert drop_idx_match is not None, f"Unexpected DROP INDEX DDL: {stmt}"
            indexes_by_name.pop(drop_idx_match.group(1), None)
        elif stmt.startswith("ALTER TABLE "):
            drop_ck = re.match(r"^ALTER TABLE (\w+) DROP CONSTRAINT (\w+)$", stmt)
            if drop_ck is not None:
                table_name, constraint_name = drop_ck.group(1), drop_ck.group(2)
                columns, constraints = tables[table_name]
                tables[table_name] = (
                    columns,
                    [c for c in constraints if not c.startswith(f"CONSTRAINT {constraint_name} ")],
                )
                continue
            add_ck = re.match(r"^ALTER TABLE (\w+) ADD (CONSTRAINT \w+ .*)$", stmt)
            if add_ck is not None:
                table_name, constraint_sql = add_ck.group(1), add_ck.group(2)
                columns, constraints = tables[table_name]
                tables[table_name] = (columns, sorted([*constraints, constraint_sql]))
                continue
            add_col = re.match(r"^ALTER TABLE (\w+) ADD COLUMN (.*)$", stmt)
            if add_col is not None:
                table_name, column_sql = add_col.group(1), add_col.group(2)
                columns, constraints = tables[table_name]
                tables[table_name] = (sorted([*columns, column_sql]), constraints)
                continue
            drop_col = re.match(r"^ALTER TABLE (\w+) DROP COLUMN (\w+)$", stmt)
            if drop_col is not None:
                table_name, col_name = drop_col.group(1), drop_col.group(2)
                columns, constraints = tables[table_name]
                tables[table_name] = (
                    [c for c in columns if not c.startswith(f"{col_name} ")],
                    constraints,
                )
    return tables, set(indexes_by_name.values())


def test_resolve_migration_database_url_precedence_and_normalization(monkeypatch: pytest.MonkeyPatch):
    direct_url = (
        "postgres://user:directpw@ep-cool-rain-123.us-east-2.aws.neon.tech"
        "/neondb?sslmode=require&channel_binding=require"
    )
    pooled_url = (
        "postgresql://user:poolpw@ep-cool-rain-123-pooler.us-east-2.aws.neon.tech"
        "/neondb?sslmode=require&channel_binding=require"
    )
    fallback_url = "postgresql://user:cfgpw@localhost:5432/grouchibot"

    monkeypatch.setenv(DIRECT_DATABASE_URL_ENV_VAR, direct_url)
    monkeypatch.setenv(DATABASE_URL_ENV_VAR, pooled_url)
    resolved = resolve_migration_database_url(config_url=fallback_url)
    assert resolved is not None
    assert resolved.drivername == "postgresql+psycopg"
    assert resolved.host == "ep-cool-rain-123.us-east-2.aws.neon.tech"
    assert resolved.query["sslmode"] == "require"
    assert resolved.query["channel_binding"] == "require"

    # Unset DIRECT_DATABASE_URL falls back cleanly to DATABASE_URL
    monkeypatch.delenv(DIRECT_DATABASE_URL_ENV_VAR, raising=False)
    resolved_from_db_url = resolve_migration_database_url(config_url=fallback_url)
    assert resolved_from_db_url is not None
    assert resolved_from_db_url.host == "ep-cool-rain-123-pooler.us-east-2.aws.neon.tech"

    # Placeholder DIRECT_DATABASE_URL also falls back to DATABASE_URL
    monkeypatch.setenv(DIRECT_DATABASE_URL_ENV_VAR, "your_database_url_here")
    resolved_pooled = resolve_migration_database_url(config_url=fallback_url)
    assert resolved_pooled is not None
    assert resolved_pooled.host == "ep-cool-rain-123-pooler.us-east-2.aws.neon.tech"

    monkeypatch.delenv(DIRECT_DATABASE_URL_ENV_VAR, raising=False)
    monkeypatch.delenv(DATABASE_URL_ENV_VAR, raising=False)
    resolved_cfg = resolve_migration_database_url(config_url=fallback_url)
    assert resolved_cfg is not None
    assert resolved_cfg.drivername == "postgresql+psycopg"
    assert resolved_cfg.host == "localhost"

    assert resolve_migration_database_url(config_url=None, allow_missing=True) is None
    with pytest.raises(ValueError, match="Neither DIRECT_DATABASE_URL nor DATABASE_URL"):
        resolve_migration_database_url(config_url="   ", allow_missing=False)


def test_build_migration_connect_args_for_direct_and_pooled_neon_urls(caplog: pytest.LogCaptureFixture):
    direct = make_url("postgresql+psycopg://u:p@ep-cool-rain-123.us-east-2.aws.neon.tech/neondb?sslmode=require")
    pooled = make_url("postgresql+psycopg://u:p@ep-cool-rain-123-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require")

    with caplog.at_level(logging.WARNING, logger="grouchibot.data.migrations"):
        direct_args = build_migration_connect_args(direct)
    assert direct_args == {"connect_timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS}
    assert caplog.records == []

    with caplog.at_level(logging.WARNING, logger="grouchibot.data.migrations"):
        pooled_args = build_migration_connect_args(pooled)
    assert pooled_args == {
        "connect_timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS,
        "prepare_threshold": None,
    }
    assert len(caplog.records) == 1
    assert "DIRECT_DATABASE_URL" in caplog.records[0].message

    with_url_timeout = make_url(
        "postgresql+psycopg://u:p@ep-cool-rain-123.us-east-2.aws.neon.tech/neondb?sslmode=require&connect_timeout=30"
    )
    assert build_migration_connect_args(with_url_timeout) == {}

    with_blank_timeout = make_url(
        "postgresql+psycopg://u:p@ep-cool-rain-123.us-east-2.aws.neon.tech/neondb?connect_timeout=%20%20"
    )
    assert build_migration_connect_args(with_blank_timeout) == {
        "connect_timeout": DEFAULT_CONNECT_TIMEOUT_SECONDS,
    }


def test_render_migration_item_renders_utc_datetime_as_sa_datetime():
    utc_type = UTCDateTime()
    assert render_migration_item("type", utc_type, object()) == "sa.DateTime(timezone=True)"
    assert render_migration_item("type", BigInteger(), object()) is False
    assert render_migration_item("server_default", utc_type, object()) is False

    dialect = postgresql.dialect()
    mig_ctx = MigrationContext.configure(
        dialect=dialect,
        opts={
            "target_metadata": Base.metadata,
            "user_module_prefix": None,
            "sqlalchemy_module_prefix": "sa.",
            "render_item": render_migration_item,
        },
    )
    autogen_ctx = AutogenContext(mig_ctx)

    utc_columns = [
        column
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, UTCDateTime)
    ]
    assert len(utc_columns) == 95
    for column in utc_columns:
        assert render._repr_type(column.type, autogen_ctx) == "sa.DateTime(timezone=True)"

    assert autogen_ctx.imports == set()


def test_alembic_script_directory_has_single_head():
    cfg = _make_alembic_config()
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert heads == ["0020_guild_apps_waitlist_v2"]


def test_alembic_revision_ids_fit_version_num_column():
    cfg = _make_alembic_config()
    script = ScriptDirectory.from_config(cfg)
    for rev in script.walk_revisions():
        assert len(rev.revision) <= 32, f"Revision ID {rev.revision!r} exceeds alembic_version VARCHAR(32)"


def test_alembic_offline_upgrade_and_downgrade_sql_generation(monkeypatch: pytest.MonkeyPatch):
    # Setting DATABASE_URL while unsetting DIRECT_DATABASE_URL must never leak credentials into offline SQL
    secret = "offline_secret_pw"
    monkeypatch.delenv(DIRECT_DATABASE_URL_ENV_VAR, raising=False)
    monkeypatch.setenv(DATABASE_URL_ENV_VAR, f"postgresql://user:{secret}@localhost:5432/grouchibot")

    upgrade_buf = io.StringIO()
    upgrade_cfg = _make_alembic_config(output_buffer=upgrade_buf)
    command.upgrade(upgrade_cfg, "head", sql=True)
    upgrade_sql = upgrade_buf.getvalue()
    assert secret not in upgrade_sql

    for table_name in Base.metadata.tables:
        assert f"CREATE TABLE {table_name} (" in upgrade_sql
        assert f"ck_{table_name}_ck_" not in upgrade_sql

    assert "CREATE TABLE alembic_version (" in upgrade_sql
    assert "DELETE FROM fame_messages;" in upgrade_sql
    assert "id BIGINT GENERATED ALWAYS AS IDENTITY" in upgrade_sql
    assert "sort_order BIGINT GENERATED ALWAYS AS IDENTITY" in upgrade_sql
    assert "CREATE TABLE fame_message_targets (" in upgrade_sql
    assert "CONSTRAINT pk_fame_message_targets PRIMARY KEY (message_id, target_id)" in upgrade_sql
    assert "~ '[^[:space:]]'" in upgrade_sql
    assert "btrim(" not in upgrade_sql
    assert 'COLLATE "C"' in upgrade_sql
    assert "INCLUDE (amount)" in upgrade_sql
    assert "INCLUDE (expires_at)" in upgrade_sql
    assert "expires_at > joined_at" in upgrade_sql
    assert "ON DELETE CASCADE" in upgrade_sql
    assert "WHERE source_id IS NOT NULL" in upgrade_sql
    assert "WHERE idempotency_key IS NOT NULL" in upgrade_sql
    assert "WHERE role_id IS NOT NULL" in upgrade_sql
    assert "WHERE expires_at IS NOT NULL" in upgrade_sql
    assert "total_fame DESC" in upgrade_sql
    assert "timestamp DESC" in upgrade_sql
    assert "DELETE FROM user_characters WHERE id IN (" in upgrade_sql
    assert "ADD CONSTRAINT uq_user_characters_normalized_name UNIQUE (normalized_name);" in upgrade_sql
    assert "INCLUDE (end_minute)" in upgrade_sql
    assert "mod(start_minute, 30) = 0 AND mod(end_minute, 30) = 0" in upgrade_sql
    assert "override_mode IN ('replace', 'add')" in upgrade_sql
    assert "ADD COLUMN is_paused BOOLEAN DEFAULT false NOT NULL;" in upgrade_sql
    assert "ADD COLUMN channel_id BIGINT;" in upgrade_sql
    assert "ck_parties_channel_id_positive" in upgrade_sql
    assert "WHERE channel_id IS NOT NULL" in upgrade_sql
    assert "CREATE EXTENSION IF NOT EXISTS btree_gist;" in upgrade_sql
    assert "ADD COLUMN party_kind VARCHAR(32) DEFAULT 'standard' NOT NULL;" in upgrade_sql
    assert "ck_parties_party_kind" in upgrade_sql
    assert "ck_parties_rotation_channel_required" in upgrade_sql
    assert "uq_parties_id_server_id_party_kind" in upgrade_sql
    assert "fk_rotations_party_server_kind" in upgrade_sql
    assert "ck_rotations_party_kind" in upgrade_sql
    assert "ck_rotations_horizon_status" in upgrade_sql
    assert "uq_rotations_id_server_id" in upgrade_sql
    assert "uq_rotation_teams_rotation_id_id" in upgrade_sql
    assert "fk_rotation_slots_rotation_team" in upgrade_sql
    assert "uq_rotation_slots_rotation_id_id" in upgrade_sql
    assert "fk_rotation_shifts_rotation_server" in upgrade_sql
    assert "fk_rotation_shifts_rotation_slot" in upgrade_sql
    assert "uq_rotation_shifts_rotation_id_slot_id_id" in upgrade_sql
    assert "fk_rotation_fill_requests_rotation_slot" in upgrade_sql
    assert "fk_rotation_fill_requests_shift" in upgrade_sql
    assert "ON DELETE SET NULL (shift_id)" in upgrade_sql
    assert "ck_rotation_shifts_max_duration" in upgrade_sql
    assert "excl_rotation_shifts_slot_time" in upgrade_sql
    assert "excl_rotation_shifts_server_user_time" in upgrade_sql
    assert "BIGINT[] DEFAULT '{}' NOT NULL" in upgrade_sql
    assert "CREATE TABLE server_daily_levelup_configs (" in upgrade_sql
    assert "CREATE TABLE server_daily_levelup_roles (" in upgrade_sql
    assert "ix_server_daily_levelup_roles_server_order" in upgrade_sql
    assert "CREATE TABLE classicrank_character_daily_history (" in upgrade_sql
    assert "ix_classicrank_daily_history_lookup" in upgrade_sql
    assert "CREATE TABLE daily_levelup_posts (" in upgrade_sql
    assert "ix_daily_levelup_posts_day_server" in upgrade_sql
    assert "ALTER TABLE classicrank_characters ADD COLUMN guild_name VARCHAR(64);" in upgrade_sql
    assert "ck_classicrank_characters_guild_name_nonempty" in upgrade_sql
    assert "CREATE TABLE classicrank_guilds (" in upgrade_sql
    assert "ix_classicrank_guilds_world_fetched_at" in upgrade_sql
    assert "CREATE TABLE classicrank_guild_roster_members (" in upgrade_sql
    assert "CREATE TABLE classicrank_guild_roster_snapshots (" in upgrade_sql
    assert "uq_cr_guild_roster_snaps_daily" in upgrade_sql
    assert "ix_cr_guild_roster_snaps_daily_lookup" in upgrade_sql
    assert "CREATE TABLE server_guild_roster_watch_configs (" in upgrade_sql
    assert "CREATE TABLE server_guild_roster_watch_guilds (" in upgrade_sql
    assert "ix_guild_watch_guilds_server_order" in upgrade_sql
    assert "ix_guild_watch_guilds_world_key" in upgrade_sql
    assert "ix_guild_watch_guilds_baseline" in upgrade_sql
    assert "CREATE TABLE guild_roster_watch_posts (" in upgrade_sql
    assert "ix_guild_roster_watch_posts_day_server" in upgrade_sql
    assert "DELETE FROM parties WHERE party_kind = 'rotation';" in upgrade_sql
    assert "CREATE TABLE rotation_leaders (" in upgrade_sql
    assert "CREATE TABLE rotation_members (" in upgrade_sql
    assert "CREATE TABLE rotation_blocks (" in upgrade_sql
    assert "CREATE TABLE rotation_checkins (" in upgrade_sql
    assert "CREATE TABLE rotation_playtime_sessions (" in upgrade_sql
    assert "CREATE TABLE rotation_playtime_totals (" in upgrade_sql
    assert "ON DELETE SET NULL (slot_id)" in upgrade_sql
    assert "excl_rotation_fill_requests_active_slot_gap" in upgrade_sql
    assert "uq_rotation_blocks_server_user_block" in upgrade_sql
    assert "ix_rot_playtime_totals_rot_seconds" in upgrade_sql
    assert "CREATE TABLE server_application_configs (" in upgrade_sql
    assert "CREATE TABLE server_application_guilds (" in upgrade_sql
    assert "CREATE TABLE server_application_guild_roles (" in upgrade_sql
    assert "CREATE TABLE server_application_guild_questions (" in upgrade_sql
    assert "CREATE TABLE guild_applications (" in upgrade_sql
    assert "fk_app_guilds_classicrank_guild" in upgrade_sql
    assert "fk_guild_applications_guild_config_id" in upgrade_sql
    assert "DEFERRABLE INITIALLY DEFERRED" in upgrade_sql
    assert "uq_app_guild_questions_guild_pos" in upgrade_sql
    assert "uq_guild_apps_waitlist_pos" in upgrade_sql
    assert "uq_guild_apps_active_applicant" in upgrade_sql
    assert "uq_guild_apps_thread_id" in upgrade_sql
    assert "JSONB" in upgrade_sql
    assert "ON DELETE RESTRICT" in upgrade_sql
    assert "ON DELETE SET NULL" in upgrade_sql
    assert "ALTER TABLE server_daily_levelup_configs ADD COLUMN show_streaks BOOLEAN DEFAULT true NOT NULL;" in (
        upgrade_sql
    )
    assert "ALTER TABLE server_application_configs ADD COLUMN waitlist_status_channel_id BIGINT;" in upgrade_sql
    assert "ALTER TABLE server_application_configs ADD COLUMN waitlist_status_message_id BIGINT;" in upgrade_sql
    assert "ALTER TABLE server_application_configs ADD COLUMN waitlist_role_id BIGINT;" in upgrade_sql
    assert "ck_server_application_configs_channels_distinct" in upgrade_sql
    assert "ck_server_application_configs_waitlist_status_msg_ch_req" in upgrade_sql
    assert "ALTER TABLE guild_applications ADD COLUMN card_resend_pending BOOLEAN DEFAULT false NOT NULL;" in (
        upgrade_sql
    )
    assert "ALTER TABLE guild_applications ADD COLUMN is_manual_waitlist BOOLEAN DEFAULT false NOT NULL;" in (
        upgrade_sql
    )
    assert "ALTER TABLE guild_applications ADD COLUMN waitlist_added_by_user_id BIGINT;" in upgrade_sql
    assert "ALTER TABLE guild_applications ADD COLUMN waitlist_note VARCHAR(1000);" in upgrade_sql
    assert "ALTER TABLE guild_applications ADD COLUMN assigned_waitlist_role_id BIGINT;" in upgrade_sql
    assert (
        "ALTER TABLE guild_applications ADD COLUMN removal_waitlist_role_cleanup_pending "
        "BOOLEAN DEFAULT false NOT NULL;" in upgrade_sql
    )
    assert "ALTER TABLE guild_applications ADD COLUMN removal_waitlist_role_id BIGINT;" in upgrade_sql
    assert "ix_guild_apps_removal_wl_role_pending" in upgrade_sql

    migration_tables, migration_indexes = _extract_migration_ddl(upgrade_sql)
    dialect = postgresql.dialect()
    metadata_tables: dict[str, tuple[list[str], list[str]]] = {}
    metadata_indexes: set[str] = set()
    for table in Base.metadata.sorted_tables:
        table_ddl = re.sub(r"\s+", " ", str(CreateTable(table).compile(dialect=dialect))).strip()
        table_name, columns, constraints = _parse_create_table_ddl(table_ddl)
        metadata_tables[table_name] = (columns, constraints)
        for idx in table.indexes:
            metadata_indexes.add(re.sub(r"\s+", " ", str(CreateIndex(idx).compile(dialect=dialect))).strip())

    assert set(migration_tables) == set(metadata_tables)
    for table_name, expected_table in metadata_tables.items():
        assert migration_tables[table_name] == expected_table, f"DDL mismatch for table {table_name}"
    assert migration_indexes == metadata_indexes

    downgrade_buf = io.StringIO()
    downgrade_cfg = _make_alembic_config(output_buffer=downgrade_buf)
    command.downgrade(downgrade_cfg, "head:base", sql=True)
    downgrade_sql = downgrade_buf.getvalue()

    for table_name in Base.metadata.tables:
        assert f"DROP TABLE {table_name};" in downgrade_sql

    assert downgrade_sql.index("DROP TABLE server_config_roles;") < downgrade_sql.index("DROP TABLE server_configs;")
    assert downgrade_sql.index("DROP TABLE server_daily_levelup_roles;") < downgrade_sql.index(
        "DROP TABLE server_daily_levelup_configs;"
    )
    assert downgrade_sql.index("DROP TABLE server_guild_roster_watch_guilds;") < downgrade_sql.index(
        "DROP TABLE server_guild_roster_watch_configs;"
    )
    assert downgrade_sql.index("DROP TABLE server_guild_roster_watch_guilds;") < downgrade_sql.index(
        "DROP TABLE classicrank_guild_roster_snapshots;"
    )
    assert downgrade_sql.index("DROP TABLE guild_applications;") < downgrade_sql.index(
        "DROP TABLE server_application_guilds;"
    )
    assert downgrade_sql.index("DROP TABLE server_application_guild_questions;") < downgrade_sql.index(
        "DROP TABLE server_application_guilds;"
    )
    assert downgrade_sql.index("DROP TABLE server_application_guild_roles;") < downgrade_sql.index(
        "DROP TABLE server_application_guilds;"
    )
    assert downgrade_sql.index("DROP TABLE server_application_guilds;") < downgrade_sql.index(
        "DROP TABLE server_application_configs;"
    )
    assert downgrade_sql.index("DROP TABLE server_application_guilds;") < downgrade_sql.index(
        "DROP TABLE classicrank_guilds;"
    )
    assert downgrade_sql.index("DROP TABLE classicrank_guild_roster_members;") < downgrade_sql.index(
        "DROP TABLE classicrank_guilds;"
    )
    assert downgrade_sql.index("DROP TABLE fame_message_targets;") < downgrade_sql.index("DROP TABLE fame_messages;")
    assert downgrade_sql.index("DROP TABLE fame_card_targets;") < downgrade_sql.index("DROP TABLE fame_cards;")
    assert downgrade_sql.index("DROP TABLE party_members;") < downgrade_sql.index("DROP TABLE parties;")
    assert downgrade_sql.index("DROP TABLE party_leaders;") < downgrade_sql.index("DROP TABLE parties;")
    assert downgrade_sql.index("DROP TABLE rotation_playtime_totals;") < downgrade_sql.index("DROP TABLE rotations;")
    assert downgrade_sql.index("DROP TABLE rotation_playtime_sessions;") < downgrade_sql.index(
        "DROP TABLE rotation_slots;"
    )
    assert downgrade_sql.index("DROP TABLE rotation_opt_outs;") < downgrade_sql.index("DROP TABLE rotations;")
    assert downgrade_sql.index("DROP TABLE rotation_fill_requests;") < downgrade_sql.index("DROP TABLE rotation_slots;")
    assert downgrade_sql.index("DROP TABLE rotation_checkins;") < downgrade_sql.index("DROP TABLE rotation_slots;")
    assert downgrade_sql.index("DROP TABLE rotation_blocks;") < downgrade_sql.index("DROP TABLE rotation_slots;")
    assert downgrade_sql.index("DROP TABLE rotation_slot_priorities;") < downgrade_sql.index(
        "DROP TABLE rotation_members;"
    )
    assert downgrade_sql.index("DROP TABLE rotation_slot_priorities;") < downgrade_sql.index(
        "DROP TABLE rotation_slots;"
    )
    assert downgrade_sql.index("DROP TABLE rotation_slots;") < downgrade_sql.index("DROP TABLE rotation_teams;")
    assert downgrade_sql.index("DROP TABLE rotation_teams;") < downgrade_sql.index("DROP TABLE rotations;")
    assert downgrade_sql.index("DROP TABLE rotation_members;") < downgrade_sql.index("DROP TABLE rotations;")
    assert downgrade_sql.index("DROP TABLE rotation_leaders;") < downgrade_sql.index("DROP TABLE rotations;")

    step_down_0020_buf = io.StringIO()
    step_down_0020_cfg = _make_alembic_config(output_buffer=step_down_0020_buf)
    command.downgrade(step_down_0020_cfg, "0020_guild_apps_waitlist_v2:0019_daily_levelup_streaks", sql=True)
    step_down_0020_sql = step_down_0020_buf.getvalue()
    assert "DROP INDEX ix_guild_apps_removal_wl_role_pending;" in step_down_0020_sql
    assert (
        "WHERE status IN ('accepted', 'rejected') AND thread_delete_after IS NOT NULL AND thread_deleted_at IS NULL"
        in (step_down_0020_sql)
    )
    assert "WHERE status IN ('open', 'waitlisted')" in step_down_0020_sql
    assert "ALTER TABLE guild_applications DROP COLUMN removal_waitlist_role_id;" in step_down_0020_sql
    assert "ALTER TABLE guild_applications DROP COLUMN removal_waitlist_role_cleanup_pending;" in step_down_0020_sql
    assert "ALTER TABLE guild_applications DROP COLUMN assigned_waitlist_role_id;" in step_down_0020_sql
    assert "ALTER TABLE guild_applications DROP COLUMN waitlist_note;" in step_down_0020_sql
    assert "ALTER TABLE guild_applications DROP COLUMN waitlist_added_by_user_id;" in step_down_0020_sql
    assert "ALTER TABLE guild_applications DROP COLUMN is_manual_waitlist;" in step_down_0020_sql
    assert "ALTER TABLE guild_applications DROP COLUMN card_resend_pending;" in step_down_0020_sql
    assert "ALTER TABLE server_application_configs DROP COLUMN waitlist_role_id;" in step_down_0020_sql
    assert "ALTER TABLE server_application_configs DROP COLUMN waitlist_status_message_id;" in step_down_0020_sql
    assert "ALTER TABLE server_application_configs DROP COLUMN waitlist_status_channel_id;" in step_down_0020_sql
    # Ensure modified constraints referencing is_manual_waitlist are dropped BEFORE dropping the column.
    assert step_down_0020_sql.index("DROP CONSTRAINT ck_guild_applications_submitted_at_status;") < (
        step_down_0020_sql.index("DROP COLUMN is_manual_waitlist;")
    )
    assert step_down_0020_sql.index("DROP CONSTRAINT ck_guild_applications_removal_card_cleanup_valid;") < (
        step_down_0020_sql.index("DROP COLUMN is_manual_waitlist;")
    )
    # Restored 0018 constraints must reappear after column drops.
    assert "thread_delete_after IS NULL OR status IN ('accepted', 'rejected')" in step_down_0020_sql

    step_down_0019_buf = io.StringIO()
    step_down_0019_cfg = _make_alembic_config(output_buffer=step_down_0019_buf)
    command.downgrade(step_down_0019_cfg, "0019_daily_levelup_streaks:0018_guild_applications", sql=True)
    step_down_0019_sql = step_down_0019_buf.getvalue()
    assert "ALTER TABLE server_daily_levelup_configs DROP COLUMN show_streaks;" in step_down_0019_sql

    step_down_0018_buf = io.StringIO()
    step_down_0018_cfg = _make_alembic_config(output_buffer=step_down_0018_buf)
    command.downgrade(step_down_0018_cfg, "0018_guild_applications:0017_rotation_v2_cutover", sql=True)
    step_down_0018_sql = step_down_0018_buf.getvalue()
    assert "DROP INDEX ix_guild_apps_removal_thread_pending;" in step_down_0018_sql
    assert "DROP INDEX ix_guild_apps_removal_card_pending;" in step_down_0018_sql
    assert "DROP INDEX ix_guild_apps_thread_delete_after;" in step_down_0018_sql
    assert "DROP INDEX ix_guild_apps_keepalive;" in step_down_0018_sql
    assert "DROP INDEX ix_guild_apps_waitlist_pending_offered;" in step_down_0018_sql
    assert "DROP INDEX ix_guild_apps_draft_activity;" in step_down_0018_sql
    assert "DROP INDEX ix_guild_apps_guild_config_id;" in step_down_0018_sql
    assert "DROP INDEX ix_guild_apps_server_applicant_status;" in step_down_0018_sql
    assert "DROP INDEX ix_guild_apps_guild_status;" in step_down_0018_sql
    assert "DROP INDEX uq_guild_apps_thread_id;" in step_down_0018_sql
    assert "DROP INDEX uq_guild_apps_active_applicant;" in step_down_0018_sql
    assert "DROP TABLE guild_applications;" in step_down_0018_sql
    assert "DROP TABLE server_application_guild_questions;" in step_down_0018_sql
    assert "DROP INDEX ix_app_guild_roles_guild_order;" in step_down_0018_sql
    assert "DROP INDEX uq_app_guild_roles_reject_role;" in step_down_0018_sql
    assert "DROP INDEX uq_app_guild_roles_accept_role;" in step_down_0018_sql
    assert "DROP TABLE server_application_guild_roles;" in step_down_0018_sql
    assert "DROP INDEX ix_app_guilds_world_key;" in step_down_0018_sql
    assert "DROP INDEX ix_app_guilds_server_order;" in step_down_0018_sql
    assert "DROP INDEX uq_app_guilds_server_threads_parent;" in step_down_0018_sql
    assert "DROP INDEX uq_app_guilds_server_waitlist_channel;" in step_down_0018_sql
    assert "DROP INDEX uq_app_guilds_server_open_channel;" in step_down_0018_sql
    assert "DROP TABLE server_application_guilds;" in step_down_0018_sql
    assert "DROP TABLE server_application_configs;" in step_down_0018_sql

    step_down_0017_buf = io.StringIO()
    step_down_0017_cfg = _make_alembic_config(output_buffer=step_down_0017_buf)
    command.downgrade(step_down_0017_cfg, "0017_rotation_v2_cutover:0016_guild_roster_watch", sql=True)
    step_down_0017_sql = step_down_0017_buf.getvalue()
    assert "DROP TABLE rotation_playtime_totals;" in step_down_0017_sql
    assert "DROP TABLE rotation_playtime_sessions;" in step_down_0017_sql
    assert "DROP TABLE rotation_blocks;" in step_down_0017_sql
    assert "DROP TABLE rotation_checkins;" in step_down_0017_sql
    assert "DROP TABLE rotation_members;" in step_down_0017_sql
    assert "DROP TABLE rotation_leaders;" in step_down_0017_sql
    assert "ALTER TABLE parties ADD COLUMN party_kind VARCHAR(32) DEFAULT 'standard' NOT NULL;" in step_down_0017_sql
    assert "CREATE TABLE rotation_shifts (" in step_down_0017_sql

    step_down_0016_buf = io.StringIO()
    step_down_0016_cfg = _make_alembic_config(output_buffer=step_down_0016_buf)
    command.downgrade(step_down_0016_cfg, "0016_guild_roster_watch:0015_classicrank_guild_name", sql=True)
    step_down_0016_sql = step_down_0016_buf.getvalue()
    assert "DROP INDEX ix_guild_roster_watch_posts_day_server;" in step_down_0016_sql
    assert "DROP TABLE guild_roster_watch_posts;" in step_down_0016_sql
    assert "DROP TABLE server_guild_roster_watch_guilds;" in step_down_0016_sql
    assert "DROP TABLE server_guild_roster_watch_configs;" in step_down_0016_sql
    assert "DROP TABLE classicrank_guild_roster_snapshots;" in step_down_0016_sql
    assert "DROP TABLE classicrank_guild_roster_members;" in step_down_0016_sql
    assert "DROP TABLE classicrank_guilds;" in step_down_0016_sql

    step_down_0015_buf = io.StringIO()
    step_down_0015_cfg = _make_alembic_config(output_buffer=step_down_0015_buf)
    command.downgrade(step_down_0015_cfg, "0015_classicrank_guild_name:0014_daily_levelup_posts_idx", sql=True)
    step_down_0015_sql = step_down_0015_buf.getvalue()
    assert "DROP CONSTRAINT ck_classicrank_characters_guild_name_nonempty;" in step_down_0015_sql
    assert "ALTER TABLE classicrank_characters DROP COLUMN guild_name;" in step_down_0015_sql

    step_down_0014_buf = io.StringIO()
    step_down_0014_cfg = _make_alembic_config(output_buffer=step_down_0014_buf)
    command.downgrade(step_down_0014_cfg, "0014_daily_levelup_posts_idx:0013_daily_levelup_and_history", sql=True)
    step_down_0014_sql = step_down_0014_buf.getvalue()
    assert "DROP INDEX ix_daily_levelup_posts_day_server;" in step_down_0014_sql

    step_down_0013_buf = io.StringIO()
    step_down_0013_cfg = _make_alembic_config(output_buffer=step_down_0013_buf)
    command.downgrade(step_down_0013_cfg, "0013_daily_levelup_and_history:0012_add_rotation_system", sql=True)
    step_down_0013_sql = step_down_0013_buf.getvalue()
    assert "DROP TABLE daily_levelup_posts;" in step_down_0013_sql
    assert "DROP INDEX ix_classicrank_daily_history_lookup;" in step_down_0013_sql
    assert "DROP TABLE classicrank_character_daily_history;" in step_down_0013_sql
    assert "DROP INDEX ix_server_daily_levelup_roles_server_order;" in step_down_0013_sql
    assert "DROP TABLE server_daily_levelup_roles;" in step_down_0013_sql
    assert "DROP TABLE server_daily_levelup_configs;" in step_down_0013_sql
    assert step_down_0013_sql.index("DROP TABLE server_daily_levelup_roles;") < step_down_0013_sql.index(
        "DROP TABLE server_daily_levelup_configs;"
    )

    step_down_0012_buf = io.StringIO()
    step_down_0012_cfg = _make_alembic_config(output_buffer=step_down_0012_buf)
    command.downgrade(step_down_0012_cfg, "0012_add_rotation_system:0011_party_channel_id", sql=True)
    step_down_0012_sql = step_down_0012_buf.getvalue()
    assert "DROP EXTENSION" not in step_down_0012_sql
    assert "DROP TABLE rotation_opt_outs;" in step_down_0012_sql
    assert "DROP TABLE rotation_fill_requests;" in step_down_0012_sql
    assert "DROP TABLE rotation_shifts;" in step_down_0012_sql
    assert "DROP TABLE rotation_slot_priorities;" in step_down_0012_sql
    assert "DROP TABLE rotation_slots;" in step_down_0012_sql
    assert "DROP TABLE rotation_teams;" in step_down_0012_sql
    assert "DROP TABLE rotations;" in step_down_0012_sql
    assert "DROP CONSTRAINT uq_parties_id_server_id_party_kind;" in step_down_0012_sql
    assert "DROP CONSTRAINT ck_parties_rotation_channel_required;" in step_down_0012_sql
    assert "DROP CONSTRAINT ck_parties_party_kind;" in step_down_0012_sql
    assert "ALTER TABLE parties DROP COLUMN party_kind;" in step_down_0012_sql
    assert downgrade_sql.index("DROP TABLE user_availability_override_windows;") < downgrade_sql.index(
        "DROP TABLE user_availability_overrides;"
    )
    assert downgrade_sql.index("DROP TABLE user_availability_overrides;") < downgrade_sql.index(
        "DROP TABLE user_availability_profiles;"
    )
    assert downgrade_sql.index("DROP TABLE user_availability_windows;") < downgrade_sql.index(
        "DROP TABLE user_availability_profiles;"
    )
    assert downgrade_sql.index("DROP TABLE user_availability_profiles;") < downgrade_sql.index(
        "DROP TABLE user_settings;"
    )

    step_down_0011_buf = io.StringIO()
    step_down_0011_cfg = _make_alembic_config(output_buffer=step_down_0011_buf)
    command.downgrade(step_down_0011_cfg, "0011_party_channel_id:0010_user_availability_paused", sql=True)
    step_down_0011_sql = step_down_0011_buf.getvalue()
    assert "DROP INDEX uq_parties_server_channel_id;" in step_down_0011_sql
    assert "DROP CONSTRAINT ck_parties_channel_id_positive;" in step_down_0011_sql
    assert "ALTER TABLE parties DROP COLUMN channel_id;" in step_down_0011_sql

    step_down_0010_buf = io.StringIO()
    step_down_0010_cfg = _make_alembic_config(output_buffer=step_down_0010_buf)
    command.downgrade(step_down_0010_cfg, "0010_user_availability_paused:0009_user_availability", sql=True)
    step_down_0010_sql = step_down_0010_buf.getvalue()
    assert "ALTER TABLE user_availability_profiles DROP COLUMN is_paused;" in step_down_0010_sql

    step_down_0009_buf = io.StringIO()
    step_down_0009_cfg = _make_alembic_config(output_buffer=step_down_0009_buf)
    command.downgrade(step_down_0009_cfg, "0009_user_availability:0008_user_chars_global_unique", sql=True)
    step_down_0009_sql = step_down_0009_buf.getvalue()
    assert "DROP INDEX uq_user_avail_override_windows_override_start;" in step_down_0009_sql
    assert "DROP TABLE user_availability_override_windows;" in step_down_0009_sql
    assert "DROP INDEX ix_user_avail_overrides_date;" in step_down_0009_sql
    assert "DROP TABLE user_availability_overrides;" in step_down_0009_sql
    assert "DROP INDEX uq_user_avail_windows_user_day_start;" in step_down_0009_sql
    assert "DROP TABLE user_availability_windows;" in step_down_0009_sql
    assert "DROP TABLE user_availability_profiles;" in step_down_0009_sql
    assert step_down_0009_sql.index("DROP TABLE user_availability_override_windows;") < step_down_0009_sql.index(
        "DROP TABLE user_availability_overrides;"
    )
    assert step_down_0009_sql.index("DROP TABLE user_availability_overrides;") < step_down_0009_sql.index(
        "DROP TABLE user_availability_profiles;"
    )
    assert step_down_0009_sql.index("DROP TABLE user_availability_windows;") < step_down_0009_sql.index(
        "DROP TABLE user_availability_profiles;"
    )

    step_down_0008_buf = io.StringIO()
    step_down_0008_cfg = _make_alembic_config(output_buffer=step_down_0008_buf)
    command.downgrade(step_down_0008_cfg, "0008_user_chars_global_unique:0007_classicrank_characters", sql=True)
    step_down_0008_sql = step_down_0008_buf.getvalue()
    assert "DROP CONSTRAINT uq_user_characters_normalized_name;" in step_down_0008_sql
    assert (
        "ADD CONSTRAINT uq_user_characters_user_id_normalized_name UNIQUE (user_id, normalized_name);"
        in step_down_0008_sql
    )

    step_down_0007_buf = io.StringIO()
    step_down_0007_cfg = _make_alembic_config(output_buffer=step_down_0007_buf)
    command.downgrade(step_down_0007_cfg, "0007_classicrank_characters:0006_user_characters", sql=True)
    step_down_0007_sql = step_down_0007_buf.getvalue()
    assert "DROP INDEX ix_classicrank_characters_world_fetched_at;" in step_down_0007_sql
    assert "DROP TABLE classicrank_characters;" in step_down_0007_sql

    step_down_0006_buf = io.StringIO()
    step_down_0006_cfg = _make_alembic_config(output_buffer=step_down_0006_buf)
    command.downgrade(step_down_0006_cfg, "0006_user_characters:0005_user_settings", sql=True)
    step_down_0006_sql = step_down_0006_buf.getvalue()
    assert "DROP INDEX ix_user_characters_user_created_at;" in step_down_0006_sql
    assert "DROP TABLE user_characters;" in step_down_0006_sql

    step_down_0005_buf = io.StringIO()
    step_down_0005_cfg = _make_alembic_config(output_buffer=step_down_0005_buf)
    command.downgrade(step_down_0005_cfg, "0005_user_settings:0004_usage_metrics", sql=True)
    step_down_0005_sql = step_down_0005_buf.getvalue()
    assert "DROP TABLE user_settings;" in step_down_0005_sql

    step_down_0004_buf = io.StringIO()
    step_down_0004_cfg = _make_alembic_config(output_buffer=step_down_0004_buf)
    command.downgrade(step_down_0004_cfg, "0004_usage_metrics:0003_fame_message_reply_id", sql=True)
    step_down_0004_sql = step_down_0004_buf.getvalue()
    assert "DROP TABLE usage_daily_snapshots;" in step_down_0004_sql
    assert "DROP TABLE usage_daily_actors;" in step_down_0004_sql
    assert "DROP TABLE usage_daily_counters;" in step_down_0004_sql

    step_down_buf = io.StringIO()
    step_down_cfg = _make_alembic_config(output_buffer=step_down_buf)
    command.downgrade(step_down_cfg, "0003_fame_message_reply_id:0002_fame_reply_messages", sql=True)
    step_down_sql = step_down_buf.getvalue()
    assert "DROP CONSTRAINT ck_fame_messages_reply_message_id_positive;" in step_down_sql
    assert "DROP COLUMN reply_message_id;" in step_down_sql

    step_down_0002_buf = io.StringIO()
    step_down_0002_cfg = _make_alembic_config(output_buffer=step_down_0002_buf)
    command.downgrade(step_down_0002_cfg, "0002_fame_reply_messages:0001_initial_schema", sql=True)
    step_down_0002_sql = step_down_0002_buf.getvalue()
    assert "DROP TABLE fame_message_targets;" in step_down_0002_sql
    assert "DROP TABLE fame_messages;" in step_down_0002_sql
    assert "CREATE TABLE fame_cards (" in step_down_0002_sql
    assert "CREATE TABLE fame_card_targets (" in step_down_0002_sql
    assert "ck_fame_transactions_source" not in step_down_0002_sql


def test_migration_report_helpers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.delenv(MIGRATION_REPORT_FILE_ENV_VAR, raising=False)
    assert get_migration_report_path() is None

    monkeypatch.setenv(MIGRATION_REPORT_FILE_ENV_VAR, "   ")
    assert get_migration_report_path() is None

    target_path = tmp_path / "nested" / "report.json"
    monkeypatch.setenv(MIGRATION_REPORT_FILE_ENV_VAR, f"  {target_path}  ")
    assert get_migration_report_path() == target_path

    applied = build_migration_report(
        before_heads=["0010_user_availability_paused"],
        applied_revisions=["0011_party_channel_id"],
        after_heads=["0011_party_channel_id"],
    )
    assert applied == {
        "status": "applied",
        "before_heads": ["0010_user_availability_paused"],
        "applied_revisions": ["0011_party_channel_id"],
        "after_heads": ["0011_party_channel_id"],
    }

    wrote = write_migration_report(
        path=target_path,
        before_heads=["0011_party_channel_id"],
        applied_revisions=[],
        after_heads=["0011_party_channel_id"],
    )
    assert wrote is True
    assert json.loads(target_path.read_text(encoding="utf-8")) == {
        "status": "up_to_date",
        "before_heads": ["0011_party_channel_id"],
        "applied_revisions": [],
        "after_heads": ["0011_party_channel_id"],
    }

    # Unwritable path (parent is an existing file) warns and returns False instead of raising.
    blocking_file = tmp_path / "not_a_dir"
    blocking_file.write_text("x", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="grouchibot.data.migrations"):
        failed_write = write_migration_report(
            path=blocking_file / "report.json",
            before_heads=[],
            applied_revisions=["0001_init"],
            after_heads=["0001_init"],
        )
    assert failed_write is False
    assert "Could not write Alembic migration report" in caplog.text


def test_env_online_writes_migration_report_on_success_and_skips_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    import data.migrations.config as migration_config

    versions_dir = tmp_path / "versions"
    versions_dir.mkdir()
    (versions_dir / "0001_init.py").write_text(
        'revision = "0001_init"\n'
        "down_revision = None\n"
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.create_table("sample", sa.Column("id", sa.Integer, primary_key=True))\n'
        "def downgrade():\n"
        '    op.drop_table("sample")\n',
        encoding="utf-8",
    )
    (versions_dir / "0002_add_name.py").write_text(
        "import os\n"
        'revision = "0002_add_name"\n'
        'down_revision = "0001_init"\n'
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    if os.environ.get("TEST_MIGRATION_FAIL") == "1":\n'
        '        raise RuntimeError("migration failed")\n'
        '    op.add_column("sample", sa.Column("name", sa.String(32)))\n'
        "def downgrade():\n"
        '    op.drop_column("sample", "name")\n',
        encoding="utf-8",
    )

    sqlite_url = make_url(f"sqlite:///{tmp_path / 'test.db'}")
    report_path = tmp_path / "migration_report.json"

    monkeypatch.setattr(migration_config, "resolve_migration_database_url", lambda **_kwargs: sqlite_url)
    monkeypatch.setattr(migration_config, "build_migration_connect_args", lambda _url: {})

    def _make_cfg() -> Config:
        cfg = _make_alembic_config()
        cfg.set_main_option("version_locations", str(versions_dir))
        return cfg

    # Unset report env var writes nothing.
    monkeypatch.delenv(MIGRATION_REPORT_FILE_ENV_VAR, raising=False)
    monkeypatch.delenv("TEST_MIGRATION_FAIL", raising=False)
    command.upgrade(_make_cfg(), "0001_init")
    assert not report_path.exists()

    # Failing upgrade rolls back and must not write a report.
    monkeypatch.setenv(MIGRATION_REPORT_FILE_ENV_VAR, str(report_path))
    monkeypatch.setenv("TEST_MIGRATION_FAIL", "1")
    with pytest.raises(RuntimeError, match="migration failed"):
        command.upgrade(_make_cfg(), "head")
    assert not report_path.exists()

    # Successful upgrade records applied revision and before/after heads.
    monkeypatch.setenv("TEST_MIGRATION_FAIL", "0")
    command.upgrade(_make_cfg(), "head")
    assert json.loads(report_path.read_text(encoding="utf-8")) == {
        "status": "applied",
        "before_heads": ["0001_init"],
        "applied_revisions": ["0002_add_name"],
        "after_heads": ["0002_add_name"],
    }

    # Re-running at head records up_to_date with empty applied_revisions.
    command.upgrade(_make_cfg(), "head")
    assert json.loads(report_path.read_text(encoding="utf-8")) == {
        "status": "up_to_date",
        "before_heads": ["0002_add_name"],
        "applied_revisions": [],
        "after_heads": ["0002_add_name"],
    }

    # Unexpected report emission error after commit logs a warning without failing the upgrade.
    def _raise_report_error(**_kwargs: object) -> bool:
        raise RuntimeError("disk telemetry error")

    monkeypatch.setattr(migration_config, "write_migration_report", _raise_report_error)
    with caplog.at_level(logging.WARNING, logger="grouchibot.data.migrations"):
        command.upgrade(_make_cfg(), "head")
    assert "Could not emit Alembic migration report" in caplog.text


def test_env_online_and_rotation_migration_reject_postgresql_below_15(monkeypatch: pytest.MonkeyPatch):
    import data.migrations.config as migration_config

    pg_url = make_url("postgresql+psycopg://user:pw@localhost:5432/grouchibot")
    monkeypatch.setattr(migration_config, "resolve_migration_database_url", lambda **_kwargs: pg_url)
    monkeypatch.setattr(migration_config, "build_migration_connect_args", lambda _url: {})

    disposed = False

    class FakeOlderPgConnectable:
        @contextmanager
        def connect(self):
            yield SimpleNamespace(dialect=SimpleNamespace(name="postgresql", server_version_info=(14, 12)))

        def dispose(self) -> None:
            nonlocal disposed
            disposed = True

    monkeypatch.setattr(sa, "create_engine", lambda *_args, **_kwargs: FakeOlderPgConnectable())
    with pytest.raises(UnsupportedPostgreSQLVersionError, match="PostgreSQL 15 or newer is required"):
        command.upgrade(_make_alembic_config(), "head")
    assert disposed is True

    # Also verify migration 0012 enforces PostgreSQL 15+ before executing any DDL if invoked directly.
    rev_0012 = importlib.import_module("data.migrations.versions.20261214_0012_add_rotation_system")
    execute_mock = MagicMock()
    monkeypatch.setattr(rev_0012.context, "is_offline_mode", lambda: False)
    monkeypatch.setattr(
        rev_0012.op,
        "get_bind",
        lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql", server_version_info=(14, 12))),
    )
    monkeypatch.setattr(rev_0012.op, "execute", execute_mock)

    with pytest.raises(UnsupportedPostgreSQLVersionError, match="PostgreSQL 15 or newer is required"):
        rev_0012.upgrade()
    execute_mock.assert_not_called()

    # PostgreSQL 15+ passes the migration version guard and proceeds to DDL execution.
    monkeypatch.setattr(
        rev_0012.op,
        "get_bind",
        lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql", server_version_info=(18, 1))),
    )
    monkeypatch.setattr(rev_0012.op, "f", lambda name: name)
    monkeypatch.setattr(rev_0012.op, "add_column", MagicMock())
    monkeypatch.setattr(rev_0012.op, "create_check_constraint", MagicMock())
    monkeypatch.setattr(rev_0012.op, "create_unique_constraint", MagicMock())
    monkeypatch.setattr(rev_0012.op, "create_table", MagicMock())
    monkeypatch.setattr(rev_0012.op, "create_index", MagicMock())
    rev_0012.upgrade()
    execute_mock.assert_called_once_with("CREATE EXTENSION IF NOT EXISTS btree_gist")

    # Also verify migration 0017 enforces PostgreSQL 15+ before executing any DDL if invoked directly.
    rev_0017 = importlib.import_module("data.migrations.versions.20261229_0017_rotation_v2_cutover")
    execute_0017 = MagicMock()
    monkeypatch.setattr(rev_0017.context, "is_offline_mode", lambda: False)
    monkeypatch.setattr(
        rev_0017.op,
        "get_bind",
        lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql", server_version_info=(14, 12))),
    )
    monkeypatch.setattr(rev_0017.op, "execute", execute_0017)
    with pytest.raises(UnsupportedPostgreSQLVersionError, match="PostgreSQL 15 or newer is required"):
        rev_0017.upgrade()
    execute_0017.assert_not_called()
