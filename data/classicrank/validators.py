import re
import unicodedata
from collections.abc import Iterable
from dataclasses import fields
from typing import Annotated, Self

from pydantic import AfterValidator, BeforeValidator

from data.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
    CLASSICRANK_URL_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
)
from data.classicrank.types import ClassicRankCharacterUpsertInput
from data.common.validators import (
    BigInt,
    DataInputModel,
    NonNegativeBigInt,
    PositiveBigInt,
    UtcDatetime,
    normalize_nfc_name,
    normalize_nfc_name_key,
    normalize_single_line,
)

_WORLD_REGEX = re.compile(CLASSICRANK_WORLD_PATTERN)
_UNSAFE_URL_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})


def normalize_classicrank_world(*, world: str) -> str:
    """Validates and normalizes a ClassicRank world identifier."""
    if not isinstance(world, str):
        raise ValueError("world must be a string")
    normalized = world.strip().lower()
    if not normalized or len(normalized) > CLASSICRANK_WORLD_MAX_LENGTH or _WORLD_REGEX.fullmatch(normalized) is None:
        raise ValueError(
            f"world must match {CLASSICRANK_WORLD_PATTERN} and be at most {CLASSICRANK_WORLD_MAX_LENGTH} characters"
        )
    return normalized


def normalize_classicrank_character_name(*, name: str) -> str | None:
    """Strips unsafe chars, collapses whitespace, and NFC-normalizes a character name."""
    return normalize_nfc_name(name=name)


def normalize_classicrank_character_name_key(*, name: str) -> str:
    """Computes the case-insensitive NFC-normalized lookup key for a character name."""
    return normalize_nfc_name_key(name=name)


def _coerce_world(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("world must be a string")
    return normalize_classicrank_world(world=value)


def _coerce_character_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("name must be a string")
    normalized = normalize_classicrank_character_name(name=value)
    if normalized is None:
        raise ValueError(f"name must be between 1 and {CLASSICRANK_CHARACTER_NAME_MAX_LENGTH} characters")
    if len(normalized) > CLASSICRANK_CHARACTER_NAME_MAX_LENGTH:
        raise ValueError(f"name must be at most {CLASSICRANK_CHARACTER_NAME_MAX_LENGTH} characters")
    if (
        len(normalize_classicrank_character_name_key(name=normalized))
        > CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH
    ):
        raise ValueError(
            f"normalized name must be at most {CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH} characters"
        )
    return normalized


def _coerce_optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("value must be a string or None")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        return None
    if len(normalized) > CLASSICRANK_TEXT_FIELD_MAX_LENGTH:
        raise ValueError(f"value must be at most {CLASSICRANK_TEXT_FIELD_MAX_LENGTH} characters")
    return normalized


def _coerce_optional_http_url(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("url must be a string or None")
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > CLASSICRANK_URL_MAX_LENGTH or not stripped.startswith(("https://", "http://")):
        raise ValueError("url must be an http(s) URL within length limits")
    if any(ch.isspace() or unicodedata.category(ch) in _UNSAFE_URL_CATEGORIES for ch in stripped):
        raise ValueError("url must not contain whitespace or control characters")
    return stripped


def _coerce_names_iterable(value: object) -> list[object]:
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise ValueError("names must be an iterable of character names")
    return list(value)


def _dedupe_names_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for name in items:
        key = normalize_classicrank_character_name_key(name=name)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(name)
    return deduped


ClassicRankWorld = Annotated[str, BeforeValidator(_coerce_world)]
ClassicRankCharacterName = Annotated[str, BeforeValidator(_coerce_character_name)]
ClassicRankOptionalText = Annotated[str | None, BeforeValidator(_coerce_optional_text)]
ClassicRankOptionalUrl = Annotated[str | None, BeforeValidator(_coerce_optional_http_url)]
UniqueClassicRankCharacterNames = Annotated[
    list[ClassicRankCharacterName],
    BeforeValidator(_coerce_names_iterable),
    AfterValidator(_dedupe_names_preserve_order),
]


class GetClassicRankCharacterInput(DataInputModel):
    """Validated input parameters for fetching a single cached ClassicRank character."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    name: ClassicRankCharacterName
    use_cache: bool = True

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized lookup key for `name`."""
        return normalize_classicrank_character_name_key(name=self.name)


class GetClassicRankCharactersInput(DataInputModel):
    """Validated input parameters for fetching multiple cached ClassicRank characters."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    names: UniqueClassicRankCharacterNames
    use_cache: bool = True

    @property
    def normalized_names(self) -> list[str]:
        """Returns deduplicated case-insensitive NFC-normalized lookup keys."""
        return [normalize_classicrank_character_name_key(name=item) for item in self.names]


class DeleteClassicRankCharacterInput(DataInputModel):
    """Validated input parameters for deleting a persisted ClassicRank character snapshot."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    name: ClassicRankCharacterName

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized primary key component for `name`."""
        return normalize_classicrank_character_name_key(name=self.name)


class ValidatedClassicRankCharacterUpsert(DataInputModel):
    """Validated ClassicRank character snapshot fields ready for PostgreSQL upsert."""

    world: ClassicRankWorld
    name: ClassicRankCharacterName
    display_name: ClassicRankCharacterName
    level: NonNegativeBigInt
    fame: BigInt
    job: ClassicRankOptionalText = None
    job_tier: NonNegativeBigInt | None = None
    job_tier_label: ClassicRankOptionalText = None
    family: ClassicRankOptionalText = None
    overall_rank: PositiveBigInt | None = None
    job_rank: PositiveBigInt | None = None
    fame_rank: PositiveBigInt | None = None
    photo_url: ClassicRankOptionalUrl = None
    verified: bool | None = None
    last_checked: UtcDatetime | None = None
    level_updated: UtcDatetime | None = None
    profile_url: ClassicRankOptionalUrl = None
    source_as_of: UtcDatetime | None = None

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized primary key component for `name`."""
        return normalize_classicrank_character_name_key(name=self.name)

    @classmethod
    def from_upsert_input(cls, *, item: object) -> Self:
        """Validates a `ClassicRankCharacterUpsertInput` dataclass into a strict input model."""
        if not isinstance(item, ClassicRankCharacterUpsertInput):
            raise ValueError("record must be a ClassicRankCharacterUpsertInput")
        return cls(**{field.name: getattr(item, field.name) for field in fields(ClassicRankCharacterUpsertInput)})


def _coerce_upsert_records(value: object) -> list[ValidatedClassicRankCharacterUpsert]:
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise ValueError("records must be an iterable of ClassicRankCharacterUpsertInput")
    validated: list[ValidatedClassicRankCharacterUpsert] = []
    for item in value:
        if isinstance(item, ValidatedClassicRankCharacterUpsert):
            validated.append(item)
        else:
            validated.append(ValidatedClassicRankCharacterUpsert.from_upsert_input(item=item))
    return validated


def _dedupe_upsert_records_keep_last(
    items: list[ValidatedClassicRankCharacterUpsert],
) -> list[ValidatedClassicRankCharacterUpsert]:
    by_key: dict[tuple[str, str], ValidatedClassicRankCharacterUpsert] = {}
    for item in items:
        by_key[(item.world, item.normalized_name)] = item
    return list(by_key.values())


def _coerce_single_upsert_record(value: object) -> ValidatedClassicRankCharacterUpsert:
    if isinstance(value, ValidatedClassicRankCharacterUpsert):
        return value
    return ValidatedClassicRankCharacterUpsert.from_upsert_input(item=value)


class UpsertClassicRankCharacterInput(DataInputModel):
    """Validated input parameters for upserting a single ClassicRank character snapshot."""

    record: Annotated[ValidatedClassicRankCharacterUpsert, BeforeValidator(_coerce_single_upsert_record)]
    curr_time: UtcDatetime


class UpsertClassicRankCharactersInput(DataInputModel):
    """Validated and deduplicated input parameters for bulk-upserting ClassicRank character snapshots."""

    records: Annotated[
        list[ValidatedClassicRankCharacterUpsert],
        BeforeValidator(_coerce_upsert_records),
        AfterValidator(_dedupe_upsert_records_keep_last),
    ]
    curr_time: UtcDatetime
