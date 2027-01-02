import pytest

from domain.profile.constants import MAX_BIO_LENGTH, MAX_NICKNAME_LENGTH
from domain.profile.errors import ProfileError, ProfileErrorCode
from domain.profile.validation import (
    is_supported_image_bytes,
    resolve_bio_update,
    resolve_nickname_update,
)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"png-data"
VALID_JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-data"
VALID_GIF87 = b"GIF87a" + b"gif-data"
VALID_GIF89 = b"GIF89a" + b"gif-data"
VALID_WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"webp-data"


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (VALID_PNG, True),
        (VALID_JPEG, True),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", True),
        (VALID_GIF87, True),
        (VALID_GIF89, True),
        (VALID_WEBP, True),
        (b"", False),
        (b"not an image", False),
        (b"\x00\x00\x00\x00\x00\x00JFIF", False),
        (b"\x00\x00\x00\x00\x00\x00Exif", False),
        (b"RIFF1234", False),
        (b"RIFF1234WAVE", False),
    ],
)
def test_is_supported_image_bytes(data: bytes, expected: bool) -> None:
    assert is_supported_image_bytes(data=data) is expected


def test_resolve_nickname_update() -> None:
    assert resolve_nickname_update(nickname="  Cool   *Bot*  ") == "Cool *Bot*"
    assert resolve_nickname_update(nickname="default") == "default"
    assert resolve_nickname_update(nickname="a" * MAX_NICKNAME_LENGTH) == "a" * MAX_NICKNAME_LENGTH

    for bad_nick in (None, "", "   ", "\u200b"):
        with pytest.raises(ProfileError) as exc_info:
            resolve_nickname_update(nickname=bad_nick)
        assert exc_info.value.code is ProfileErrorCode.NICKNAME_MISSING
        assert exc_info.value.context.max_length == MAX_NICKNAME_LENGTH

    with pytest.raises(ProfileError) as long_exc:
        resolve_nickname_update(nickname="a" * (MAX_NICKNAME_LENGTH + 1))
    assert long_exc.value.code is ProfileErrorCode.NICKNAME_TOO_LONG
    assert long_exc.value.context.max_length == MAX_NICKNAME_LENGTH


def test_resolve_bio_update() -> None:
    assert resolve_bio_update(bio="  Line 1\r\nLine 2\x00  ") == "Line 1\nLine 2"
    assert resolve_bio_update(bio="default") == "default"
    assert resolve_bio_update(bio="a" * MAX_BIO_LENGTH) == "a" * MAX_BIO_LENGTH

    for bad_bio in (None, "", "  \n\t ", "\u200b\n\u200d"):
        with pytest.raises(ProfileError) as exc_info:
            resolve_bio_update(bio=bad_bio)
        assert exc_info.value.code is ProfileErrorCode.BIO_MISSING
        assert exc_info.value.context.max_length == MAX_BIO_LENGTH

    with pytest.raises(ProfileError) as long_exc:
        resolve_bio_update(bio="a" * (MAX_BIO_LENGTH + 1))
    assert long_exc.value.code is ProfileErrorCode.BIO_TOO_LONG
    assert long_exc.value.context.max_length == MAX_BIO_LENGTH
