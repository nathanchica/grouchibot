from datetime import UTC, date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Annotated, Any
from uuid import UUID, uuid4

import pytest
from psycopg import errors as psycopg_errors
from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy.exc import (
    DataError,
    DBAPIError,
    DisconnectionError,
    IntegrityError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.exc import (
    TimeoutError as SATimeoutError,
)

from data.client import DatabaseNotInitializedError
from data.common.errors import (
    DatabaseUnavailableError,
    DuplicateRecordError,
    PartyCapacityError,
    PartyChannelAlreadyAssignedError,
    PartyLeaderCapacityError,
    RotationNoSlotsError,
    RotationShiftConflictError,
    RotationStatusConflictError,
    UserAvailabilityOverrideCapacityError,
    UserCharacterAlreadyRegisteredError,
    UserCharacterCapacityError,
    UserTimezoneRequiredError,
    get_pg_constraint_name,
    get_pg_sqlstate,
    is_check_violation,
    is_database_error,
    is_exclusion_violation,
    is_foreign_key_violation,
    is_retryable_concurrency_error,
    is_retryable_connection_error,
    is_retryable_database_error,
    is_unique_violation,
)
from data.common.models import str_enum_column
from data.common.pagination import compute_page_bounds
from data.common.validators import (
    BigInt,
    CurrTimeInput,
    DataInputModel,
    FromAttributesInputModel,
    NonEmptyStr,
    NormalizedEmoji,
    NormalizedUUID,
    PlainDate,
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
    validate_non_negative_float,
)
from data.party.constants import PartyKind
from data.rotation.constants import RotationStatus
from data.server_config.constants import EmbedColor
from tests.data.helpers import FakePGError
from utils.constants import MAX_BIGINT, MIN_BIGINT

_EmbedColorField = Annotated[EmbedColor, str_enum_validator(EmbedColor)]


def test_pg_error_inspection_and_database_error_detection():
    orig_unique = FakePGError(sqlstate="23505", constraint_name="uq_parties_server_id_alias")
    integrity_unique = IntegrityError("stmt", {}, orig_unique)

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
    assert not is_exclusion_violation(exc=integrity_check)

    orig_excl = SimpleNamespace(
        sqlstate="23P01",
        diag=SimpleNamespace(constraint_name="excl_rotation_shifts_slot_time"),
    )
    integrity_excl = IntegrityError("stmt", {}, orig_excl)  # type: ignore[arg-type]
    assert is_exclusion_violation(exc=integrity_excl)
    assert is_exclusion_violation(exc=integrity_excl, constraint_name="excl_rotation_shifts_slot_time")
    assert not is_exclusion_violation(exc=integrity_excl, constraint_name="excl_rotation_shifts_server_user_time")
    assert not is_unique_violation(exc=integrity_excl)

    orig_fk = FakePGError(sqlstate="23503", constraint_name="fk_rotation_slot_priorities_rotation_member")
    integrity_fk = IntegrityError("stmt", {}, orig_fk)
    assert is_foreign_key_violation(exc=integrity_fk)
    assert is_foreign_key_violation(
        exc=integrity_fk,
        constraint_name="fk_rotation_slot_priorities_rotation_member",
    )
    assert not is_foreign_key_violation(exc=integrity_fk, constraint_name="other_fk")
    assert not is_foreign_key_violation(exc=integrity_unique)

    status_err = RotationStatusConflictError(
        current_status=RotationStatus.RUNNING,
        expected_status=RotationStatus.STOPPED,
    )
    assert status_err.current_status is RotationStatus.RUNNING
    assert status_err.expected_status is RotationStatus.STOPPED

    no_slots_err = RotationNoSlotsError()
    assert isinstance(no_slots_err, ValueError)

    shift_conflict_err = RotationShiftConflictError(constraint_name="excl_rotation_shifts_server_user_time")
    assert shift_conflict_err.constraint_name == "excl_rotation_shifts_server_user_time"

    assert is_database_error(exc=DatabaseUnavailableError("down"))
    assert is_database_error(exc=DatabaseNotInitializedError("uninitialized"))
    assert is_database_error(exc=OperationalError("stmt", {}, Exception("conn")))
    assert is_database_error(exc=TimeoutError())
    assert is_database_error(exc=ConnectionError())
    assert not is_database_error(exc=ValueError("bad input"))


def test_retryable_error_classification_predicates():
    serialization_err = OperationalError("stmt", {}, SimpleNamespace(sqlstate="40001"))  # type: ignore[arg-type]
    deadlock_err = OperationalError("stmt", {}, SimpleNamespace(sqlstate="40P01"))  # type: ignore[arg-type]
    unique_err = IntegrityError("stmt", {}, SimpleNamespace(sqlstate="23505"))  # type: ignore[arg-type]
    conn_state_08 = OperationalError("stmt", {}, SimpleNamespace(sqlstate="08006"))  # type: ignore[arg-type]
    admin_shutdown = OperationalError("stmt", {}, SimpleNamespace(sqlstate="57P01"))  # type: ignore[arg-type]
    crash_shutdown = OperationalError("stmt", {}, SimpleNamespace(sqlstate="57P02"))  # type: ignore[arg-type]
    cannot_connect = OperationalError("stmt", {}, SimpleNamespace(sqlstate="57P03"))  # type: ignore[arg-type]
    too_many_conns = OperationalError("stmt", {}, SimpleNamespace(sqlstate="53300"))  # type: ignore[arg-type]
    idle_session_timeout = OperationalError("stmt", {}, psycopg_errors.IdleSessionTimeout("idle timeout"))
    query_canceled = OperationalError("stmt", {}, SimpleNamespace(sqlstate="57014"))  # type: ignore[arg-type]
    undefined_table = ProgrammingError("stmt", {}, SimpleNamespace(sqlstate="42P01"))  # type: ignore[arg-type]
    conn_no_sqlstate = OperationalError("stmt", {}, Exception("connection closed"))
    timeout_wrapped = OperationalError("stmt", {}, TimeoutError("read timed out"))
    psycopg_conn_timeout = psycopg_errors.ConnectionTimeout("connect timeout")
    psycopg_conn_timeout_wrapped = OperationalError("stmt", {}, psycopg_conn_timeout)
    psycopg_cancel_timeout_wrapped = OperationalError(
        "stmt",
        {},
        psycopg_errors.CancellationTimeout("cancel timeout"),
    )
    sa_pool_timeout = SATimeoutError("QueuePool limit reached")
    dbapi_invalidated = DBAPIError("stmt", {}, Exception("drop"), connection_invalidated=True)
    dbapi_plain = DBAPIError("stmt", {}, Exception("other"), connection_invalidated=False)

    assert is_retryable_concurrency_error(exc=serialization_err)
    assert is_retryable_concurrency_error(exc=deadlock_err)
    assert not is_retryable_concurrency_error(exc=unique_err)
    assert not is_retryable_concurrency_error(exc=conn_state_08)
    assert not is_retryable_concurrency_error(exc=conn_no_sqlstate)

    for retryable_conn in (
        conn_state_08,
        admin_shutdown,
        crash_shutdown,
        cannot_connect,
        too_many_conns,
        idle_session_timeout,
        conn_no_sqlstate,
        DisconnectionError("disconnected"),
        ConnectionResetError("reset"),
        dbapi_invalidated,
    ):
        assert is_retryable_connection_error(exc=retryable_conn)
        assert is_retryable_database_error(exc=retryable_conn, allow_connection_errors=True)
        assert not is_retryable_database_error(exc=retryable_conn, allow_connection_errors=False)

    for concurrency_err in (serialization_err, deadlock_err):
        assert not is_retryable_connection_error(exc=concurrency_err)
        assert is_retryable_database_error(exc=concurrency_err, allow_connection_errors=False)
        assert is_retryable_database_error(exc=concurrency_err, allow_connection_errors=True)

    for non_retryable in (
        DatabaseNotInitializedError("uninitialized"),
        DatabaseUnavailableError("unavailable"),
        unique_err,
        IntegrityError("stmt", {}, SimpleNamespace(sqlstate="08006")),  # type: ignore[arg-type]
        DataError("stmt", {}, Exception("bad data")),
        undefined_table,
        TimeoutError("pool timeout"),
        sa_pool_timeout,
        timeout_wrapped,
        psycopg_conn_timeout,
        psycopg_conn_timeout_wrapped,
        psycopg_cancel_timeout_wrapped,
        query_canceled,
        dbapi_plain,
        ValueError("validation"),
    ):
        assert not is_retryable_connection_error(exc=non_retryable)
        assert not is_retryable_database_error(exc=non_retryable, allow_connection_errors=True)
        assert not is_retryable_database_error(exc=non_retryable, allow_connection_errors=False)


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

    char_err = UserCharacterCapacityError(max_characters=10, current_count=10, requested_count=1)
    assert char_err.max_characters == 10
    assert char_err.current_count == 10
    assert char_err.requested_count == 1
    assert "10" in str(char_err)

    reg_known = UserCharacterAlreadyRegisteredError(name="Hero", owner_user_id=333)
    assert isinstance(reg_known, DuplicateRecordError)
    assert reg_known.name == "Hero"
    assert reg_known.owner_user_id == 333
    assert str(reg_known) == "Character 'Hero' is already registered by user '333'"
    assert not is_database_error(exc=reg_known)
    assert not is_retryable_database_error(exc=reg_known)

    reg_unknown = UserCharacterAlreadyRegisteredError(name="Hero")
    assert isinstance(reg_unknown, DuplicateRecordError)
    assert reg_unknown.name == "Hero"
    assert reg_unknown.owner_user_id is None
    assert str(reg_unknown) == "Character 'Hero' is already registered by another user"
    assert not is_database_error(exc=reg_unknown)
    assert not is_retryable_database_error(exc=reg_unknown)

    chan_known = PartyChannelAlreadyAssignedError(channel_id=555, owner_alias="boss1")
    assert isinstance(chan_known, DuplicateRecordError)
    assert chan_known.channel_id == 555
    assert chan_known.owner_alias == "boss1"
    assert chan_known.owner_party_kind is None
    assert str(chan_known) == "Channel '555' is already assigned to party 'boss1'"
    assert not is_database_error(exc=chan_known)
    assert not is_retryable_database_error(exc=chan_known)

    chan_unknown = PartyChannelAlreadyAssignedError(channel_id=555)
    assert isinstance(chan_unknown, DuplicateRecordError)
    assert chan_unknown.channel_id == 555
    assert chan_unknown.owner_alias is None
    assert chan_unknown.owner_party_kind is None
    assert str(chan_unknown) == "Channel '555' is already assigned to another party"
    assert not is_database_error(exc=chan_unknown)
    assert not is_retryable_database_error(exc=chan_unknown)

    rot_known = PartyChannelAlreadyAssignedError(
        channel_id=555,
        owner_alias="rot1",
        owner_party_kind="rotation",
    )
    assert isinstance(rot_known, DuplicateRecordError)
    assert rot_known.owner_alias == "rot1"
    assert rot_known.owner_party_kind == "rotation"
    assert str(rot_known) == "Channel '555' is already assigned to rotation 'rot1'"

    rot_unknown = PartyChannelAlreadyAssignedError(channel_id=555, owner_party_kind="rotation")
    assert isinstance(rot_unknown, DuplicateRecordError)
    assert rot_unknown.owner_alias is None
    assert rot_unknown.owner_party_kind == "rotation"
    assert str(rot_unknown) == "Channel '555' is already assigned to another rotation"

    tz_required = UserTimezoneRequiredError(user_id=222)
    assert isinstance(tz_required, ValueError)
    assert tz_required.user_id == 222
    assert "222" in str(tz_required)
    assert not is_database_error(exc=tz_required)
    assert not is_retryable_database_error(exc=tz_required)

    override_cap = UserAvailabilityOverrideCapacityError(max_overrides=60, current_count=58, requested_count=5)
    assert isinstance(override_cap, ValueError)
    assert override_cap.max_overrides == 60
    assert override_cap.current_count == 58
    assert override_cap.requested_count == 5
    assert "60" in str(override_cap)
    assert not is_database_error(exc=override_cap)
    assert not is_retryable_database_error(exc=override_cap)


def test_pydantic_snowflake_and_uuid_types():
    class _Model(DataInputModel):
        sf: SnowflakeId
        opt_sf: SnowflakeId | None = None
        sfs: UniqueSnowflakes = Field(default_factory=list)
        uid: NormalizedUUID
        opt_uid: NormalizedUUID | None = None

    uid = uuid4()
    parsed = _Model.model_validate(
        {
            "sf": " 67890 ",
            "opt_sf": "42",
            "sfs": [111, "111", 222, "333", 222],
            "uid": f"  {uid}  ",
            "opt_uid": uid.hex,
        }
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
    with pytest.raises(ValidationError):
        sfs_adapter.validate_python({111: "a"})

    uuid_adapter = TypeAdapter(NormalizedUUID)
    for bad_uuid in (None, 123, "not-a-uuid"):
        with pytest.raises(ValidationError):
            uuid_adapter.validate_python(bad_uuid)


def test_pydantic_string_enum_number_timedelta_and_datetime_types():
    class _Model(DataInputModel):
        name: NonEmptyStr
        opt_name: NonEmptyStr | None = None
        source_id: SourceId | None = None
        color: _EmbedColorField
        amount: BigInt
        pos_amount: PositiveBigInt
        flag: bool
        ttl: PositiveTimedelta
        dt: UtcDatetime

    pst = timezone(timedelta(hours=-8))
    parsed = _Model.model_validate(
        {
            "name": "  hello  ",
            "opt_name": "  ok ",
            "source_id": 999,
            "color": " BLURPLE ",
            "amount": MIN_BIGINT,
            "pos_amount": 1,
            "flag": True,
            "ttl": timedelta(seconds=1),
            "dt": datetime(2026, 12, 7, 4, 0, 0, tzinfo=pst),
        }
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

    color_adapter = TypeAdapter(_EmbedColorField)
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

    plain_date_adapter = TypeAdapter(PlainDate, config=DataInputModel.model_config)
    assert plain_date_adapter.validate_python(date(2026, 12, 7)) == date(2026, 12, 7)
    for bad_plain_date in (datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC), "2026-12-07", None):
        with pytest.raises(ValidationError):
            plain_date_adapter.validate_python(bad_plain_date)

    class _AttrModel(FromAttributesInputModel):
        day: PlainDate
        count: PositiveBigInt

    parsed_attr = _AttrModel.model_validate(SimpleNamespace(day=date(2026, 12, 7), count=3))
    assert parsed_attr.day == date(2026, 12, 7)
    assert parsed_attr.count == 3
    with pytest.raises(ValidationError):
        _AttrModel.model_validate(SimpleNamespace(day=datetime(2026, 12, 7, tzinfo=UTC), count=3))
    with pytest.raises(ValidationError):
        _AttrModel.model_validate(SimpleNamespace(day=date(2026, 12, 7), count=True))


def test_pydantic_normalized_emoji_type():
    adapter = TypeAdapter(NormalizedEmoji)

    assert adapter.validate_python("👍") == "👍"
    assert adapter.validate_python(" ⭐ ") == "⭐"
    assert adapter.validate_python("⭐️") == "⭐️"
    assert adapter.validate_python(98765) == "98765"
    assert adapter.validate_python("00042") == "42"
    assert adapter.validate_python("<:star:00012345>") == "12345"
    assert adapter.validate_python("<a:party_star:987654321>") == "987654321"

    for bad_emoji in (0, -1, MAX_BIGINT + 1, "<:zero:000>", "", "   ", ":star:", True, False, None):
        with pytest.raises(ValidationError):
            adapter.validate_python(bad_emoji)


def test_ensure_utc_datetime_normalizes_and_validates():
    naive = datetime(2026, 12, 7, 12, 0, 0)
    pst = datetime(2026, 12, 7, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)

    assert ensure_utc_datetime(naive) == expected
    assert ensure_utc_datetime(naive).tzinfo == UTC
    assert ensure_utc_datetime(pst) == expected
    assert ensure_utc_datetime(pst).tzinfo == UTC
    assert ensure_utc_datetime(expected) == expected

    bad_values: tuple[Any, ...] = (
        date(2026, 12, 7),
        time(12, 0),
        timedelta(minutes=5),
        "2026-12-07T12:00:00Z",
    )
    for bad in bad_values:
        with pytest.raises(TypeError, match="Expected datetime"):
            ensure_utc_datetime(bad)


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


def test_str_enum_column_constraint_option():
    constrained = str_enum_column(PartyKind, constraint_name="party_kind")
    assert constrained.create_constraint is True
    assert constrained.name == "party_kind"

    unconstrained = str_enum_column(PartyKind, create_constraint=False)
    assert unconstrained.create_constraint is False
    assert unconstrained.name is None

    with pytest.raises(ValueError, match="constraint_name is required"):
        str_enum_column(PartyKind, create_constraint=True)


def test_validate_non_negative_float():
    assert validate_non_negative_float(value=0, name="score") == 0.0
    assert validate_non_negative_float(value=0.0, name="score") == 0.0
    assert validate_non_negative_float(value=41.27, name="score") == 41.27
    assert validate_non_negative_float(value=5, name="score") == 5.0

    for bad in (True, False, -0.001, -1, float("nan"), float("inf"), float("-inf"), "1.0", None, 10**400):
        with pytest.raises(ValueError, match="score must be a non-negative finite number"):
            validate_non_negative_float(value=bad, name="score")
