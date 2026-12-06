import logging
from collections.abc import Sequence
from typing import Final

import discord

from services.profile.errors import ProfileError, ProfileImageField
from utils.text import normalize_multiline, normalize_single_line

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES: Final[int] = 10 * 1024 * 1024
MAX_NICKNAME_LENGTH: Final[int] = 32
MAX_BIO_LENGTH: Final[int] = 190
ALLOWED_IMAGE_CONTENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
    }
)


def is_supported_image_bytes(*, data: bytes) -> bool:
    """Returns True if data starts with PNG, JPEG, GIF, or WEBP magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    return data.startswith(b"RIFF") and data[8:12] == b"WEBP"


async def resolve_image_update(
    *,
    attachments: Sequence[discord.Attachment],
    extra: str | None,
    guild_id: int,
    field_name: ProfileImageField,
) -> bytes:
    """Validates and reads an attached image for `profile set avatar` or `profile set banner`.

    Raises `ProfileError` on validation or download failure.
    """
    normalized_extra = extra.strip() if extra else ""
    if normalized_extra.lower() == "default":
        raise ProfileError.image_use_reset(field_name=field_name)

    if normalized_extra:
        raise ProfileError.image_extra_text_not_supported()

    if not attachments:
        raise ProfileError.image_missing(field_name=field_name)

    if len(attachments) > 1:
        raise ProfileError.image_too_many()

    attachment = attachments[0]
    content_type = (attachment.content_type or "").split(";", 1)[0].strip().lower()
    if content_type and content_type not in ALLOWED_IMAGE_CONTENT_TYPES:
        raise ProfileError.image_unsupported_type()

    if attachment.size > MAX_IMAGE_BYTES:
        raise ProfileError.image_too_large(max_bytes=MAX_IMAGE_BYTES)

    try:
        image_bytes = await attachment.read()
    except discord.HTTPException as err:
        logger.warning("Failed to download %s attachment in server %s", field_name, guild_id, exc_info=True)
        raise ProfileError.image_download_failed() from err

    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise ProfileError.image_too_large(max_bytes=MAX_IMAGE_BYTES)

    if not is_supported_image_bytes(data=image_bytes):
        raise ProfileError.image_invalid_data()

    return image_bytes


def resolve_nickname_update(*, nickname: str | None) -> str:
    """Validates and normalizes `profile set nick` input, raising `ProfileError` when invalid."""
    normalized_nick = normalize_single_line(text=nickname) if nickname is not None else None
    if normalized_nick is None:
        raise ProfileError.nickname_missing(max_length=MAX_NICKNAME_LENGTH)

    if len(normalized_nick) > MAX_NICKNAME_LENGTH:
        raise ProfileError.nickname_too_long(max_length=MAX_NICKNAME_LENGTH)

    return normalized_nick


def resolve_bio_update(*, bio: str | None) -> str:
    """Validates and normalizes `profile set bio` input, raising `ProfileError` when invalid."""
    normalized_bio = normalize_multiline(text=bio) if bio is not None else None
    if normalized_bio is None:
        raise ProfileError.bio_missing(max_length=MAX_BIO_LENGTH)

    if len(normalized_bio) > MAX_BIO_LENGTH:
        raise ProfileError.bio_too_long(max_length=MAX_BIO_LENGTH)

    return normalized_bio
