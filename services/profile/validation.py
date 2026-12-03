import logging
from collections.abc import Sequence
from typing import Final, Literal

import discord

from services.profile.errors import ProfileInputError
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
    field_name: Literal["avatar", "banner"],
) -> bytes:
    """Validates and reads an attached image for `profile set avatar` or `profile set banner`.

    Raises `ProfileInputError` with a user-facing message on validation or download failure.
    """
    normalized_extra = extra.strip() if extra else ""
    if normalized_extra.lower() == "default":
        raise ProfileInputError(f"Use `profile reset {field_name}` to reset my {field_name} to the global default.")

    if normalized_extra:
        raise ProfileInputError(
            "Please attach a PNG, JPEG, GIF, or WEBP image (links and extra text are not supported)."
        )

    if not attachments:
        raise ProfileInputError(f"Please attach an image (PNG, JPEG, GIF, or WEBP) for my {field_name}.")

    if len(attachments) > 1:
        raise ProfileInputError("Please attach only one image.")

    attachment = attachments[0]
    content_type = (attachment.content_type or "").split(";", 1)[0].strip().lower()
    if content_type and content_type not in ALLOWED_IMAGE_CONTENT_TYPES:
        raise ProfileInputError("Please attach a PNG, JPEG, GIF, or WEBP image.")

    if attachment.size > MAX_IMAGE_BYTES:
        raise ProfileInputError("Image is too large (max 10 MB).")

    try:
        image_bytes = await attachment.read()
    except discord.HTTPException as err:
        logger.warning("Failed to download %s attachment in server %s", field_name, guild_id, exc_info=True)
        raise ProfileInputError("Failed to download the attached image. Please try again.") from err

    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise ProfileInputError("Image is too large (max 10 MB).")

    if not is_supported_image_bytes(data=image_bytes):
        raise ProfileInputError("Please attach a valid PNG, JPEG, GIF, or WEBP image.")

    return image_bytes


def resolve_nickname_update(*, nickname: str | None) -> str:
    """Validates and normalizes `profile set nick` input.

    Raises `ProfileInputError` with a user-facing message on invalid input.
    """
    normalized_nick = normalize_single_line(text=nickname) if nickname is not None else None
    if normalized_nick is None:
        raise ProfileInputError(f"Please provide a valid nickname (max {MAX_NICKNAME_LENGTH} characters).")

    if len(normalized_nick) > MAX_NICKNAME_LENGTH:
        raise ProfileInputError(f"Nickname must be {MAX_NICKNAME_LENGTH} characters or fewer.")

    return normalized_nick


def resolve_bio_update(*, bio: str | None) -> str:
    """Validates and normalizes `profile set bio` input.

    Raises `ProfileInputError` with a user-facing message on invalid input.
    """
    normalized_bio = normalize_multiline(text=bio) if bio is not None else None
    if normalized_bio is None:
        raise ProfileInputError(f"Please provide a valid bio (max {MAX_BIO_LENGTH} characters).")

    if len(normalized_bio) > MAX_BIO_LENGTH:
        raise ProfileInputError(f"Bio must be {MAX_BIO_LENGTH} characters or fewer.")

    return normalized_bio
