from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from data.client import DatabaseNotInitializedError
from data.common.errors import (
    DatabaseUnavailableError,
    PartyCapacityError,
    PartyLeaderCapacityError,
    get_pg_constraint_name,
    get_pg_sqlstate,
    is_check_violation,
    is_database_error,
    is_unique_violation,
)
from data.common.pagination import compute_page_bounds
from data.common.validators import (
    MAX_BIGINT,
    MIN_BIGINT,
    normalize_nonempty_str,
    normalize_optional_nonempty_str,
    normalize_optional_snowflake,
    normalize_optional_source_id,
    normalize_optional_uuid,
    normalize_single_line,
    normalize_snowflake,
    normalize_snowflakes,
    normalize_uuid,
    strip_unsafe_chars,
    validate_bool,
    validate_int,
    validate_positive_int,
    validate_positive_timedelta,
    validate_str_enum,
)
from data.config.constants import EmbedColor


def test_pg_error_inspection_and_database_error_detection():
    orig_unique = SimpleNamespace(sqlstate="23505", diag=SimpleNamespace(constraint_name="uq_parties_server_id_alias"))
    integrity_unique = IntegrityError("stmt", {}, orig_unique)  # type: ignore[arg-type]

    assert get_pg_sqlstate(exc=integrity_unique) == "23505"
    assert get_pg_constraint_name(exc=integrity_unique) == "uq_parties_server_id_alias"
    assert is_unique_violation(exc=integrity_unique)
    assert is_unique_violation(exc=integrity_unique, constraint_name="uq_parties_server_id_alias")
    assert not is_unique_violation(exc=integrity_unique, constraint_name="other_constraint")
    assert not is_check_violation(exc=integrity_unique)

    orig_check = SimpleNamespace(sqlstate="23514", diag=SimpleNamespace(constraint_name="ck_server_configs_distinct"))
    integrity_check = IntegrityError("stmt", {}, orig_check)  # type: ignore[arg-type]
    assert is_check_violation(exc=integrity_check)
    assert is_check_violation(exc=integrity_check, constraint_name="ck_server_configs_distinct")
    assert not is_unique_violation(exc=integrity_check)

    assert is_database_error(exc=DatabaseUnavailableError("down"))
    assert is_database_error(exc=DatabaseNotInitializedError("uninitialized"))
    assert is_database_error(exc=OperationalError("stmt", {}, Exception("conn")))
    assert is_database_error(exc=TimeoutError())
    assert is_database_error(exc=ConnectionError())
    assert not is_database_error(exc=ValueError("bad input"))


def test_capacity_errors_record_metadata():
    member_err = PartyCapacityError(max_members=1000, current_count=999, requested_count=2)
    assert member_err.max_members == 1000
    assert member_err.current_count == 999
    assert member_err.requested_count == 2
    assert "1000" in str(member_err)

    leader_err = PartyLeaderCapacityError(max_leaders=25, current_count=24, requested_count=3)
    assert leader_err.max_leaders == 25
    assert leader_err.current_count == 24
    assert leader_err.requested_count == 3
    assert "25" in str(leader_err)


def test_snowflake_and_uuid_normalizers():
    assert normalize_snowflake(12345) == 12345
    assert normalize_snowflake(" 67890 ") == 67890
    assert normalize_optional_snowflake(None) is None
    assert normalize_optional_snowflake("42") == 42

    for bad in (None, True, False, 0, -5, MAX_BIGINT + 1, "", "abc", "12.3", 12.5):
        with pytest.raises(ValueError):
            normalize_snowflake(bad)

    assert normalize_snowflakes([111, "111", 222, "333", 222]) == [111, 222, 333]
    with pytest.raises(TypeError):
        normalize_snowflakes("12345")
    with pytest.raises(TypeError):
        normalize_snowflakes(b"12345")

    uid = uuid4()
    assert normalize_uuid(uid) == uid
    assert normalize_uuid(f"  {uid}  ") == uid
    assert isinstance(normalize_uuid(uid.hex), UUID)
    assert normalize_optional_uuid(None) is None
    assert normalize_optional_uuid(str(uid)) == uid
    for bad_uuid in (None, 123, "not-a-uuid"):
        with pytest.raises(ValueError):
            normalize_uuid(bad_uuid)


def test_string_enum_number_and_timedelta_validators():
    assert normalize_nonempty_str("  hello  ", field_name="name") == "hello"
    assert normalize_optional_nonempty_str(None, field_name="name") is None
    assert normalize_optional_nonempty_str("  ok ", field_name="name") == "ok"
    for bad_str in (None, 123, "", "   "):
        with pytest.raises(ValueError):
            normalize_nonempty_str(bad_str, field_name="name")

    assert normalize_optional_source_id(None) is None
    assert normalize_optional_source_id(999) == "999"
    assert normalize_optional_source_id(" msg-1 ") == "msg-1"
    for bad_src in (True, 0, -1, MAX_BIGINT + 1, "   "):
        with pytest.raises(ValueError):
            normalize_optional_source_id(bad_src)

    # Preserves ZWJ (\u200d) while stripping other Cf/Cc chars
    assert strip_unsafe_chars(text="a\u200db\u200ec\x00d") == "a\u200dbcd"
    assert normalize_single_line(text="  hello\n\t world  ") == "hello world"
    assert normalize_single_line(text="\u200b   \u200d") is None

    assert validate_str_enum(" BLURPLE ", enum_cls=EmbedColor, field_name="embed_color") == EmbedColor.BLURPLE
    assert validate_str_enum(EmbedColor.RED, enum_cls=EmbedColor, field_name="embed_color") == EmbedColor.RED
    with pytest.raises(ValueError):
        validate_str_enum("magenta", enum_cls=EmbedColor, field_name="embed_color")

    assert validate_int(-5, field_name="amount") == -5
    assert validate_int(MIN_BIGINT, field_name="amount") == MIN_BIGINT
    assert validate_positive_int(1, field_name="amount") == 1
    for bad_int in (True, False, "1", MIN_BIGINT - 1, MAX_BIGINT + 1):
        with pytest.raises(ValueError):
            validate_int(bad_int, field_name="amount")
    with pytest.raises(ValueError):
        validate_positive_int(0, field_name="amount")

    assert validate_bool(True, field_name="flag") is True
    with pytest.raises(ValueError):
        validate_bool(1, field_name="flag")

    assert validate_positive_timedelta(timedelta(seconds=1), field_name="ttl") == timedelta(seconds=1)
    for bad_td in (timedelta(0), timedelta(seconds=-1), 10):
        with pytest.raises(ValueError):
            validate_positive_timedelta(bad_td, field_name="ttl")


def test_compute_page_bounds_clamps_and_handles_empty():
    empty = compute_page_bounds(total_count=0, page=5, page_size=25)
    assert (empty.page, empty.page_size, empty.total_count, empty.total_pages, empty.offset) == (0, 25, 0, 1, 0)

    first = compute_page_bounds(total_count=51, page=-3, page_size=25)
    assert (first.page, first.total_pages, first.offset) == (0, 3, 0)

    clamped = compute_page_bounds(total_count=51, page=99, page_size=25)
    assert (clamped.page, clamped.total_pages, clamped.offset) == (2, 3, 50)

    with pytest.raises(ValueError, match="total_count cannot be negative"):
        compute_page_bounds(total_count=-1, page=0, page_size=25)
