import logging
from collections.abc import Sequence

import discord

from domain.profile.constants import ALLOWED_IMAGE_CONTENT_TYPES, MAX_IMAGE_BYTES, ProfileImageField
from domain.profile.errors import ProfileError
from domain.profile.validation import is_supported_image_bytes

logger = logging.getLogger(__name__)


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
