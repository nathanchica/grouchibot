"""Pure constants and field types for bot profile updates."""

from typing import Final, Literal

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

ProfileImageField = Literal["avatar", "banner"]
