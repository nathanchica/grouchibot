from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Annotated
from uuid import UUID, uuid4

import pytest
from pydantic import Field, TypeAdapter, ValidationError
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
    BigInt,
    CurrTimeInput,
    DataInputModel,
    NonEmptyStr,
    NormalizedUUID,
    PositiveBigInt,
    PositiveTimedelta,
    SnowflakeId,
    SourceId,
    UniqueSnowflakes,
    UtcDatetime,
    ensure_utc_datetime,
    normalize_single_line,
    str_enum_validator,
    strip_unsafe_chars,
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


def test_pydantic_snowflake_and_uuid_types():
    class _Model(DataInputModel):
        sf: SnowflakeId
        opt_sf: SnowflakeId | None = None
        sfs: UniqueSnowflakes = Field(default_factory=list)
        uid: NormalizedUUID
        opt_uid: NormalizedUUID | None = None

    uid = uuid4()
    parsed = _Model(
        sf=" 67890 ",
        opt_sf="42",
        sfs=[111, "111", 222, "333", 222],
        uid=f"  {uid}  ",
        opt_uid=uid.hex,
    )
    assert parsed.sf == 67890
    assert parsed.opt_sf == 42
    assert parsed.sfs == [111, 222, 333]
    assert parsed.uid == uid
    assert isinstance(parsed.opt_uid, UUID) and parsed.opt_uid == uid

    none_opt = _Model(sf=12345, uid=uid)
    assert none_opt.opt_sf is None
    assert none_opt.opt_uid is None

    sf_adapter = TypeAdapter(SnowflakeId)
    for bad in (None, True, False, 0, -5, MAX_BIGINT + 1, "", "abc", "12.3", 12.5):
        with pytest.raises(ValidationError):
            sf_adapter.validate_python(bad)

    sfs_adapter = TypeAdapter(UniqueSnowflakes)
    with pytest.raises(ValidationError):
        sfs_adapter.validate_python("12345")
    with pytest.raises(ValidationError):
        sfs_adapter.validate_python(b"12345")

    uuid_adapter = TypeAdapter(NormalizedUUID)
    for bad_uuid in (None, 123, "not-a-uuid"):
        with pytest.raises(ValidationError):
            uuid_adapter.validate_python(bad_uuid)


def test_pydantic_string_enum_number_timedelta_and_datetime_types():
    ColorField = Annotated[EmbedColor, str_enum_validator(EmbedColor)]

    class _Model(DataInputModel):
        name: NonEmptyStr
        opt_name: NonEmptyStr | None = None
        source_id: SourceId | None = None
        color: ColorField
        amount: BigInt
        pos_amount: PositiveBigInt
        flag: bool
        ttl: PositiveTimedelta
        dt: UtcDatetime

    pst = timezone(timedelta(hours=-8))
    parsed = _Model(
        name="  hello  ",
        opt_name="  ok ",
        source_id=999,
        color=" BLURPLE ",
        amount=MIN_BIGINT,
        pos_amount=1,
        flag=True,
        ttl=timedelta(seconds=1),
        dt=datetime(2026, 12, 7, 4, 0, 0, tzinfo=pst),
    )
    assert parsed.name == "hello"
    assert parsed.opt_name == "ok"
    assert parsed.source_id == "999"
    assert parsed.color == EmbedColor.BLURPLE
    assert parsed.amount == MIN_BIGINT
    assert parsed.pos_amount == 1
    assert parsed.flag is True
    assert parsed.dt == datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    assert _Model(
        name="a",
        source_id=" msg-1 ",
        color=EmbedColor.RED,
        amount=-5,
        pos_amount=1,
        flag=False,
        ttl=timedelta(seconds=1),
        dt=datetime(2026, 12, 7, 12, 0, 0),
    ).dt == datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    for bad_str in (None, 123, "", "   "):
        with pytest.raises(ValidationError):
            _Model.model_validate(
                {
                    "name": bad_str,
                    "color": EmbedColor.RED,
                    "amount": 1,
                    "pos_amount": 1,
                    "flag": True,
                    "ttl": timedelta(seconds=1),
                    "dt": datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC),
                }
            )

    src_adapter = TypeAdapter(SourceId | None)
    assert src_adapter.validate_python(None) is None
    for bad_src in (True, 0, -1, MAX_BIGINT + 1, "   "):
        with pytest.raises(ValidationError):
            src_adapter.validate_python(bad_src)

    # Preserves ZWJ (\u200d) while stripping other Cf/Cc chars
    assert strip_unsafe_chars(text="a\u200db\u200ec\x00d") == "a\u200dbcd"
    assert normalize_single_line(text="  hello\n\t world  ") == "hello world"
    assert normalize_single_line(text="\u200b   \u200d") is None

    color_adapter = TypeAdapter(ColorField)
    with pytest.raises(ValidationError):
        color_adapter.validate_python("magenta")

    int_adapter = TypeAdapter(BigInt)
    for bad_int in (True, False, "1", MIN_BIGINT - 1, MAX_BIGINT + 1):
        with pytest.raises(ValidationError):
            _Model.model_validate(
                {
                    "name": "ok",
                    "color": EmbedColor.RED,
                    "amount": bad_int,
                    "pos_amount": 1,
                    "flag": True,
                    "ttl": timedelta(seconds=1),
                    "dt": datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC),
                }
            )
    assert int_adapter.validate_python(MIN_BIGINT) == MIN_BIGINT

    pos_adapter = TypeAdapter(PositiveBigInt)
    with pytest.raises(ValidationError):
        pos_adapter.validate_python(0)

    with pytest.raises(ValidationError):
        _Model(
            name="ok",
            color=EmbedColor.RED,
            amount=1,
            pos_amount=1,
            flag=1,  # type: ignore[arg-type]
            ttl=timedelta(seconds=1),
            dt=datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC),
        )

    ttl_adapter = TypeAdapter(PositiveTimedelta, config=DataInputModel.model_config)
    for bad_td in (timedelta(0), timedelta(seconds=-1), 10):
        with pytest.raises(ValidationError):
            ttl_adapter.validate_python(bad_td)

    dt_adapter = TypeAdapter(UtcDatetime, config=DataInputModel.model_config)
    for bad_dt in (date(2026, 12, 7), "2026-12-07T12:00:00Z"):
        with pytest.raises(ValidationError):
            dt_adapter.validate_python(bad_dt)


def test_ensure_utc_datetime_normalizes_and_validates():
    naive = datetime(2026, 12, 7, 12, 0, 0)
    pst = datetime(2026, 12, 7, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    assert ensure_utc_datetime(naive) == expected
    assert ensure_utc_datetime(naive).tzinfo == UTC
    assert ensure_utc_datetime(pst) == expected
    assert ensure_utc_datetime(pst).tzinfo == UTC
    assert ensure_utc_datetime(expected) == expected

    with pytest.raises(TypeError, match="Expected datetime"):
        ensure_utc_datetime(date(2026, 12, 7))  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Expected datetime"):
        ensure_utc_datetime("2026-12-07T12:00:00Z")  # type: ignore[arg-type]


def test_curr_time_input_normalizes_and_rejects_invalid_types():
    naive = datetime(2026, 12, 7, 12, 0, 0)
    pst = datetime(2026, 12, 7, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    assert CurrTimeInput(curr_time=naive).curr_time == expected
    assert CurrTimeInput(curr_time=pst).curr_time == expected

    for bad in (None, "2026-12-07T12:00:00Z", date(2026, 12, 7), 123):
        with pytest.raises(ValidationError):
            CurrTimeInput(curr_time=bad)  # type: ignore[arg-type]


def test_compute_page_bounds_clamps_and_handles_empty():
    empty = compute_page_bounds(total_count=0, page=5, page_size=25)
    assert (empty.page, empty.page_size, empty.total_count, empty.total_pages, empty.offset) == (0, 25, 0, 1, 0)

    first = compute_page_bounds(total_count=51, page=-3, page_size=25)
    assert (first.page, first.total_pages, first.offset) == (0, 3, 0)

    clamped = compute_page_bounds(total_count=51, page=99, page_size=25)
    assert (clamped.page, clamped.total_pages, clamped.offset) == (2, 3, 50)

    bigint = compute_page_bounds(total_count=9007199254740993, page=9007199254740992, page_size=1)
    assert (bigint.page, bigint.total_pages, bigint.offset) == (
        9007199254740992,
        9007199254740993,
        9007199254740992,
    )

    with pytest.raises(ValueError):
        compute_page_bounds(total_count=-1, page=0, page_size=25)
