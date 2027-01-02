"""Domain error types and codes for bot profile validation."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from domain.errors import DomainError
from domain.profile.constants import ProfileImageField


class ProfileErrorCode(StrEnum):
    """Domain-specific error codes for the profile feature."""

    IMAGE_USE_RESET = "profile_image_use_reset"
    IMAGE_EXTRA_TEXT_NOT_SUPPORTED = "profile_image_extra_text_not_supported"
    IMAGE_MISSING = "profile_image_missing"
    IMAGE_TOO_MANY = "profile_image_too_many"
    IMAGE_UNSUPPORTED_TYPE = "profile_image_unsupported_type"
    IMAGE_TOO_LARGE = "profile_image_too_large"
    IMAGE_DOWNLOAD_FAILED = "profile_image_download_failed"
    IMAGE_INVALID_DATA = "profile_image_invalid_data"
    NICKNAME_MISSING = "profile_nickname_missing"
    NICKNAME_TOO_LONG = "profile_nickname_too_long"
    BIO_MISSING = "profile_bio_missing"
    BIO_TOO_LONG = "profile_bio_too_long"


@dataclass(frozen=True, slots=True)
class ProfileErrorContext:
    """Structured metadata attached to profile validation errors."""

    field_name: ProfileImageField | None = None
    max_length: int | None = None
    max_bytes: int | None = None


class ProfileError(DomainError[ProfileErrorCode, ProfileErrorContext]):
    """Validation exception for profile command arguments and attachments."""

    @classmethod
    def image_use_reset(cls, *, field_name: ProfileImageField) -> Self:
        return cls(
            code=ProfileErrorCode.IMAGE_USE_RESET,
            context=ProfileErrorContext(field_name=field_name),
        )

    @classmethod
    def image_extra_text_not_supported(cls) -> Self:
        return cls(
            code=ProfileErrorCode.IMAGE_EXTRA_TEXT_NOT_SUPPORTED,
            context=ProfileErrorContext(),
        )

    @classmethod
    def image_missing(cls, *, field_name: ProfileImageField) -> Self:
        return cls(
            code=ProfileErrorCode.IMAGE_MISSING,
            context=ProfileErrorContext(field_name=field_name),
        )

    @classmethod
    def image_too_many(cls) -> Self:
        return cls(
            code=ProfileErrorCode.IMAGE_TOO_MANY,
            context=ProfileErrorContext(),
        )

    @classmethod
    def image_unsupported_type(cls) -> Self:
        return cls(
            code=ProfileErrorCode.IMAGE_UNSUPPORTED_TYPE,
            context=ProfileErrorContext(),
        )

    @classmethod
    def image_too_large(cls, *, max_bytes: int) -> Self:
        return cls(
            code=ProfileErrorCode.IMAGE_TOO_LARGE,
            context=ProfileErrorContext(max_bytes=max_bytes),
        )

    @classmethod
    def image_download_failed(cls) -> Self:
        return cls(
            code=ProfileErrorCode.IMAGE_DOWNLOAD_FAILED,
            context=ProfileErrorContext(),
        )

    @classmethod
    def image_invalid_data(cls) -> Self:
        return cls(
            code=ProfileErrorCode.IMAGE_INVALID_DATA,
            context=ProfileErrorContext(),
        )

    @classmethod
    def nickname_missing(cls, *, max_length: int) -> Self:
        return cls(
            code=ProfileErrorCode.NICKNAME_MISSING,
            context=ProfileErrorContext(max_length=max_length),
        )

    @classmethod
    def nickname_too_long(cls, *, max_length: int) -> Self:
        return cls(
            code=ProfileErrorCode.NICKNAME_TOO_LONG,
            context=ProfileErrorContext(max_length=max_length),
        )

    @classmethod
    def bio_missing(cls, *, max_length: int) -> Self:
        return cls(
            code=ProfileErrorCode.BIO_MISSING,
            context=ProfileErrorContext(max_length=max_length),
        )

    @classmethod
    def bio_too_long(cls, *, max_length: int) -> Self:
        return cls(
            code=ProfileErrorCode.BIO_TOO_LONG,
            context=ProfileErrorContext(max_length=max_length),
        )
