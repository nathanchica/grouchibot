import pytest

from utils.text import (
    InvalidUserMessageError,
    clean_multiline,
    contains_url_or_invite,
    format_english_list,
    has_visible_chars,
    normalize_http_url,
    normalize_multiline,
    normalize_nfc_name,
    normalize_nfc_name_key,
    normalize_single_line,
    normalize_user_message,
    strip_unsafe_chars,
)


def test_strip_unsafe_chars_drops_control_and_format_chars_but_keeps_zwj_and_whitespace() -> None:
    text = "hi\u200b\u202e\x00\x07\t\nthere\u200d!"

    assert strip_unsafe_chars(text=text) == "hi\t\nthere\u200d!"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  hello   world \n\t !  ", "hello world !"),
        ("\u200b\x00   \t\n ", None),
        ("   \u200b\u200d\n", None),
        ("\u0301\u0302", None),
        ("", None),
    ],
)
def test_normalize_single_line(raw: str, expected: str | None) -> None:
    assert normalize_single_line(text=raw) == expected


def test_normalize_multiline_preserves_internal_newlines_and_rejects_invisible_text() -> None:
    assert normalize_multiline(text=" \r\n line 1 \r\n\r line 2 \x00\u200b ") == "line 1 \n\n line 2"
    assert normalize_multiline(text="\n \u200b \r\n ") is None
    assert normalize_multiline(text="\r\n  \u200b\u200d  \n") is None
    assert normalize_multiline(text="\u0301") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("hello", True),
        ("👍", True),
        ("", False),
        ("   \t\n ", False),
        ("\u200b\u200d\x00", False),
        ("\u0301\u0302", False),
    ],
)
def test_has_visible_chars(text: str, expected: bool) -> None:
    assert has_visible_chars(text=text) is expected


def test_clean_multiline_normalizes_line_endings_and_preserves_outer_whitespace() -> None:
    assert clean_multiline(text="  line 1\r\nline 2\rline 3\x00\u200b\u200d  ") == "  line 1\nline 2\nline 3\u200d  "
    assert clean_multiline(text="\r\n \u200b \r") == "\n  \n"


def test_normalize_nfc_name_and_key() -> None:
    # NFC composition normalizes combining marks to a single code point.
    decomposed = "Cafe\u0301"
    composed = "Caf\u00e9"
    assert normalize_nfc_name(name=f"  {decomposed}  ") == composed
    assert normalize_nfc_name(name="   \u200b\x00  ") is None
    assert normalize_nfc_name(name="  a\u200b  b\t c ") == "a b c"
    assert normalize_nfc_name_key(name=decomposed) == normalize_nfc_name_key(name=composed.upper())


@pytest.mark.parametrize(
    ("url", "max_length", "expected"),
    [
        ("  https://example.com/path?a=1  ", 100, "https://example.com/path?a=1"),
        ("http://example.com", 18, "http://example.com"),
        ("", 20, None),
        ("   ", 20, None),
        ("ftp://example.com", 20, None),
        ("javascript:alert(1)", 20, None),
        ("https://example.com/too-long", 20, None),
        ("https://example.com/has space", 50, None),
        ("https://example.com/\tpath", 50, None),
        ("https://example.com/\u200bpath", 50, None),
        ("https://example.com/\x00path", 50, None),
        ("https://example.com/\ud800path", 50, None),
    ],
)
def test_normalize_http_url(url: str, max_length: int, expected: str | None) -> None:
    assert normalize_http_url(url=url, max_length=max_length) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("visit https://example.com", True),
        ("check HTTP://example.org/path", True),
        ("join discord.gg/abc123", True),
        ("invite https://discord.com/invite/xyz", True),
        ("legacy DISCORDAPP.COM/INVITE/xyz", True),
        ("plain message without links", False),
        ("discord.com/channels/1/2/3 is not matched without scheme", False),
    ],
)
def test_contains_url_or_invite(text: str, expected: bool) -> None:
    assert contains_url_or_invite(text=text) is expected


def test_normalize_user_message_accepts_valid_and_blank_inputs() -> None:
    assert normalize_user_message(message=None, max_length=50) is None
    assert normalize_user_message(message="   \u200b\n ", max_length=50) is None
    assert normalize_user_message(message="  hello\u200b\nworld  ", max_length=50) == "hello world"


def test_normalize_user_message_raises_for_too_long_and_urls() -> None:
    with pytest.raises(InvalidUserMessageError) as long_exc:
        normalize_user_message(message="abcdef", max_length=5)

    assert long_exc.value.reason == "too_long"
    assert long_exc.value.max_length == 5

    with pytest.raises(InvalidUserMessageError) as url_exc:
        normalize_user_message(message="join discord.gg/grouch", max_length=100)

    assert url_exc.value.reason == "contains_url_or_invite"
    assert url_exc.value.max_length == 100


def test_format_english_list() -> None:
    assert format_english_list(items=["one"]) == "one"
    assert format_english_list(items=["one", "two"]) == "one and two"
    assert format_english_list(items=["one", "two", "three"]) == "one, two, and three"

    with pytest.raises(ValueError, match="at least one item"):
        format_english_list(items=[])
