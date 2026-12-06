import pytest

from services.errors import AdminPermissionError
from services.profile.errors import ProfileError, ProfileErrorCode
from services.profile.validation import MAX_BIO_LENGTH, MAX_IMAGE_BYTES, MAX_NICKNAME_LENGTH
from views.profile.formatting import format_profile_error_message

_PROFILE_ERROR_FORMAT_CASES: list[tuple[ProfileError, str]] = [
    (
        ProfileError.image_use_reset(field_name="avatar"),
        "Use `profile reset avatar` to reset my avatar to the global default.",
    ),
    (
        ProfileError.image_use_reset(field_name="banner"),
        "Use `profile reset banner` to reset my banner to the global default.",
    ),
    (
        ProfileError.image_extra_text_not_supported(),
        "Please attach a PNG, JPEG, GIF, or WEBP image (links and extra text are not supported).",
    ),
    (
        ProfileError.image_missing(field_name="banner"),
        "Please attach an image (PNG, JPEG, GIF, or WEBP) for my banner.",
    ),
    (ProfileError.image_too_many(), "Please attach only one image."),
    (ProfileError.image_unsupported_type(), "Please attach a PNG, JPEG, GIF, or WEBP image."),
    (ProfileError.image_too_large(max_bytes=MAX_IMAGE_BYTES), "Image is too large (max 10 MB)."),
    (ProfileError.image_too_large(max_bytes=1536 * 1024), "Image is too large (max 1.5 MB)."),
    (ProfileError.image_too_large(max_bytes=512 * 1024), "Image is too large (max 512 KB)."),
    (ProfileError.image_too_large(max_bytes=500), "Image is too large (max 500 bytes)."),
    (
        ProfileError.image_download_failed(),
        "Failed to download the attached image. Please try again.",
    ),
    (
        ProfileError.image_invalid_data(),
        "Please attach a valid PNG, JPEG, GIF, or WEBP image.",
    ),
    (
        ProfileError.nickname_missing(max_length=MAX_NICKNAME_LENGTH),
        f"Please provide a valid nickname (max {MAX_NICKNAME_LENGTH} characters).",
    ),
    (
        ProfileError.nickname_too_long(max_length=MAX_NICKNAME_LENGTH),
        f"Nickname must be {MAX_NICKNAME_LENGTH} characters or fewer.",
    ),
    (
        ProfileError.bio_missing(max_length=MAX_BIO_LENGTH),
        f"Please provide a valid bio (max {MAX_BIO_LENGTH} characters).",
    ),
    (
        ProfileError.bio_too_long(max_length=MAX_BIO_LENGTH),
        f"Bio must be {MAX_BIO_LENGTH} characters or fewer.",
    ),
]


@pytest.mark.parametrize(("error", "expected"), _PROFILE_ERROR_FORMAT_CASES)
def test_format_profile_error_message_covers_all_codes(error: ProfileError, expected: str) -> None:
    assert format_profile_error_message(error=error) == expected


def test_format_profile_error_message_covers_every_enum_code() -> None:
    assert {error.code for error, _ in _PROFILE_ERROR_FORMAT_CASES} == set(ProfileErrorCode)


def test_format_profile_error_message_rejects_unsupported_errors() -> None:
    with pytest.raises(TypeError, match="Unsupported profile error"):
        format_profile_error_message(error=AdminPermissionError())  # type: ignore[arg-type]
