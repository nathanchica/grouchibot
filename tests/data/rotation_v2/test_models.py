"""PostgreSQL DDL and ORM invariant tests for rotation v2 models registered on `Base`."""

import ast
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import DateTime, create_mock_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

import data.rotation_v2.models as v2_models
from data.client import UnsupportedPostgreSQLVersionError
from data.common.models import Base, UTCDateTime
from data.rotation_v2.constants import (
    ROTATION_ALIAS_MAX_LENGTH,
    ROTATION_ALIAS_PATTERN,
    ROTATION_DESCRIPTION_MAX_LENGTH,
    ROTATION_NAME_MAX_LENGTH,
    ROTATION_SLOT_NAME_MAX_LENGTH,
    ROTATION_TEAM_NAME_MAX_LENGTH,
)

EXPECTED_V2_TABLES: frozenset[str] = frozenset(
    {
        "rotations",
        "rotation_leaders",
        "rotation_members",
        "rotation_teams",
        "rotation_slots",
        "rotation_slot_priorities",
        "rotation_blocks",
        "rotation_checkins",
        "rotation_fill_requests",
        "rotation_opt_outs",
        "rotation_playtime_sessions",
        "rotation_playtime_totals",
    }
)

FORBIDDEN_IMPORT_ROOTS: frozenset[str] = frozenset(
    {
        "bot",
        "cogs",
        "command_docs",
        "core",
        "discord",
        "handlers",
        "services",
        "views",
    }
)


def _compile_table_ddl(table_name: str) -> str:
    table = Base.metadata.tables[table_name]
    return str(CreateTable(table).compile(dialect=postgresql.dialect()))


def _compile_index_ddls(table_name: str) -> dict[str, str]:
    table = Base.metadata.tables[table_name]
    dialect = postgresql.dialect()
    return {idx.name: str(CreateIndex(idx).compile(dialect=dialect)) for idx in table.indexes if idx.name is not None}


def test_rotation_v2_models_are_registered_on_app_metadata():
    assert set(Base.metadata.tables.keys()) >= EXPECTED_V2_TABLES
    assert "rotation_shifts" not in Base.metadata.tables


def test_all_v2_models_compile_and_fit_postgres_identifier_limits():
    configure_mappers()
    dialect = postgresql.dialect()

    for table_name in sorted(EXPECTED_V2_TABLES):
        table = Base.metadata.tables[table_name]
        assert len(table.name.encode("utf-8")) <= 63, f"Table {table.name!r} exceeds 63 bytes"
        for column in table.columns:
            assert len(column.name.encode("utf-8")) <= 63, f"Column {table.name}.{column.name} exceeds 63 bytes"
        for constraint in table.constraints:
            if isinstance(constraint.name, str):
                assert len(constraint.name.encode("utf-8")) <= 63, (
                    f"Constraint {constraint.name!r} on {table.name} exceeds 63 bytes"
                )
                assert not constraint.name.startswith(f"ck_{table.name}_ck_"), constraint.name
        for idx in table.indexes:
            if idx.name is not None:
                assert len(idx.name.encode("utf-8")) <= 63, f"Index {idx.name!r} on {table.name} exceeds 63 bytes"
        table_sql = str(CreateTable(table).compile(dialect=dialect))
        assert f"CREATE TABLE {table.name}" in table_sql
        for idx in table.indexes:
            index_sql = str(CreateIndex(idx).compile(dialect=dialect))
            assert f"INDEX {idx.name}" in index_sql


def test_v2_metadata_create_all_enforces_postgresql_15():
    executed_ddl: list[str] = []

    def _capture_ddl(sql, *_multiparams, **_params) -> None:
        executed_ddl.append(str(sql.compile(dialect=postgresql.dialect())))

    old_pg = create_mock_engine("postgresql+psycopg://", _capture_ddl)
    old_pg.dialect.server_version_info = (14, 15)
    with pytest.raises(UnsupportedPostgreSQLVersionError, match="PostgreSQL 15 or newer is required"):
        Base.metadata.create_all(old_pg, checkfirst=False)
    assert executed_ddl == []

    pg15 = create_mock_engine("postgresql+psycopg://", _capture_ddl)
    pg15.dialect.server_version_info = (15, 0)
    Base.metadata.create_all(pg15, checkfirst=False)
    assert any("CREATE TABLE rotation_playtime_sessions" in ddl for ddl in executed_ddl)


def test_v2_core_tables_postgres_ddl():
    rotations_sql = _compile_table_ddl("rotations")
    assert "parties" not in rotations_sql
    assert f"name VARCHAR({ROTATION_NAME_MAX_LENGTH}) NOT NULL" in rotations_sql
    assert f'alias VARCHAR({ROTATION_ALIAS_MAX_LENGTH}) COLLATE "C" NOT NULL' in rotations_sql
    assert f"description VARCHAR({ROTATION_DESCRIPTION_MAX_LENGTH})" in rotations_sql
    assert f"alias ~ '{ROTATION_ALIAS_PATTERN}'" in rotations_sql
    assert "CONSTRAINT uq_rotations_id_server_id UNIQUE (id, server_id)" in rotations_sql
    assert "CONSTRAINT uq_rotations_server_id_alias UNIQUE (server_id, alias)" in rotations_sql
    assert "CONSTRAINT uq_rotations_server_id_channel_id UNIQUE (server_id, channel_id)" in rotations_sql
    assert "CONSTRAINT ck_rotations_horizon_status CHECK" in rotations_sql
    assert "CONSTRAINT ck_rotations_running_started_at CHECK" in rotations_sql
    assert "CONSTRAINT ck_rotations_horizon_after_started CHECK" in rotations_sql
    assert "CONSTRAINT ck_rotations_horizon_30m_grid CHECK" in rotations_sql
    rot_indexes = _compile_index_ddls("rotations")
    assert "uq_rotations_server_role_id" in rot_indexes
    assert "ix_rotations_running_horizon" in rot_indexes

    teams_sql = _compile_table_ddl("rotation_teams")
    assert f"name VARCHAR({ROTATION_TEAM_NAME_MAX_LENGTH}) NOT NULL" in teams_sql
    assert "sort_order BIGINT GENERATED ALWAYS AS IDENTITY" in teams_sql

    slots_sql = _compile_table_ddl("rotation_slots")
    assert f"name VARCHAR({ROTATION_SLOT_NAME_MAX_LENGTH}) NOT NULL" in slots_sql
    assert "seeded_block_count SMALLINT" in slots_sql
    assert "seeded_block_count >= 1" in slots_sql
    assert "seeded_block_count <=" not in slots_sql
    slot_indexes = _compile_index_ddls("rotation_slots")
    assert "uq_rotation_slots_rotation_seeded_user" in slot_indexes

    priorities_sql = _compile_table_ddl("rotation_slot_priorities")
    assert "fk_rotation_slot_priorities_rotation_slot" in priorities_sql
    assert "fk_rotation_slot_priorities_rotation_member" in priorities_sql
    assert "REFERENCES rotation_members (rotation_id, user_id) ON DELETE CASCADE" in priorities_sql


def test_v2_blocks_checkins_fills_opt_outs_and_playtime_ddl():
    blocks_sql = _compile_table_ddl("rotation_blocks")
    assert "EXCLUDE" not in blocks_sql
    assert "DEFERRABLE" not in blocks_sql
    assert "CONSTRAINT pk_rotation_blocks PRIMARY KEY (slot_id, block_start_utc)" in blocks_sql
    assert "CONSTRAINT uq_rotation_blocks_server_user_block UNIQUE (server_id, user_id, block_start_utc)" in blocks_sql
    assert "starts_new_stint BOOLEAN DEFAULT false NOT NULL" in blocks_sql
    assert "claim_seed_confirmed" not in blocks_sql
    assert "source NOT IN ('claim', 'seed') OR state != 'unconfirmed'" not in blocks_sql
    assert "source IN ('auto', 'manual', 'claim', 'seed')" in blocks_sql
    assert "state IN ('unconfirmed', 'confirmed', 'needs_cover')" in blocks_sql
    block_indexes = _compile_index_ddls("rotation_blocks")
    assert set(block_indexes.keys()) == {
        "ix_rotation_blocks_rotation_start",
        "ix_rotation_blocks_user_start",
        "ix_rotation_blocks_unconfirmed_start",
        "ix_rotation_blocks_start",
    }
    assert "ix_rotation_blocks_rotation_user_start" not in block_indexes
    assert "ix_rotation_blocks_needs_cover_start" not in block_indexes

    checkins_sql = _compile_table_ddl("rotation_checkins")
    assert "CONSTRAINT ck_rotation_checkins_shift_window_valid CHECK (shift_end_utc > shift_start_utc)" in checkins_sql
    assert "interval '" not in checkins_sql
    assert (
        "CONSTRAINT ck_rotation_checkins_deadline_window_valid "
        "CHECK (deadline_at >= pinged_at AND deadline_at <= shift_start_utc)"
    ) in checkins_sql
    assert "CONSTRAINT ck_rotation_checkins_resolved_status_valid CHECK" in checkins_sql
    checkin_indexes = _compile_index_ddls("rotation_checkins")
    assert "uq_rotation_checkins_active_slot_start" in checkin_indexes
    assert "ix_rotation_checkins_pinged_deadline" in checkin_indexes

    fills_sql = _compile_table_ddl("rotation_fill_requests")
    assert "current_target_block_utc TIMESTAMP WITH TIME ZONE NOT NULL" in fills_sql
    assert "pinged_user_ids BIGINT[] DEFAULT '{}' NOT NULL" in fills_sql
    assert "CONSTRAINT ck_rotation_fill_requests_current_target_in_gap CHECK" in fills_sql
    assert "CONSTRAINT ck_rotation_fill_requests_holder_only_for_cover CHECK" in fills_sql
    assert "CONSTRAINT ck_rotation_fill_requests_closed_no_next_ping CHECK" in fills_sql
    assert (
        "CONSTRAINT excl_rotation_fill_requests_active_slot_gap EXCLUDE USING gist "
        "(slot_id WITH =, tstzrange(gap_start_utc, gap_end_utc, '[)') WITH &&) "
        "WHERE (status = 'active')"
    ) in fills_sql
    assert "'restricted'" in fills_sql
    fill_indexes = _compile_index_ddls("rotation_fill_requests")
    assert "uq_rotation_fill_requests_active_slot_gap" not in fill_indexes
    assert "uq_rotation_fill_requests_active_slot_holder" in fill_indexes
    assert "ix_rotation_fill_requests_next_ping" in fill_indexes
    assert "ix_rotation_fill_requests_active_target_block" in fill_indexes

    opt_outs_sql = _compile_table_ddl("rotation_opt_outs")
    assert "CONSTRAINT pk_rotation_opt_outs PRIMARY KEY (rotation_id, user_id, block_start_utc)" in opt_outs_sql
    assert "CONSTRAINT ck_rotation_opt_outs_block_start_30m_grid CHECK" in opt_outs_sql

    sessions_sql = _compile_table_ddl("rotation_playtime_sessions")
    assert "ON DELETE SET NULL (slot_id)" in sessions_sql
    assert "CONSTRAINT ck_rotation_playtime_sessions_ended_after_start CHECK" in sessions_sql
    assert "CONSTRAINT ck_rotation_playtime_sessions_end_reason_consistency CHECK" in sessions_sql
    assert "CONSTRAINT ck_rotation_playtime_sessions_active_session_has_slot CHECK" in sessions_sql
    session_indexes = _compile_index_ddls("rotation_playtime_sessions")
    assert "uq_rotation_playtime_sessions_active_slot" in session_indexes
    assert "uq_rotation_playtime_sessions_active_server_user" in session_indexes
    assert "ix_rotation_playtime_sessions_ended_closed" in session_indexes

    totals_sql = _compile_table_ddl("rotation_playtime_totals")
    assert "CONSTRAINT pk_rotation_playtime_totals PRIMARY KEY (rotation_id, user_id)" in totals_sql
    assert "CONSTRAINT ck_rotation_playtime_totals_total_seconds_nonnegative CHECK (total_seconds >= 0)" in totals_sql
    total_indexes = _compile_index_ddls("rotation_playtime_totals")
    assert "total_seconds DESC" in total_indexes["ix_rot_playtime_totals_rot_seconds"]


def test_v2_relationships_use_lazy_raise_and_datetimes_use_utc():
    configure_mappers()
    assert isinstance(Base.type_annotation_map[datetime], UTCDateTime)

    v2_model_names = {
        "Rotation",
        "RotationLeader",
        "RotationMember",
        "RotationTeam",
        "RotationSlot",
        "RotationSlotPriority",
        "RotationBlock",
        "RotationCheckin",
        "RotationFillRequest",
        "RotationOptOut",
        "RotationPlaytimeSession",
        "RotationPlaytimeTotal",
    }
    relationships = [
        (mapper.class_.__name__, rel.key, rel.lazy)
        for mapper in Base.registry.mappers
        if mapper.class_.__name__ in v2_model_names
        for rel in mapper.relationships
    ]
    assert len(relationships) == 10
    for model_name, rel_key, lazy_mode in relationships:
        assert lazy_mode == "raise", f"{model_name}.{rel_key} must use lazy='raise'"

    for table_name in sorted(EXPECTED_V2_TABLES):
        table = Base.metadata.tables[table_name]
        for column in table.columns:
            if isinstance(column.type, DateTime | UTCDateTime):
                assert isinstance(column.type, UTCDateTime), f"{table.name}.{column.name} must use UTCDateTime"

    assert repr(v2_models.Rotation()).endswith("(transient)>")


def test_rotation_v2_package_respects_layer_encapsulation():
    package_root = Path(__file__).resolve().parents[3] / "data" / "rotation_v2"
    py_files = sorted(package_root.rglob("*.py"))
    assert {
        "__init__.py",
        "constants.py",
        "errors.py",
        "grid.py",
        "models.py",
        "protocols.py",
        "types.py",
        "validators.py",
    } <= {py_file.name for py_file in py_files}

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", maxsplit=1)[0]
                    assert root not in FORBIDDEN_IMPORT_ROOTS, f"{py_file} imports {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                root = node.module.split(".", maxsplit=1)[0]
                assert root not in FORBIDDEN_IMPORT_ROOTS, f"{py_file} imports {node.module!r}"
