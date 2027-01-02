"""Pure image magic-byte and text validation helpers for bot profile updates."""

from typing import Final

from domain.profile.constants import MAX_BIO_LENGTH, MAX_NICKNAME_LENGTH
from domain.profile.errors import ProfileError
from utils.text import normalize_multiline, normalize_single_line

_PNG_SIGNATURE: Final[bytes] = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE: Final[bytes] = b"\xff\xd8\xff"
_GIF_SIGNATURES: Final[tuple[bytes, ...]] = (b"GIF87a", b"GIF89a")
_RIFF_SIGNATURE: Final[bytes] = b"RIFF"
_WEBP_SIGNATURE: Final[bytes] = b"WEBP"
_WEBP_SIGNATURE_START: Final[int] = 8
_WEBP_SIGNATURE_END: Final[int] = 12


def is_supported_image_bytes(*, data: bytes) -> bool:
    """Returns True if data starts with PNG, JPEG, GIF, or WEBP magic bytes."""
    if data.startswith(_PNG_SIGNATURE):
        return True
    if data.startswith(_JPEG_SIGNATURE):
        return True
    if data.startswith(_GIF_SIGNATURES):
        return True
    return data.startswith(_RIFF_SIGNATURE) and data[_WEBP_SIGNATURE_START:_WEBP_SIGNATURE_END] == _WEBP_SIGNATURE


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
