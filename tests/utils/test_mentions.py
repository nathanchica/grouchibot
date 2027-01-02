import pytest

from utils.mentions import (
    ExtractedUserMentions,
    UserMentionParseError,
    extract_leading_user_mention_id,
    extract_user_id,
    extract_user_mentions,
)


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("123456789012345", 123456789012345),
        ("  1234567890123456789012  ", 1234567890123456789012),
        ("<@12345678901234567>", 12345678901234567),
        ("<@!98765432109876543>", 98765432109876543),
        ("12345678901234", None),
        ("12345678901234567890123", None),
        ("<@&12345678901234567>", None),
        ("<#12345678901234567>", None),
        ("alice", None),
        ("", None),
    ],
)
def test_extract_user_id(token: str, expected: int | None) -> None:
    assert extract_user_id(token=token) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<@12345678901234567> add Hero", 12345678901234567),
        ("<@!98765432109876543> remove Hero", 98765432109876543),
        ("   <@12345678901234567>", 12345678901234567),
        ("<@12345678901234567>, add Hero", 12345678901234567),
        ("<@&12345678901234567> add Hero", None),
        ("<@foo add Hero", None),
        ("<@123 add Hero", None),
        ("add Hero", None),
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_extract_leading_user_mention_id(text: str | None, expected: int | None) -> None:
    assert extract_leading_user_mention_id(text=text) == expected


def test_extract_user_mentions_strict_and_trailing_modes() -> None:
    u1 = 100000000000000001
    u2 = 200000000000000002
    u3 = 300000000000000003
    role_id = 400000000000000001

    with pytest.raises(ValueError, match="max_targets must be positive"):
        extract_user_mentions(text=f"<@{u1}>", max_targets=0)

    # Strict multi-target mode deduplicates while preserving order.
    assert extract_user_mentions(
        text=f"  <@{u2}>, <@!{u1}> <@{u2}><@{u3}>  ",
        max_targets=3,
        allow_trailing=False,
    ) == ExtractedUserMentions(user_ids=(u2, u1, u3))

    for bad_strict, expected_reason in (
        (None, "missing"),
        ("   ", "missing"),
        ("alice", "missing"),
        (f", <@{u1}>", "missing"),
        (f"<@&{role_id}>", "role"),
        (f"<@{u1}> <@&{role_id}>", "role"),
        ("@everyone", "mass_mention"),
        (f"<@{u1}>, @here", "mass_mention"),
        (f"<@{u1}>,", "invalid_trailing"),
        (f"<@{u1}>, <@{u2}>,", "invalid_trailing"),
        (f"<@{u1}>,, <@{u2}>", "invalid_trailing"),
        (f"<@{u1}> extra", "invalid_trailing"),
    ):
        with pytest.raises(UserMentionParseError) as exc_info:
            extract_user_mentions(text=bad_strict, max_targets=5, allow_trailing=False)
        assert exc_info.value.reason == expected_reason

    with pytest.raises(UserMentionParseError) as too_many_exc:
        extract_user_mentions(text=f"<@{u1}> <@{u2}> <@{u3}>", max_targets=2, allow_trailing=False)
    assert too_many_exc.value.reason == "too_many"
    assert too_many_exc.value.max_targets == 2

    # max_targets=1 rejects duplicates and multiple mentions with reason="multiple".
    assert extract_user_mentions(text=f" <@!{u1}> ", max_targets=1, allow_trailing=False) == ExtractedUserMentions(
        user_ids=(u1,)
    )
    for multiple_input in (f"<@{u1}> <@{u2}>", f"<@{u1}>, <@{u1}>"):
        with pytest.raises(UserMentionParseError) as mult_exc:
            extract_user_mentions(text=multiple_input, max_targets=1, allow_trailing=False)
        assert mult_exc.value.reason == "multiple"

    # Leading-mention mode preserves trailing text and consumes separator before trailing text.
    assert extract_user_mentions(
        text=f"  <@{u1}>, <@{u2}>, thanks for carrying!",
        max_targets=5,
        allow_trailing=True,
    ) == ExtractedUserMentions(user_ids=(u1, u2), trailing_text="thanks for carrying!")
    assert extract_user_mentions(
        text=f"<@{u1}>,<@{u2}>,",
        max_targets=5,
        allow_trailing=True,
    ) == ExtractedUserMentions(user_ids=(u1, u2), trailing_text="")
    assert extract_user_mentions(
        text=f"<@{u1}> @everyone_squad gg",
        max_targets=5,
        allow_trailing=True,
    ) == ExtractedUserMentions(user_ids=(u1,), trailing_text="@everyone_squad gg")
