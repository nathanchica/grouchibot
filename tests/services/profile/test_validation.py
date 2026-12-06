import logging
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from services.profile.errors import ProfileError, ProfileErrorCode
from services.profile.validation import (
    MAX_BIO_LENGTH,
    MAX_IMAGE_BYTES,
    MAX_NICKNAME_LENGTH,
    is_supported_image_bytes,
    resolve_bio_update,
    resolve_image_update,
    resolve_nickname_update,
)

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"png-data"
VALID_JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-data"
VALID_GIF87 = b"GIF87a" + b"gif-data"
VALID_GIF89 = b"GIF89a" + b"gif-data"
VALID_WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"webp-data"


def _make_attachment(
    *,
    content_type: str | None = "image/png",
    size: int | None = None,
    data: bytes = VALID_PNG,
    read_error: Exception | None = None,
) -> MagicMock:
    attachment = MagicMock(spec=discord.Attachment)
    attachment.content_type = content_type
    attachment.size = len(data) if size is None else size
    if read_error is not None:
        attachment.read = AsyncMock(side_effect=read_error)
    else:
        attachment.read = AsyncMock(return_value=data)
    return attachment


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
def test_is_supported_image_bytes(data: bytes, expected: bool):
    assert is_supported_image_bytes(data=data) is expected


@pytest.mark.parametrize(
    ("content_type", "data"),
    [
        ("image/png", VALID_PNG),
        ("image/png; charset=utf-8", VALID_PNG),
        ("image/jpeg", VALID_JPEG),
        ("image/jpg", VALID_JPEG),
        ("image/gif", VALID_GIF89),
        ("image/webp", VALID_WEBP),
        (None, VALID_PNG),
    ],
)
async def test_resolve_image_update_accepts_valid_formats_and_whitespace_extra(
    content_type: str | None,
    data: bytes,
):
    attachment = _make_attachment(content_type=content_type, data=data)

    resolved = await resolve_image_update(
        attachments=[attachment],
        extra="   ",
        guild_id=111,
        field_name="avatar",
    )

    assert resolved == data
    attachment.read.assert_awaited_once()


async def test_resolve_image_update_accepts_exact_max_bytes():
    exact_png = VALID_PNG + b"x" * (MAX_IMAGE_BYTES - len(VALID_PNG))
    attachment = _make_attachment(content_type="image/png", data=exact_png)

    resolved = await resolve_image_update(
        attachments=[attachment],
        extra=None,
        guild_id=111,
        field_name="banner",
    )

    assert resolved == exact_png


@pytest.mark.parametrize("default_arg", ["default", " DEFAULT "])
async def test_resolve_image_update_directs_default_to_reset_command(default_arg: str):
    with pytest.raises(ProfileError) as exc_info:
        await resolve_image_update(
            attachments=[],
            extra=default_arg,
            guild_id=111,
            field_name="banner",
        )
    assert exc_info.value.code is ProfileErrorCode.IMAGE_USE_RESET
    assert exc_info.value.context.field_name == "banner"


@pytest.mark.parametrize("bad_extra", ["https://example.com/avatar.png", "something"])
async def test_resolve_image_update_rejects_links_and_extra_text(bad_extra: str):
    with pytest.raises(ProfileError) as exc_info:
        await resolve_image_update(
            attachments=[_make_attachment()],
            extra=bad_extra,
            guild_id=111,
            field_name="avatar",
        )
    assert exc_info.value.code is ProfileErrorCode.IMAGE_EXTRA_TEXT_NOT_SUPPORTED


async def test_resolve_image_update_rejects_missing_or_multiple_attachments():
    with pytest.raises(ProfileError) as missing_exc:
        await resolve_image_update(
            attachments=[],
            extra=None,
            guild_id=111,
            field_name="banner",
        )
    assert missing_exc.value.code is ProfileErrorCode.IMAGE_MISSING
    assert missing_exc.value.context.field_name == "banner"

    with pytest.raises(ProfileError) as multi_exc:
        await resolve_image_update(
            attachments=[_make_attachment(), _make_attachment()],
            extra=None,
            guild_id=111,
            field_name="avatar",
        )
    assert multi_exc.value.code is ProfileErrorCode.IMAGE_TOO_MANY


async def test_resolve_image_update_validates_type_size_download_and_magic_bytes(caplog: pytest.LogCaptureFixture):
    bad_type = _make_attachment(content_type="text/plain", data=b"hello")
    with pytest.raises(ProfileError) as type_exc:
        await resolve_image_update(attachments=[bad_type], extra=None, guild_id=111, field_name="avatar")
    assert type_exc.value.code is ProfileErrorCode.IMAGE_UNSUPPORTED_TYPE
    bad_type.read.assert_not_awaited()

    oversized_header = _make_attachment(content_type="image/png", size=MAX_IMAGE_BYTES + 1)
    with pytest.raises(ProfileError) as header_exc:
        await resolve_image_update(attachments=[oversized_header], extra=None, guild_id=111, field_name="avatar")
    assert header_exc.value.code is ProfileErrorCode.IMAGE_TOO_LARGE
    assert header_exc.value.context.max_bytes == MAX_IMAGE_BYTES
    oversized_header.read.assert_not_awaited()

    oversized_payload = _make_attachment(
        content_type="image/png",
        size=100,
        data=VALID_PNG + (b"x" * MAX_IMAGE_BYTES),
    )
    with pytest.raises(ProfileError) as payload_exc:
        await resolve_image_update(attachments=[oversized_payload], extra=None, guild_id=111, field_name="avatar")
    assert payload_exc.value.code is ProfileErrorCode.IMAGE_TOO_LARGE
    assert payload_exc.value.context.max_bytes == MAX_IMAGE_BYTES
    oversized_payload.read.assert_awaited_once()

    download_fail = _make_attachment(
        read_error=discord.HTTPException(MagicMock(status=502, reason="Bad Gateway"), "download failed")
    )
    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(ProfileError) as download_exc,
    ):
        await resolve_image_update(attachments=[download_fail], extra=None, guild_id=111, field_name="avatar")
    assert download_exc.value.code is ProfileErrorCode.IMAGE_DOWNLOAD_FAILED
    assert "Failed to download avatar attachment in server 111" in caplog.text

    spoofed = _make_attachment(content_type="image/png", data=b"not actually a png")
    with pytest.raises(ProfileError) as spoof_exc:
        await resolve_image_update(attachments=[spoofed], extra=None, guild_id=111, field_name="avatar")
    assert spoof_exc.value.code is ProfileErrorCode.IMAGE_INVALID_DATA


def test_resolve_nickname_update():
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


def test_resolve_bio_update():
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
