"""Unit tests for shared runtime, Pydantic, and normalization validators in `data.common.validators`."""

from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from types import SimpleNamespace
from typing import Annotated
from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from data.common.validators import (
    BigInt,
    CurrTimeInput,
    DataInputModel,
    FromAttributesInputModel,
    NonEmptyStr,
    NonNegativeBigInt,
    NormalizedEmoji,
    NormalizedUUID,
    PlainDate,
    PositiveBigInt,
    PositiveTimedelta,
    SnowflakeId,
    SourceId,
    UniqueSnowflakes,
    UniqueSnowflakeTuple,
    UnsetOrNullableSnowflakeId,
    UnsetOrSnowflakeId,
    UnsetOrUniqueSnowflakes,
    UnsetOrUniqueSnowflakeTuple,
    UtcDatetime,
    build_field_error,
    coerce_non_string_iterable,
    str_enum_validator,
    unset_aware_before_validator,
)
from utils.constants import MAX_BIGINT, MIN_BIGINT
from utils.types import UNSET, UnsetType


class _SampleMode(StrEnum):
    FAST = "fast"
    SAFE = "safe"


def test_coerce_non_string_iterable():
    assert coerce_non_string_iterable([1, 2], error_message="bad iter") == (1, 2)
    assert coerce_non_string_iterable((3, 4), error_message="bad iter") == (3, 4)
    assert set(coerce_non_string_iterable({5, 6}, error_message="bad iter")) == {5, 6}
    assert coerce_non_string_iterable((n for n in range(3)), error_message="bad iter") == (0, 1, 2)

    for bad in ("abc", b"abc", {"a": 1}, 42, None):
        with pytest.raises(ValueError, match="custom bad iterable"):
            coerce_non_string_iterable(bad, error_message="custom bad iterable")


def test_unset_aware_before_validator():
    def _upper_nonempty(value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("must be non-empty string")
        return value.strip().upper()

    OptionalUpper = Annotated[str | UnsetType, unset_aware_before_validator(_upper_nonempty)]
    adapter = TypeAdapter(OptionalUpper, config=DataInputModel.model_config)

    assert adapter.validate_python(UNSET) is UNSET
    assert adapter.validate_python("  hi ") == "HI"

    with pytest.raises(ValidationError, match="must be non-empty string") as exc_info:
        adapter.validate_python("   ")
    assert len(exc_info.value.errors()) == 1


def test_str_enum_validator():
    RequiredMode = Annotated[_SampleMode, str_enum_validator(_SampleMode)]
    OptionalMode = Annotated[_SampleMode | UnsetType, str_enum_validator(_SampleMode, allow_unset=True)]

    req_adapter = TypeAdapter(RequiredMode, config=DataInputModel.model_config)
    opt_adapter = TypeAdapter(OptionalMode, config=DataInputModel.model_config)

    assert req_adapter.validate_python(_SampleMode.FAST) is _SampleMode.FAST
    assert req_adapter.validate_python(" SAFE ") is _SampleMode.SAFE
    assert opt_adapter.validate_python(UNSET) is UNSET
    assert opt_adapter.validate_python("fast") is _SampleMode.FAST

    with pytest.raises(ValidationError, match="Unsupported value") as exc_info:
        opt_adapter.validate_python("unknown")
    assert len(exc_info.value.errors()) == 1
    with pytest.raises(ValidationError, match="Unsupported value"):
        req_adapter.validate_python("unknown")
    with pytest.raises(ValidationError, match="Must be a string"):
        req_adapter.validate_python(123)
    with pytest.raises(ValidationError, match="Must be a string"):
        req_adapter.validate_python(UNSET)

    SafeOnlyMode = Annotated[_SampleMode, str_enum_validator(_SampleMode, allowed=(_SampleMode.SAFE,))]
    safe_adapter = TypeAdapter(SafeOnlyMode, config=DataInputModel.model_config)
    assert safe_adapter.validate_python(_SampleMode.SAFE) is _SampleMode.SAFE
    assert safe_adapter.validate_python(" SAFE ") is _SampleMode.SAFE
    for bad_mode in (_SampleMode.FAST, "fast", "unknown", 123):
        with pytest.raises(ValidationError) as exc_info:
            safe_adapter.validate_python(bad_mode)
        msg = exc_info.value.errors()[0]["msg"]
        assert "safe" in msg
        if isinstance(bad_mode, int):
            assert msg.startswith("Value error, Must be a string (safe),")
        else:
            assert msg.endswith("Must be one of: safe")

    with pytest.raises(ValueError, match="allowed must contain at least one _SampleMode member"):
        str_enum_validator(_SampleMode, allowed=())


def test_unset_aware_snowflake_aliases():
    sf_adapter = TypeAdapter(UnsetOrSnowflakeId, config=DataInputModel.model_config)
    assert sf_adapter.validate_python(UNSET) is UNSET
    assert sf_adapter.validate_python(42) == 42
    assert sf_adapter.validate_python(" 99 ") == 99
    with pytest.raises(ValidationError) as exc_info:
        sf_adapter.validate_python(0)
    assert len(exc_info.value.errors()) == 1
    with pytest.raises(ValidationError) as exc_info_max:
        sf_adapter.validate_python(MAX_BIGINT + 1)
    assert len(exc_info_max.value.errors()) == 1

    null_sf_adapter = TypeAdapter(UnsetOrNullableSnowflakeId, config=DataInputModel.model_config)
    assert null_sf_adapter.validate_python(UNSET) is UNSET
    assert null_sf_adapter.validate_python(None) is None
    assert null_sf_adapter.validate_python(7) == 7
    with pytest.raises(ValidationError) as exc_info_null:
        null_sf_adapter.validate_python(-1)
    assert len(exc_info_null.value.errors()) == 1

    sfs_adapter = TypeAdapter(UnsetOrUniqueSnowflakes, config=DataInputModel.model_config)
    assert sfs_adapter.validate_python(UNSET) is UNSET
    assert sfs_adapter.validate_python([1, "1", 2]) == [1, 2]
    with pytest.raises(ValidationError) as exc_info_list:
        sfs_adapter.validate_python("123")
    assert len(exc_info_list.value.errors()) == 1
    with pytest.raises(ValidationError) as exc_info_item:
        sfs_adapter.validate_python([1, 0])
    assert len(exc_info_item.value.errors()) == 1

    sfs_tuple_adapter = TypeAdapter(UnsetOrUniqueSnowflakeTuple, config=DataInputModel.model_config)
    assert sfs_tuple_adapter.validate_python(UNSET) is UNSET
    parsed_tuple = sfs_tuple_adapter.validate_python([1, "1", 2])
    assert parsed_tuple == (1, 2)
    assert isinstance(parsed_tuple, tuple)
    assert sfs_tuple_adapter.validate_python((3, 3, "4")) == (3, 4)
    assert sfs_tuple_adapter.validate_python(n for n in (5, 5, 6)) == (5, 6)
    validated_set = sfs_tuple_adapter.validate_python({7, 8})
    assert isinstance(validated_set, tuple)
    assert len(validated_set) == 2
    for bad_tuple in ("123", b"123", {1: 2}, 123, [1, 0]):
        with pytest.raises(ValidationError) as exc_info_tuple:
            sfs_tuple_adapter.validate_python(bad_tuple)
        assert len(exc_info_tuple.value.errors()) == 1


def test_pydantic_models_enforce_strict_frozen_extra_forbid_and_from_attributes():
    class _StrictModel(DataInputModel):
        value: int

    model = _StrictModel(value=5)
    assert model.value == 5

    with pytest.raises(ValidationError):
        _StrictModel(value="5")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        _StrictModel(value=5, extra_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        model.value = 6

    class _AttrModel(FromAttributesInputModel):
        day: PlainDate
        count: NonNegativeBigInt

    parsed = _AttrModel.model_validate(SimpleNamespace(day=date(2026, 12, 19), count=0))
    assert parsed.day == date(2026, 12, 19)
    assert parsed.count == 0
    with pytest.raises(ValidationError):
        _AttrModel.model_validate(SimpleNamespace(day=datetime(2026, 12, 19, tzinfo=UTC), count=0))

    naive = datetime(2026, 12, 19, 6, 0, 0)
    assert CurrTimeInput(curr_time=naive).curr_time == datetime(2026, 12, 19, 6, 0, 0, tzinfo=UTC)
    with pytest.raises(ValidationError):
        CurrTimeInput(curr_time="2026-12-19T06:00:00Z")  # type: ignore[arg-type]


def test_pydantic_field_types():
    sf_adapter = TypeAdapter(SnowflakeId, config=DataInputModel.model_config)
    assert sf_adapter.validate_python(1) == 1
    assert sf_adapter.validate_python(" 99 ") == 99
    assert sf_adapter.validate_python(MAX_BIGINT) == MAX_BIGINT
    for bad_sf in (0, -1, MAX_BIGINT + 1, True, False, "", "abc", 1.5, None):
        with pytest.raises(ValidationError):
            sf_adapter.validate_python(bad_sf)

    sfs_adapter = TypeAdapter(UniqueSnowflakes, config=DataInputModel.model_config)
    assert sfs_adapter.validate_python([1, "1", 2, "3", 2]) == [1, 2, 3]
    for bad_sfs in ("123", b"123", {1: 2}, 123):
        with pytest.raises(ValidationError):
            sfs_adapter.validate_python(bad_sfs)

    sfs_tuple_adapter = TypeAdapter(UniqueSnowflakeTuple, config=DataInputModel.model_config)
    parsed_sfs_tuple = sfs_tuple_adapter.validate_python([1, "1", 2, "3", 2])
    assert parsed_sfs_tuple == (1, 2, 3)
    assert isinstance(parsed_sfs_tuple, tuple)
    assert sfs_tuple_adapter.validate_python((4, "4", 5)) == (4, 5)
    assert sfs_tuple_adapter.validate_python(n for n in (6, 6, 7)) == (6, 7)
    assert set(sfs_tuple_adapter.validate_python({8, 9})) == {8, 9}
    for bad_sfs in ("123", b"123", {1: 2}, 123, [1, 0]):
        with pytest.raises(ValidationError):
            sfs_tuple_adapter.validate_python(bad_sfs)

    uid = uuid4()
    uid_adapter = TypeAdapter(NormalizedUUID, config=DataInputModel.model_config)
    assert uid_adapter.validate_python(uid) == uid
    assert uid_adapter.validate_python(f"  {uid}  ") == uid
    assert uid_adapter.validate_python(uid.hex) == uid
    for bad_uid in (None, 123, "not-a-uuid"):
        with pytest.raises(ValidationError):
            uid_adapter.validate_python(bad_uid)

    name_adapter = TypeAdapter(NonEmptyStr, config=DataInputModel.model_config)
    assert name_adapter.validate_python("  ok  ") == "ok"
    for bad_name in ("", "   ", 123, None):
        with pytest.raises(ValidationError):
            name_adapter.validate_python(bad_name)

    src_adapter = TypeAdapter(SourceId, config=DataInputModel.model_config)
    assert src_adapter.validate_python(42) == "42"
    assert src_adapter.validate_python("  msg-1 ") == "msg-1"
    for bad_src in (True, 0, -1, MAX_BIGINT + 1, "", "   ", None):
        with pytest.raises(ValidationError):
            src_adapter.validate_python(bad_src)

    big_adapter = TypeAdapter(BigInt, config=DataInputModel.model_config)
    assert big_adapter.validate_python(MIN_BIGINT) == MIN_BIGINT
    assert big_adapter.validate_python(MAX_BIGINT) == MAX_BIGINT
    for bad_big in (MIN_BIGINT - 1, MAX_BIGINT + 1, True, "1"):
        with pytest.raises(ValidationError):
            big_adapter.validate_python(bad_big)

    non_neg_adapter = TypeAdapter(NonNegativeBigInt, config=DataInputModel.model_config)
    assert non_neg_adapter.validate_python(0) == 0
    assert non_neg_adapter.validate_python(MAX_BIGINT) == MAX_BIGINT
    for bad_non_neg in (-1, MAX_BIGINT + 1, True, False):
        with pytest.raises(ValidationError):
            non_neg_adapter.validate_python(bad_non_neg)

    pos_adapter = TypeAdapter(PositiveBigInt, config=DataInputModel.model_config)
    assert pos_adapter.validate_python(1) == 1
    for bad_pos in (0, -1, MAX_BIGINT + 1, True):
        with pytest.raises(ValidationError):
            pos_adapter.validate_python(bad_pos)

    td_adapter = TypeAdapter(PositiveTimedelta, config=DataInputModel.model_config)
    assert td_adapter.validate_python(timedelta(microseconds=1)) == timedelta(microseconds=1)
    for bad_td in (timedelta(0), timedelta(seconds=-1), 10):
        with pytest.raises(ValidationError):
            td_adapter.validate_python(bad_td)

    date_adapter = TypeAdapter(PlainDate, config=DataInputModel.model_config)
    assert date_adapter.validate_python(date(2026, 12, 19)) == date(2026, 12, 19)
    for bad_date in (datetime(2026, 12, 19, tzinfo=UTC), "2026-12-19", None):
        with pytest.raises(ValidationError):
            date_adapter.validate_python(bad_date)

    dt_adapter = TypeAdapter(UtcDatetime, config=DataInputModel.model_config)
    assert dt_adapter.validate_python(datetime(2026, 12, 19, 6, 0)) == datetime(2026, 12, 19, 6, 0, tzinfo=UTC)
    for bad_dt in (date(2026, 12, 19), "2026-12-19T06:00:00Z", None):
        with pytest.raises(ValidationError):
            dt_adapter.validate_python(bad_dt)

    emoji_adapter = TypeAdapter(NormalizedEmoji, config=DataInputModel.model_config)
    assert emoji_adapter.validate_python(" 👍 ") == "👍"
    assert emoji_adapter.validate_python(12345) == "12345"
    assert emoji_adapter.validate_python("0007") == "7"
    assert emoji_adapter.validate_python("<:star:000123>") == "123"
    assert emoji_adapter.validate_python("<a:wave:999>") == "999"
    for bad_emoji in (0, -1, MAX_BIGINT + 1, "<:bad:000>", "", "   ", ":star:", True, None):
        with pytest.raises(ValidationError):
            emoji_adapter.validate_python(bad_emoji)


def test_build_field_error():
    class _SampleFieldError(StrEnum):
        TOO_LONG = "sample_too_long"
        REQUIRED = "sample_required"

    with_context = build_field_error(
        error_type=_SampleFieldError.TOO_LONG,
        message_template="{field_name} must be at most {max_length} characters",
        context={"field_name": "alias", "max_length": 12},
    )
    assert with_context.type == "sample_too_long"
    assert with_context.message() == "alias must be at most 12 characters"

    without_context = build_field_error(
        error_type=_SampleFieldError.REQUIRED,
        message_template="field is required",
    )
    assert without_context.type == "sample_required"
    assert without_context.message() == "field is required"
