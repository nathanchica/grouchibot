import pytest

from domain.fame.constants import MAX_FAME_TARGETS, FameAction
from domain.fame.errors import FameError, FameErrorCode
from domain.fame.parser import extract_fame_check_target_id, extract_leading_fame_targets

TARGET_1_ID = 100000000000000001
TARGET_2_ID = 200000000000000002
ROLE_ID = 400000000000000001


@pytest.mark.parametrize(
    ("args", "expected_ids"),
    [
        (f"<@{TARGET_1_ID}>", [TARGET_1_ID]),
        (f"<@!{TARGET_1_ID}>", [TARGET_1_ID]),
        (f"<@{TARGET_1_ID}> <@{TARGET_2_ID}>", [TARGET_1_ID, TARGET_2_ID]),
        (f"<@{TARGET_1_ID}>, <@{TARGET_2_ID}> thanks!", [TARGET_1_ID, TARGET_2_ID]),
        (f"<@{TARGET_1_ID}> <@{TARGET_1_ID}>", [TARGET_1_ID]),
    ],
)
def test_extract_leading_fame_targets_valid_formats(args: str, expected_ids: list[int]) -> None:
    assert extract_leading_fame_targets(args=args, action="raise") == expected_ids


@pytest.mark.parametrize(
    ("action", "args", "expected_code"),
    [
        ("raise", None, FameErrorCode.PARSE_MISSING_TARGETS),
        ("drop", "   ", FameErrorCode.PARSE_MISSING_TARGETS),
        ("raise", "not a mention", FameErrorCode.PARSE_MISSING_TARGETS),
        ("raise", f"<@&{ROLE_ID}>", FameErrorCode.PARSE_ROLE_TARGET),
        ("raise", "@everyone", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        ("drop", "@here", FameErrorCode.PARSE_MASS_MENTION_TARGET),
    ],
)
def test_extract_leading_fame_targets_rejects_invalid_targets(
    action: FameAction,
    args: str | None,
    expected_code: FameErrorCode,
) -> None:
    with pytest.raises(FameError) as exc_info:
        extract_leading_fame_targets(args=args, action=action)
    assert exc_info.value.code is expected_code


def test_extract_leading_fame_targets_rejects_too_many_and_bad_action() -> None:
    too_many = " ".join(f"<@{100000000000000000 + idx}>" for idx in range(MAX_FAME_TARGETS + 1))
    with pytest.raises(FameError) as exc_info:
        extract_leading_fame_targets(args=too_many, action="raise")
    assert exc_info.value.code is FameErrorCode.PARSE_TOO_MANY_TARGETS
    assert exc_info.value.context.max_targets == MAX_FAME_TARGETS

    with pytest.raises(ValueError, match="Unsupported fame action"):
        extract_leading_fame_targets(args=f"<@{TARGET_1_ID}>", action="set")  # type: ignore[arg-type]


def test_extract_fame_check_target_id() -> None:
    assert extract_fame_check_target_id(args=f"<@{TARGET_1_ID}>") == TARGET_1_ID
    assert extract_fame_check_target_id(args=f"  <@!{TARGET_2_ID}>  ") == TARGET_2_ID

    for bad_args, expected_code in (
        (None, FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        ("alice", FameErrorCode.PARSE_MISSING_CHECK_TARGET),
        (f"<@&{ROLE_ID}>", FameErrorCode.PARSE_ROLE_TARGET),
        ("@everyone", FameErrorCode.PARSE_MASS_MENTION_TARGET),
        (f"<@{TARGET_1_ID}> <@{TARGET_2_ID}>", FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS),
        (f"<@{TARGET_1_ID}> extra", FameErrorCode.PARSE_INVALID_CHECK_USAGE),
    ):
        with pytest.raises(FameError) as exc_info:
            extract_fame_check_target_id(args=bad_args)
        assert exc_info.value.code is expected_code
