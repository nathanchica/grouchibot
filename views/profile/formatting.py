from typing import assert_never

from services.profile.errors import ProfileError, ProfileErrorCode, ProfileErrorContext
from services.profile.validation import MAX_BIO_LENGTH, MAX_IMAGE_BYTES, MAX_NICKNAME_LENGTH


def _format_byte_limit(*, max_bytes: int) -> str:
    """Formats a byte limit cleanly in MB, KB, or bytes without truncating sub-MB values."""
    bytes_per_mb = 1024 * 1024
    if max_bytes >= bytes_per_mb:
        if max_bytes % bytes_per_mb == 0:
            return f"{max_bytes // bytes_per_mb} MB"
        formatted = f"{max_bytes / bytes_per_mb:.2f}".rstrip("0").rstrip(".")
        return f"{formatted} MB"
    if max_bytes >= 1024:
        if max_bytes % 1024 == 0:
            return f"{max_bytes // 1024} KB"
        formatted = f"{max_bytes / 1024:.2f}".rstrip("0").rstrip(".")
        return f"{formatted} KB"
    unit = "byte" if max_bytes == 1 else "bytes"
    return f"{max_bytes} {unit}"


def format_profile_error_message(*, error: ProfileError) -> str:
    """Formats a user-facing error message for profile command validation and download failures."""
    if (
        not isinstance(error, ProfileError)
        or not isinstance(error.code, ProfileErrorCode)
        or not isinstance(error.context, ProfileErrorContext)
    ):
        raise TypeError(f"Unsupported profile error: {type(error).__name__} ({getattr(error, 'code', None)!r})")

    ctx = error.context
    match error.code:
        case ProfileErrorCode.IMAGE_USE_RESET:
            return f"Use `profile reset {ctx.field_name}` to reset my {ctx.field_name} to the global default."
        case ProfileErrorCode.IMAGE_EXTRA_TEXT_NOT_SUPPORTED:
            return "Please attach a PNG, JPEG, GIF, or WEBP image (links and extra text are not supported)."
        case ProfileErrorCode.IMAGE_MISSING:
            return f"Please attach an image (PNG, JPEG, GIF, or WEBP) for my {ctx.field_name}."
        case ProfileErrorCode.IMAGE_TOO_MANY:
            return "Please attach only one image."
        case ProfileErrorCode.IMAGE_UNSUPPORTED_TYPE:
            return "Please attach a PNG, JPEG, GIF, or WEBP image."
        case ProfileErrorCode.IMAGE_TOO_LARGE:
            max_bytes = ctx.max_bytes if ctx.max_bytes is not None else MAX_IMAGE_BYTES
            return f"Image is too large (max {_format_byte_limit(max_bytes=max_bytes)})."
        case ProfileErrorCode.IMAGE_DOWNLOAD_FAILED:
            return "Failed to download the attached image. Please try again."
        case ProfileErrorCode.IMAGE_INVALID_DATA:
            return "Please attach a valid PNG, JPEG, GIF, or WEBP image."
        case ProfileErrorCode.NICKNAME_MISSING:
            max_len = ctx.max_length if ctx.max_length is not None else MAX_NICKNAME_LENGTH
            return f"Please provide a valid nickname (max {max_len} characters)."
        case ProfileErrorCode.NICKNAME_TOO_LONG:
            max_len = ctx.max_length if ctx.max_length is not None else MAX_NICKNAME_LENGTH
            return f"Nickname must be {max_len} characters or fewer."
        case ProfileErrorCode.BIO_MISSING:
            max_len = ctx.max_length if ctx.max_length is not None else MAX_BIO_LENGTH
            return f"Please provide a valid bio (max {max_len} characters)."
        case ProfileErrorCode.BIO_TOO_LONG:
            max_len = ctx.max_length if ctx.max_length is not None else MAX_BIO_LENGTH
            return f"Bio must be {max_len} characters or fewer."
        case _:
            assert_never(error.code)
