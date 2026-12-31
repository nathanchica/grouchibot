"""Global SQLAlchemy ORM, PostgreSQL DDL invariant, and data-layer boundary tests."""

import ast
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import DateTime, create_mock_engine, insert, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateIndex, CreateTable

import data.models as data_models
from data.availability.constants import AvailabilityOverrideMode
from data.availability.models import (
    UserAvailabilityOverride,
    UserAvailabilityOverrideWindow,
    UserAvailabilityProfile,
    UserAvailabilityWindow,
)
from data.classicrank.models import (
    ClassicRankCharacterRecord,
    ClassicRankGuildRecord,
    ClassicRankGuildRosterMemberRecord,
)
from data.client import UnsupportedPostgreSQLVersionError
from data.common.models import Base, UTCDateTime, ensure_utc_datetime
from data.fame.constants import MENTION_COMMAND_FAME_SOURCES, FameSource
from data.fame.models import FameMessage, FameMessageTarget
from data.guild_roster_watch.models import (
    ServerGuildRosterWatchConfig,
    ServerGuildRosterWatchGuild,
)
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.server_config.constants import (
    DEFAULT_EMBED_COLOR,
    EMBED_COLOR_VALUES,
    EmbedColor,
    ServerConfigRoleType,
)
from data.server_config.models import ServerConfig, ServerConfigRole
from data.timeout.models import UserTimeout

DATA_ROOT: Path = Path(__file__).resolve().parents[2] / "data"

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


def _discover_domain_model_classes() -> dict[str, set[str]]:
    """Return a map of `data.<domain>...models` module paths to their table-defining ORM class names."""
    discovered: dict[str, set[str]] = {}
    for model_file in sorted(DATA_ROOT.rglob("models.py")):
        rel_parts = model_file.relative_to(DATA_ROOT).parts
        # Skip the top-level registry (data/models.py) and shared base module (data/common/models.py).
        if len(rel_parts) == 1 or rel_parts[0] == "common":
            continue
        tree = ast.parse(model_file.read_text(encoding="utf-8"), filename=str(model_file))
        table_classes: set[str] = set()
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            # A class defines a SQLAlchemy table when its body assigns `__tablename__`.
            defines_table = any(
                (
                    isinstance(stmt, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "__tablename__" for target in stmt.targets)
                )
                or (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and stmt.target.id == "__tablename__"
                )
                for stmt in node.body
            )
            if defines_table:
                table_classes.add(node.name)
        if table_classes:
            module_path = ".".join(("data", *rel_parts[:-1], "models"))
            discovered[module_path] = table_classes
    return discovered


def test_all_domain_models_registered_and_compile_to_postgres_ddl():
    # Parse data/models.py statically so registration checks do not depend on pytest import order.
    registry_file = DATA_ROOT / "models.py"
    registry_tree = ast.parse(registry_file.read_text(encoding="utf-8"), filename=str(registry_file))
    imported_by_module: dict[str, set[str]] = {}
    for node in registry_tree.body:
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            imported_by_module.setdefault(node.module, set()).update(alias.name for alias in node.names)

    domain_models = _discover_domain_model_classes()
    assert domain_models
    exported_names = set(data_models.__all__)

    for module_name, class_names in domain_models.items():
        missing_imports = class_names - imported_by_module.get(module_name, set())
        assert not missing_imports, f"data/models.py must import {sorted(missing_imports)} from {module_name}"
        missing_exports = class_names - exported_names
        assert not missing_exports, f"data/models.py __all__ is missing {sorted(missing_exports)}"

    # Configure mappers and verify every table, column, constraint, and index compiles cleanly for PostgreSQL.
    configure_mappers()
    assert data_models.Base is Base
    assert len(Base.metadata.tables) > 0

    dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        # PostgreSQL silently truncates identifiers longer than 63 UTF-8 bytes.
        assert len(table.name.encode("utf-8")) <= 63, f"Table name {table.name!r} exceeds 63 bytes"
        for column in table.columns:
            assert len(column.name.encode("utf-8")) <= 63, f"Column {table.name}.{column.name} exceeds 63 bytes"
        for constraint in table.constraints:
            if isinstance(constraint.name, str):
                assert len(constraint.name.encode("utf-8")) <= 63, (
                    f"Constraint {constraint.name!r} on {table.name} exceeds 63 bytes"
                )
                # Catch double-prefixed constraint names caused by naming_convention + explicit prefix.
                for prefix in ("ck_", "uq_", "fk_"):
                    assert not constraint.name.startswith(f"{prefix}{table.name}_{prefix}"), constraint.name
        for idx in table.indexes:
            if isinstance(idx.name, str):
                assert len(idx.name.encode("utf-8")) <= 63, f"Index {idx.name!r} on {table.name} exceeds 63 bytes"

        table_sql = str(CreateTable(table).compile(dialect=dialect))
        assert f"CREATE TABLE {table.name}" in table_sql
        for idx in table.indexes:
            index_sql = str(CreateIndex(idx).compile(dialect=dialect))
            assert f"INDEX {idx.name}" in index_sql


def test_metadata_create_all_enforces_minimum_postgresql_version():
    executed_ddl: list[str] = []

    def _capture_ddl(sql, *_multiparams, **_params) -> None:
        executed_ddl.append(str(sql.compile(dialect=postgresql.dialect())))

    # Versions below PostgreSQL 15 must fail before emitting any DDL statements.
    old_pg_engine = create_mock_engine("postgresql+psycopg://", _capture_ddl)
    old_pg_engine.dialect.server_version_info = (14, 12)
    with pytest.raises(UnsupportedPostgreSQLVersionError, match="PostgreSQL 15 or newer is required"):
        Base.metadata.create_all(old_pg_engine, checkfirst=False)
    assert executed_ddl == []

    # PostgreSQL 15+ should proceed and emit table DDL.
    pg15_engine = create_mock_engine("postgresql+psycopg://", _capture_ddl)
    pg15_engine.dialect.server_version_info = (15, 0)
    Base.metadata.create_all(pg15_engine, checkfirst=False)
    assert any("CREATE TABLE rotation_fill_requests" in ddl for ddl in executed_ddl)


def test_all_relationships_use_lazy_raise():
    configure_mappers()
    relationships = [
        (mapper.class_.__name__, rel.key, rel.lazy) for mapper in Base.registry.mappers for rel in mapper.relationships
    ]
    assert len(relationships) > 0
    for model_name, rel_key, lazy_mode in relationships:
        assert lazy_mode == "raise", f"{model_name}.{rel_key} must use lazy='raise', got {lazy_mode!r}"


def test_all_datetime_columns_use_utc_normalization():
    configure_mappers()
    assert isinstance(Base.type_annotation_map[datetime], UTCDateTime)

    # Every DateTime column across all registered tables must use UTCDateTime.
    datetime_column_count = 0
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, DateTime | UTCDateTime):
                datetime_column_count += 1
                assert isinstance(column.type, UTCDateTime), (
                    f"{table.name}.{column.name} must use UTCDateTime, got {type(column.type).__name__}"
                )
    assert datetime_column_count > 0

    # Verify bind and result processors normalize naive and offset-aware timestamps to UTC.
    dialect = postgresql.dialect()
    utc_type = UTCDateTime()
    bind_proc = utc_type.bind_processor(dialect)
    result_proc = utc_type.result_processor(dialect, None)
    assert bind_proc is not None
    assert result_proc is not None

    naive_dt = datetime(2026, 12, 7, 12, 30, 0)
    pst_dt = datetime(2026, 12, 7, 4, 30, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected_utc = datetime(2026, 12, 7, 12, 30, 0, tzinfo=UTC)

    assert ensure_utc_datetime(naive_dt) == expected_utc
    assert bind_proc(naive_dt) == expected_utc
    assert bind_proc(pst_dt) == expected_utc
    assert bind_proc(expected_utc) == expected_utc
    assert bind_proc(None) is None

    assert result_proc(pst_dt) == expected_utc
    assert result_proc(naive_dt) == expected_utc
    assert result_proc(None) is None

    bad_bind_values: tuple[Any, ...] = (
        date(2026, 12, 7),
        time(12, 0),
        timedelta(minutes=5),
        "2026-12-07T12:00:00Z",
    )
    for bad_bind in bad_bind_values:
        with pytest.raises(TypeError, match="Expected datetime or None"):
            bind_proc(bad_bind)

    # Verify Core insert and query predicate compilation also run bind-time UTC normalization.
    insert_stmt = insert(UserTimeout).values(
        server_id=111,
        user_id=333,
        moderator_id=222,
        expires_at=naive_dt,
    )
    compiled_insert = insert_stmt.compile(dialect=dialect)
    expires_param = compiled_insert.params["expires_at"]
    expires_bind_proc = UserTimeout.expires_at.type.bind_processor(dialect)
    assert expires_bind_proc is not None
    expires_bound = expires_bind_proc(expires_param)
    assert expires_bound == expected_utc
    assert expires_bound is not None
    assert expires_bound.tzinfo == UTC

    literal_query = (
        select(UserTimeout)
        .where(UserTimeout.expires_at > pst_dt)
        .compile(
            dialect=dialect,
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "2026-12-07 12:30:00+00:00" in str(literal_query)


def test_all_jsonb_columns_bind_none_as_sql_null():
    configure_mappers()
    psycopg_dialect = postgresql.psycopg.dialect()

    # Python None should bind as SQL NULL instead of JSON 'null' across every JSONB column.
    jsonb_column_count = 0
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, JSONB):
                jsonb_column_count += 1
                assert column.type.none_as_null is True, f"{table.name}.{column.name} must set none_as_null=True"
                dialect_type = psycopg_dialect.type_descriptor(column.type)
                bind_proc = dialect_type.bind_processor(psycopg_dialect)
                assert bind_proc is not None
                assert bind_proc(None) is None
    assert jsonb_column_count > 0


def test_orm_model_properties_and_conversions():
    curr_time = datetime.now(UTC)
    party_id = uuid4()

    config = ServerConfig(
        server_id=111,
        embed_color=DEFAULT_EMBED_COLOR,
        roles=[
            ServerConfigRole(server_id=111, role_id=10, role_type=ServerConfigRoleType.ADMIN),
            ServerConfigRole(server_id=111, role_id=20, role_type=ServerConfigRoleType.BLOCKED),
            ServerConfigRole(server_id=111, role_id=30, role_type=ServerConfigRoleType.ADMIN),
        ],
    )
    assert config.admin_role_ids == [10, 30]
    assert config.blocked_role_ids == [20]
    # Verify Base.__repr__ handles single-column, composite, and unset primary keys.
    assert repr(config) == "<ServerConfig server_id=111>"
    assert repr(config.roles[0]) == "<ServerConfigRole server_id=111, role_id=10>"
    transient_party = Party(
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
    )
    assert repr(transient_party) == "<Party (transient)>"

    party = Party(
        id=party_id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PRIVATE,
        created_by=222,
        leaders=[
            PartyLeader(party_id=party_id, user_id=222, promoted_at=curr_time),
            PartyLeader(party_id=party_id, user_id=333, promoted_at=curr_time + timedelta(seconds=5)),
        ],
        members=[
            PartyMember(
                party_id=party_id,
                user_id=222,
                membership_type=PartyMembershipType.PERMANENT,
                joined_at=curr_time,
            ),
        ],
    )
    assert party.leader_ids == [222, 333]

    # display_target_ids must exclude the actor who triggered the fame message.
    fame_message = FameMessage(
        message_id=999,
        server_id=111,
        channel_id=555,
        actor_id=222,
        reply_message_id=1000,
        reaction_emoji="👍",
        emoji_display="👍",
        join_count=0,
        created_at=curr_time,
        targets=[
            FameMessageTarget(message_id=999, target_id=222),
            FameMessageTarget(message_id=999, target_id=333),
            FameMessageTarget(message_id=999, target_id=444),
        ],
    )
    assert fame_message.target_ids == [222, 333, 444]
    assert fame_message.display_target_ids == [333, 444]

    avail_window = UserAvailabilityWindow(
        id=11,
        user_id=222,
        day_of_week=0,
        start_minute=1080,
        end_minute=1380,
    )
    assert avail_window.duration_minutes == 300
    assert avail_window.to_window().duration_minutes == 300

    overnight_override_win = UserAvailabilityOverrideWindow(
        id=31,
        override_id=21,
        start_minute=1260,
        end_minute=1560,
    )
    same_day_override_win = UserAvailabilityOverrideWindow(
        id=32,
        override_id=22,
        start_minute=600,
        end_minute=1440,
    )
    assert overnight_override_win.duration_minutes == 300
    assert overnight_override_win.spills_overnight is True
    assert overnight_override_win.to_window().spills_overnight is True
    assert same_day_override_win.spills_overnight is False

    avail_override = UserAvailabilityOverride(
        id=21,
        user_id=222,
        override_date=date(2026, 12, 19),
        override_mode=AvailabilityOverrideMode.ADD,
        windows=[overnight_override_win],
    )
    day_off_override = UserAvailabilityOverride(
        id=22,
        user_id=222,
        override_date=date(2026, 12, 24),
        override_mode=AvailabilityOverrideMode.REPLACE,
        windows=[],
    )
    assert avail_override.is_day_off is False
    assert avail_override.to_override().windows[0].end_minute == 1560
    assert day_off_override.is_day_off is True
    assert day_off_override.to_override().is_day_off is True

    avail_profile = UserAvailabilityProfile(
        user_id=222,
        created_at=curr_time,
        updated_at=curr_time,
        windows=[avail_window],
        overrides=[avail_override, day_off_override],
    )
    avail_snapshot = avail_profile.to_snapshot()
    assert avail_snapshot.user_id == 222
    assert avail_snapshot.has_availability is True
    assert avail_snapshot.is_paused is False
    assert len(avail_snapshot.weekly_windows) == 1
    assert len(avail_snapshot.overrides) == 2

    paused_profile = UserAvailabilityProfile(
        user_id=222,
        is_paused=True,
        created_at=curr_time,
        updated_at=curr_time,
        windows=[avail_window],
        overrides=[],
    )
    assert paused_profile.to_snapshot().is_paused is True

    cr_record = ClassicRankCharacterRecord(
        world="windia",
        normalized_name="asianeu",
        name="Asianeu",
        display_name="Asianeu",
        level=94,
        fame=220,
        guild_name="Hive",
        fetched_at=curr_time,
        created_at=curr_time,
        updated_at=curr_time,
    )
    assert cr_record.to_character().guild_name == "Hive"
    cloned_cr = cr_record.clone()
    assert cloned_cr is not cr_record
    assert cloned_cr.guild_name == "Hive"

    guild_record = ClassicRankGuildRecord(
        world="windia",
        normalized_name="chanei",
        name="ChaneI",
        display_name="Chanel",
        members=1,
        guild_masters=["Leader"],
        guild_power_score=41.27,
        guild_power_rank=415,
        guild_power_world_rank=301,
        guild_power_rank_yesterday=420,
        roster_members=[
            ClassicRankGuildRosterMemberRecord(
                world="windia",
                normalized_guild_name="chanei",
                normalized_name="lumi",
                name="Lumi",
                level=54,
                job="Cleric",
                role="Member",
                guild_master=False,
                probably_left=True,
            )
        ],
    )
    dto_guild = guild_record.to_guild(include_roster=True)
    assert dto_guild.name == "ChaneI"
    assert dto_guild.display_name == "Chanel"
    assert dto_guild.guild_power is not None and dto_guild.guild_power.score == 41.27
    assert len(dto_guild.roster) == 1
    assert dto_guild.roster[0].probably_left is True

    # Transient records without guild_masters initialized must convert safely without raising TypeError.
    transient_guild = ClassicRankGuildRecord(world="windia", normalized_name="solo", name="Solo", members=0)
    assert transient_guild.to_guild().guild_masters == ()

    watch_cfg = ServerGuildRosterWatchConfig(
        server_id=111,
        channel_id=555,
        guilds=[
            ServerGuildRosterWatchGuild(
                server_id=111,
                world="windia",
                normalized_guild_name="chanei",
                guild_name="ChaneI",
                baseline_snapshot_id=7,
            )
        ],
    )
    assert watch_cfg.watched_guild_names == ["ChaneI"]


def test_domain_constant_parity():
    assert set(EmbedColor) == set(EMBED_COLOR_VALUES)
    assert DEFAULT_EMBED_COLOR.hex_value == 0x00FFFF
    assert isinstance(MENTION_COMMAND_FAME_SOURCES, frozenset)
    assert set(MENTION_COMMAND_FAME_SOURCES) == {
        FameSource.FAME_MENTION_COMMAND,
        FameSource.DEFAME_MENTION_COMMAND,
    }


def test_data_layer_is_fully_encapsulated_from_other_layers():
    py_files = sorted(DATA_ROOT.rglob("*.py"))
    assert len(py_files) > 0

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", maxsplit=1)[0]
                    assert root not in FORBIDDEN_IMPORT_ROOTS, f"{py_file} imports forbidden module {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                root = node.module.split(".", maxsplit=1)[0]
                assert root not in FORBIDDEN_IMPORT_ROOTS, f"{py_file} imports forbidden module {node.module!r}"
