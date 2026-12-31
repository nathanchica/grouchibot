"""Domain-specific PostgreSQL DDL feature tests for rotation v2 models.

Global ORM, identifier-length, UTCDateTime, lazy='raise', and import-boundary checks
live in `tests/data/test_models.py`.
"""

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

import data.rotation_v2.models  # noqa: F401
from data.common.models import Base


def _compile_table_ddl(table_name: str) -> str:
    table = Base.metadata.tables[table_name]
    return str(CreateTable(table).compile(dialect=postgresql.dialect()))


def test_rotation_v2_postgres15_and_exclusion_ddl_clauses():
    # Verify the GiST exclusion constraint renders with the half-open tstzrange predicate.
    fills_sql = _compile_table_ddl("rotation_fill_requests")
    assert (
        "CONSTRAINT excl_rotation_fill_requests_active_slot_gap EXCLUDE USING gist "
        "(slot_id WITH =, tstzrange(gap_start_utc, gap_end_utc, '[)') WITH &&) "
        "WHERE (status = 'active')"
    ) in fills_sql

    # Verify PostgreSQL 15+ column-targeted ON DELETE SET NULL compiles for playtime sessions.
    sessions_sql = _compile_table_ddl("rotation_playtime_sessions")
    assert "ON DELETE SET NULL (slot_id)" in sessions_sql
