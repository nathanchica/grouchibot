import re
from collections.abc import Iterable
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
from data.classicrank.types import ClassicRankCharacter
from data.common.validators import (
    BigInt,
    DataInputModel,
    NonNegativeBigInt,
    PlainDate,
    PositiveBigInt,
    SnowflakeId,
    UtcDatetime,
    normalize_http_url,
    normalize_nfc_name,
    normalize_nfc_name_key,
    normalize_single_line,
)

_WORLD_REGEX = re.compile(CLASSICRANK_WORLD_PATTERN)
_CHARACTER_FIELDS: tuple[str, ...] = (
    "world",
    "name",
    "display_name",
    "level",
    "fame",
    "job",
    "job_tier",
    "job_tier_label",
    "family",
    "overall_rank",
    "job_rank",
    "fame_rank",
    "photo_url",
    "verified",
    "last_checked",
    "level_updated",
    "profile_url",
)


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


def normalize_bounded_classicrank_name(*, name: str) -> str | None:
    """Normalizes a character name and returns `None` if empty or exceeding ClassicRank length bounds."""
    normalized = normalize_classicrank_character_name(name=name)
    if (
        normalized is None
        or len(normalized) > CLASSICRANK_CHARACTER_NAME_MAX_LENGTH
        or len(normalize_classicrank_character_name_key(name=normalized))
        > CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH
    ):
        return None
    return normalized


def normalize_classicrank_text(
    *,
    text: str,
    max_length: int = CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
) -> str | None:
    """Normalizes single-line ClassicRank text metadata, returning `None` if empty or over `max_length`."""
    normalized = normalize_single_line(text=text)
    if normalized is None or len(normalized) > max_length:
        return None
    return normalized


def _coerce_world(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("world must be a string")
    return normalize_classicrank_world(world=value)


def _coerce_character_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("name must be a string")
    normalized = normalize_bounded_classicrank_name(name=value)
    if normalized is None:
        raise ValueError(f"name must be valid and at most {CLASSICRANK_CHARACTER_NAME_MAX_LENGTH} characters")
    return normalized


def _coerce_optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("value must be a string or None")
    stripped = normalize_single_line(text=value)
    if stripped is None:
        return None
    if len(stripped) > CLASSICRANK_TEXT_FIELD_MAX_LENGTH:
        raise ValueError(f"value must be at most {CLASSICRANK_TEXT_FIELD_MAX_LENGTH} characters")
    return stripped


def _coerce_optional_http_url(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("url must be a string or None")
    if not value.strip():
        return None
    normalized = normalize_http_url(url=value, max_length=CLASSICRANK_URL_MAX_LENGTH)
    if normalized is None:
        raise ValueError("url must be a valid http(s) URL within length limits")
    return normalized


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


def _coerce_normalized_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("normalized_name must be a string")
    cleaned = normalize_classicrank_character_name(name=value)
    if cleaned is None:
        raise ValueError("normalized_name must be a non-empty character name")
    key = normalize_classicrank_character_name_key(name=cleaned)
    if len(key) > CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH:
        raise ValueError(
            f"normalized_name must be at most {CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH} characters"
        )
    return key


def _dedupe_normalized_names_preserve_order(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


ClassicRankWorld = Annotated[str, BeforeValidator(_coerce_world)]
ClassicRankCharacterName = Annotated[str, BeforeValidator(_coerce_character_name)]
ClassicRankNormalizedName = Annotated[str, BeforeValidator(_coerce_normalized_name)]
ClassicRankOptionalText = Annotated[str | None, BeforeValidator(_coerce_optional_text)]
ClassicRankOptionalUrl = Annotated[str | None, BeforeValidator(_coerce_optional_http_url)]
UniqueClassicRankCharacterNames = Annotated[
    list[ClassicRankCharacterName],
    BeforeValidator(_coerce_names_iterable),
    AfterValidator(_dedupe_names_preserve_order),
]
UniqueClassicRankNormalizedNames = Annotated[
    list[ClassicRankNormalizedName],
    BeforeValidator(_coerce_names_iterable),
    AfterValidator(_dedupe_normalized_names_preserve_order),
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


class DeleteClassicRankCharactersInput(DataInputModel):
    """Validated input parameters for deleting multiple persisted ClassicRank character snapshots."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    names: UniqueClassicRankCharacterNames

    @property
    def normalized_names(self) -> list[str]:
        """Returns deduplicated case-insensitive NFC-normalized primary key components."""
        return [normalize_classicrank_character_name_key(name=item) for item in self.names]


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

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized primary key component for `name`."""
        return normalize_classicrank_character_name_key(name=self.name)

    @classmethod
    def from_character(cls, *, item: object) -> Self:
        """Validates a `ClassicRankCharacter` dataclass into a strict input model."""
        if not isinstance(item, ClassicRankCharacter):
            raise ValueError("character must be a ClassicRankCharacter")
        return cls(**{field_name: getattr(item, field_name) for field_name in _CHARACTER_FIELDS})


def _coerce_upsert_characters(value: object) -> list[ValidatedClassicRankCharacterUpsert]:
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise ValueError("characters must be an iterable of ClassicRankCharacter")
    validated: list[ValidatedClassicRankCharacterUpsert] = []
    for item in value:
        if isinstance(item, ValidatedClassicRankCharacterUpsert):
            validated.append(item)
        else:
            validated.append(ValidatedClassicRankCharacterUpsert.from_character(item=item))
    return validated


def _dedupe_characters_by_key(
    items: list[ValidatedClassicRankCharacterUpsert],
    *,
    keep_last: bool,
) -> list[ValidatedClassicRankCharacterUpsert]:
    by_key: dict[tuple[str, str], ValidatedClassicRankCharacterUpsert] = {}
    for item in items:
        key = (item.world, item.normalized_name)
        if keep_last or key not in by_key:
            by_key[key] = item
    return list(by_key.values())


def _dedupe_upsert_characters_keep_last(
    items: list[ValidatedClassicRankCharacterUpsert],
) -> list[ValidatedClassicRankCharacterUpsert]:
    return _dedupe_characters_by_key(items, keep_last=True)


def _dedupe_characters_keep_first(
    items: list[ValidatedClassicRankCharacterUpsert],
) -> list[ValidatedClassicRankCharacterUpsert]:
    return _dedupe_characters_by_key(items, keep_last=False)


def _coerce_single_upsert_character(value: object) -> ValidatedClassicRankCharacterUpsert:
    if isinstance(value, ValidatedClassicRankCharacterUpsert):
        return value
    return ValidatedClassicRankCharacterUpsert.from_character(item=value)


class UpsertClassicRankCharacterInput(DataInputModel):
    """Validated input parameters for upserting a single ClassicRank character snapshot."""

    character: Annotated[ValidatedClassicRankCharacterUpsert, BeforeValidator(_coerce_single_upsert_character)]
    curr_time: UtcDatetime
    source_as_of: UtcDatetime | None = None


class UpsertClassicRankCharactersInput(DataInputModel):
    """Validated and deduplicated input parameters for bulk-upserting ClassicRank character snapshots."""

    characters: Annotated[
        list[ValidatedClassicRankCharacterUpsert],
        BeforeValidator(_coerce_upsert_characters),
        AfterValidator(_dedupe_upsert_characters_keep_last),
    ]
    curr_time: UtcDatetime
    source_as_of: UtcDatetime | None = None


class GetClassicRankDailyHistoryForDayInput(DataInputModel):
    """Validated input parameters for fetching daily character snapshots for a UTC day."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    normalized_names: UniqueClassicRankNormalizedNames
    utc_day: PlainDate


class GetLatestPriorClassicRankHistoryInput(DataInputModel):
    """Validated input parameters for fetching each character's latest prior daily snapshot."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    normalized_names: UniqueClassicRankNormalizedNames
    before_day: PlainDate


class GetDailyLevelupPostServerIdsInput(DataInputModel):
    """Validated input parameters for fetching servers that recorded a daily level-up post."""

    utc_day: PlainDate


class UpsertClassicRankDailyHistoryInput(DataInputModel):
    """Validated and deduplicated input parameters for upserting daily character history snapshots."""

    snapshots: Annotated[
        list[ValidatedClassicRankCharacterUpsert],
        BeforeValidator(_coerce_upsert_characters),
        AfterValidator(_dedupe_upsert_characters_keep_last),
    ]
    utc_day: PlainDate
    recorded_at: UtcDatetime


class CreateClassicRankDailyHistoriesInput(DataInputModel):
    """Validated and deduplicated input parameters for inserting missing daily character history snapshots."""

    snapshots: Annotated[
        list[ValidatedClassicRankCharacterUpsert],
        BeforeValidator(_coerce_upsert_characters),
        AfterValidator(_dedupe_characters_keep_first),
    ]
    utc_day: PlainDate
    recorded_at: UtcDatetime


class CreateClassicRankDailyHistoryInput(DataInputModel):
    """Validated input parameters for creating an initial daily character history snapshot."""

    snapshot: Annotated[ValidatedClassicRankCharacterUpsert, BeforeValidator(_coerce_single_upsert_character)]
    utc_day: PlainDate
    recorded_at: UtcDatetime


class CreateDailyLevelupPostInput(DataInputModel):
    """Validated input parameters for creating a per-server daily level-up post record."""

    server_id: SnowflakeId
    utc_day: PlainDate
    levelup_count: NonNegativeBigInt
    posted_at: UtcDatetime
