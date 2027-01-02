import re
import unicodedata
from collections.abc import Iterable
from typing import Annotated, Final, Self

from pydantic import AfterValidator, BeforeValidator, Field, model_validator

from data.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
    CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH,
    CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
    CLASSICRANK_URL_MAX_LENGTH,
    CLASSICRANK_WORLD_MAX_LENGTH,
    CLASSICRANK_WORLD_PATTERN,
)
from data.classicrank.types import (
    ClassicRankCharacter,
    ClassicRankGuild,
    ClassicRankGuildPower,
    ClassicRankGuildRosterMember,
)
from data.common.validators import (
    BigInt,
    DataInputModel,
    NonNegativeBigInt,
    PlainDate,
    PositiveBigInt,
    SnowflakeId,
    UtcDatetime,
    coerce_non_string_iterable,
)
from utils.text import normalize_http_url, normalize_nfc_name, normalize_nfc_name_key, normalize_single_line
from utils.validation import is_strict_number, require_non_negative_float

_WORLD_REGEX = re.compile(CLASSICRANK_WORLD_PATTERN)
_UNSAFE_GUILD_NAME_UNICODE_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs"})
_FORBIDDEN_GUILD_PATH_CHARS: Final[frozenset[str]] = frozenset({"/", "\\", "?", "#", "%"})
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
    "guild_name",
)


def normalize_classicrank_world(*, world: str) -> str:
    """Validates and normalizes a ClassicRank world identifier."""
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


def normalize_classicrank_guild_name(*, name: str) -> str | None:
    """Strips unsafe chars, collapses whitespace, and NFC-normalizes a guild name."""
    return normalize_nfc_name(name=name)


def normalize_classicrank_guild_name_key(*, name: str) -> str:
    """Computes the case-insensitive NFC-normalized lookup key for a guild name."""
    return normalize_nfc_name_key(name=name)


def normalize_bounded_classicrank_guild_name(*, name: str) -> str | None:
    """Normalizes a guild name and returns `None` if empty or exceeding ClassicRank guild length bounds."""
    normalized = normalize_classicrank_guild_name(name=name)
    if (
        normalized is None
        or len(normalized) > CLASSICRANK_GUILD_NAME_MAX_LENGTH
        or len(normalize_classicrank_guild_name_key(name=normalized)) > CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH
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


class ClassicRankGuildPathNameError(ValueError):
    """Raised when a canonical guild name is not valid for URL-path lookups."""

    def __init__(self, *, reason: str, name: str | None = None) -> None:
        self.reason = reason
        self.name = name
        super().__init__(f"invalid classicrank guild name: {reason}")


def normalize_classicrank_guild_path_name(*, raw_name: object) -> str:
    """Validates and NFC-normalizes a canonical guild name safe for ClassicRank URL-path lookups."""
    if not isinstance(raw_name, str):
        raise ClassicRankGuildPathNameError(reason="not_a_string")

    stripped = raw_name.strip()
    if not stripped:
        raise ClassicRankGuildPathNameError(reason="empty")

    # Block control, format (including ZWJ), and surrogate chars before checking spaces and path safety.
    if any(unicodedata.category(ch) in _UNSAFE_GUILD_NAME_UNICODE_CATEGORIES for ch in stripped):
        raise ClassicRankGuildPathNameError(reason="unsafe_chars")

    # Allow regular ASCII spaces inside canonical guild names, but block tabs/newlines/exotic spaces.
    if any(ch != " " and ch.isspace() for ch in stripped):
        raise ClassicRankGuildPathNameError(name=stripped, reason="whitespace")

    if any(ch in _FORBIDDEN_GUILD_PATH_CHARS for ch in stripped) or stripped in {".", ".."}:
        raise ClassicRankGuildPathNameError(name=stripped, reason="invalid_chars")

    # Collapse consecutive ASCII spaces and NFC-normalize to match DB guild name normalization.
    normalized = normalize_single_line(text=stripped)
    if normalized is None:
        raise ClassicRankGuildPathNameError(name=stripped, reason="empty")
    normalized = unicodedata.normalize("NFC", normalized)

    if (
        len(normalized) > CLASSICRANK_GUILD_NAME_MAX_LENGTH
        or len(normalize_classicrank_guild_name_key(name=normalized)) > CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH
    ):
        raise ClassicRankGuildPathNameError(name=normalized, reason="too_long")

    return normalized


def _coerce_guild_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("guild name must be a string")
    normalized = normalize_bounded_classicrank_guild_name(name=value)
    if normalized is None:
        raise ValueError(f"guild name must be valid and at most {CLASSICRANK_GUILD_NAME_MAX_LENGTH} characters")
    return normalized


def _coerce_guild_path_name(value: object) -> str:
    return normalize_classicrank_guild_path_name(raw_name=value)


def _coerce_optional_guild_name(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("guild name must be a string or None")
    # Match _coerce_optional_text so invisible-only strings (e.g. "\u200b") clear to None cleanly.
    if normalize_single_line(text=value) is None:
        return None
    return _coerce_guild_name(value)


def _coerce_normalized_guild_name(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("normalized_guild_name must be a string")
    cleaned = normalize_classicrank_guild_name(name=value)
    if cleaned is None:
        raise ValueError("normalized_guild_name must be a non-empty guild name")
    key = normalize_classicrank_guild_name_key(name=cleaned)
    if len(key) > CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH:
        raise ValueError(
            f"normalized_guild_name must be at most {CLASSICRANK_GUILD_NORMALIZED_NAME_MAX_LENGTH} characters"
        )
    return key


def _coerce_non_negative_finite_float(value: object) -> float:
    if not is_strict_number(value):
        raise ValueError("value must be a non-negative finite number")
    return require_non_negative_float(value=value, name="value")


def _coerce_guild_masters(value: object) -> list[object]:
    return list(coerce_non_string_iterable(value, error_message="guild_masters must be an iterable"))


def _coerce_normalized_guild_names_iterable(value: object) -> list[object]:
    return list(coerce_non_string_iterable(value, error_message="normalized_guild_names must be an iterable"))


def _coerce_snapshot_ids_iterable(value: object) -> list[object]:
    return list(coerce_non_string_iterable(value, error_message="snapshot_ids must be an iterable"))


def _dedupe_int_preserve_order(items: list[int]) -> list[int]:
    return list(dict.fromkeys(items))


ClassicRankWorld = Annotated[str, BeforeValidator(_coerce_world)]
ClassicRankCharacterName = Annotated[str, BeforeValidator(_coerce_character_name)]
ClassicRankNormalizedName = Annotated[str, BeforeValidator(_coerce_normalized_name)]
ClassicRankOptionalText = Annotated[str | None, BeforeValidator(_coerce_optional_text)]
ClassicRankOptionalUrl = Annotated[str | None, BeforeValidator(_coerce_optional_http_url)]
ClassicRankGuildName = Annotated[str, BeforeValidator(_coerce_guild_name)]
ClassicRankGuildPathName = Annotated[str, BeforeValidator(_coerce_guild_path_name)]
ClassicRankOptionalGuildName = Annotated[str | None, BeforeValidator(_coerce_optional_guild_name)]
ClassicRankGuildNormalizedName = Annotated[str, BeforeValidator(_coerce_normalized_guild_name)]
NonNegativeFiniteFloat = Annotated[float, BeforeValidator(_coerce_non_negative_finite_float)]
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
UniqueClassicRankGuildNormalizedNames = Annotated[
    list[ClassicRankGuildNormalizedName],
    BeforeValidator(_coerce_normalized_guild_names_iterable),
    AfterValidator(_dedupe_normalized_names_preserve_order),
]
UniquePositiveBigInts = Annotated[
    list[PositiveBigInt],
    BeforeValidator(_coerce_snapshot_ids_iterable),
    AfterValidator(_dedupe_int_preserve_order),
]
UniqueGuildMasterNames = Annotated[
    list[ClassicRankCharacterName],
    BeforeValidator(_coerce_guild_masters),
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
    guild_name: ClassicRankOptionalText = None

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


class GetClassicRankDailyHistoryInRangeInput(DataInputModel):
    """Validated input parameters for fetching daily character snapshots across an inclusive UTC date range."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    normalized_names: UniqueClassicRankNormalizedNames
    start_day: PlainDate
    end_day: PlainDate

    @model_validator(mode="after")
    def _validate_date_range(self) -> Self:
        if self.start_day > self.end_day:
            raise ValueError("start_day must be on or before end_day")
        return self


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


class ValidatedClassicRankGuildPowerUpsert(DataInputModel):
    """Validated Guild Power metrics ready for PostgreSQL upsert."""

    score: NonNegativeFiniteFloat | None = None
    rank: PositiveBigInt | None = None
    world_rank: PositiveBigInt | None = None
    rank_yesterday: PositiveBigInt | None = None

    @classmethod
    def from_guild_power(cls, *, item: object) -> Self:
        """Validates a `ClassicRankGuildPower` dataclass into a strict input model."""
        if not isinstance(item, ClassicRankGuildPower):
            raise ValueError("guild_power must be a ClassicRankGuildPower")
        return cls(
            score=item.score,
            rank=item.rank,
            world_rank=item.world_rank,
            rank_yesterday=item.rank_yesterday,
        )


def _coerce_optional_guild_power(value: object) -> ValidatedClassicRankGuildPowerUpsert | None:
    if value is None:
        return None
    if isinstance(value, ValidatedClassicRankGuildPowerUpsert):
        return value
    return ValidatedClassicRankGuildPowerUpsert.from_guild_power(item=value)


class ValidatedClassicRankGuildRosterMemberUpsert(DataInputModel):
    """Validated guild roster member entry ready for PostgreSQL persistence."""

    name: ClassicRankCharacterName
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    level: NonNegativeBigInt | None = None
    job: ClassicRankOptionalText = None
    role: ClassicRankOptionalText = None
    guild_master: bool = False
    joined_at: UtcDatetime | None = None
    seen_in_game: bool | None = None
    last_seen: UtcDatetime | None = None
    levels_7d: NonNegativeBigInt | None = None
    probably_left: bool = False

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized primary key component for `name`."""
        return normalize_classicrank_character_name_key(name=self.name)

    @classmethod
    def from_member(cls, *, item: object) -> Self:
        """Validates a `ClassicRankGuildRosterMember` dataclass into a strict input model."""
        if not isinstance(item, ClassicRankGuildRosterMember):
            raise ValueError("member must be a ClassicRankGuildRosterMember")
        return cls(
            name=item.name,
            world=item.world,
            level=item.level,
            job=item.job,
            role=item.role,
            guild_master=item.guild_master,
            joined_at=item.joined_at,
            seen_in_game=item.seen_in_game,
            last_seen=item.last_seen,
            levels_7d=item.levels_7d,
            probably_left=item.probably_left,
        )


def _coerce_roster_members(value: object) -> list[ValidatedClassicRankGuildRosterMemberUpsert]:
    raw_items = coerce_non_string_iterable(value, error_message="roster must be an iterable")
    validated: list[ValidatedClassicRankGuildRosterMemberUpsert] = []
    for item in raw_items:
        if isinstance(item, ValidatedClassicRankGuildRosterMemberUpsert):
            validated.append(item)
        else:
            validated.append(ValidatedClassicRankGuildRosterMemberUpsert.from_member(item=item))
    return validated


def _dedupe_roster_members_keep_first(
    items: list[ValidatedClassicRankGuildRosterMemberUpsert],
) -> list[ValidatedClassicRankGuildRosterMemberUpsert]:
    seen: set[str] = set()
    deduped: list[ValidatedClassicRankGuildRosterMemberUpsert] = []
    for item in items:
        key = item.normalized_name
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


class ValidatedClassicRankGuildUpsert(DataInputModel):
    """Validated ClassicRank guild metadata and roster payload ready for PostgreSQL upsert."""

    world: ClassicRankWorld
    # Canonical in-game names are used in ClassicRank URL paths; display_name stays permissive for banner text.
    name: ClassicRankGuildPathName
    members: NonNegativeBigInt = 0
    display_name: ClassicRankOptionalGuildName = None
    classicrank_id: PositiveBigInt | None = None
    game_guild_id: PositiveBigInt | None = None
    emblem_image_url: ClassicRankOptionalUrl = None
    guild_masters: UniqueGuildMasterNames = Field(default_factory=list)
    guild_type: ClassicRankOptionalText = None
    claimed: bool | None = None
    verified: bool | None = None
    capacity: NonNegativeBigInt | None = None
    active_7d: NonNegativeBigInt | None = None
    total_level: NonNegativeBigInt | None = None
    average_level: NonNegativeFiniteFloat | None = None
    top15_average_level: NonNegativeFiniteFloat | None = None
    levels_7d: NonNegativeBigInt | None = None
    guild_power: Annotated[
        ValidatedClassicRankGuildPowerUpsert | None,
        BeforeValidator(_coerce_optional_guild_power),
    ] = None
    url: ClassicRankOptionalUrl = None
    updated_at: UtcDatetime | None = None
    roster: Annotated[
        list[ValidatedClassicRankGuildRosterMemberUpsert],
        BeforeValidator(_coerce_roster_members),
        AfterValidator(_dedupe_roster_members_keep_first),
    ] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_roster_worlds(self) -> Self:
        # Ensure every roster row belongs to the same world as its parent guild.
        for member in self.roster:
            if member.world != self.world:
                raise ValueError(f"roster member {member.name!r} world {member.world!r} != guild world {self.world!r}")
        return self

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized primary key component for `name`."""
        return normalize_classicrank_guild_name_key(name=self.name)

    @classmethod
    def from_guild(cls, *, item: object) -> Self:
        """Validates a `ClassicRankGuild` dataclass into a strict input model."""
        if not isinstance(item, ClassicRankGuild):
            raise ValueError("guild must be a ClassicRankGuild")
        return cls.model_validate(
            {
                "world": item.world,
                "name": item.name,
                "members": item.members,
                "display_name": item.display_name,
                "classicrank_id": item.classicrank_id,
                "game_guild_id": item.game_guild_id,
                "emblem_image_url": item.emblem_image_url,
                "guild_masters": item.guild_masters,
                "guild_type": item.guild_type,
                "claimed": item.claimed,
                "verified": item.verified,
                "capacity": item.capacity,
                "active_7d": item.active_7d,
                "total_level": item.total_level,
                "average_level": item.average_level,
                "top15_average_level": item.top15_average_level,
                "levels_7d": item.levels_7d,
                "guild_power": item.guild_power,
                "url": item.url,
                "updated_at": item.updated_at,
                "roster": item.roster,
            }
        )


def _coerce_single_upsert_guild(value: object) -> ValidatedClassicRankGuildUpsert:
    if isinstance(value, ValidatedClassicRankGuildUpsert):
        return value
    return ValidatedClassicRankGuildUpsert.from_guild(item=value)


ValidatedClassicRankGuild = Annotated[
    ValidatedClassicRankGuildUpsert,
    BeforeValidator(_coerce_single_upsert_guild),
]


class GetClassicRankGuildInput(DataInputModel):
    """Validated input parameters for fetching a stored ClassicRank guild snapshot."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    name: ClassicRankGuildName
    include_roster: bool = False

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized lookup key for `name`."""
        return normalize_classicrank_guild_name_key(name=self.name)


class GetClassicRankGuildDailySnapshotsForDayInput(DataInputModel):
    """Validated input parameters for fetching daily guild roster snapshots on `utc_day`."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    normalized_guild_names: UniqueClassicRankGuildNormalizedNames
    utc_day: PlainDate


class GetLatestPriorClassicRankGuildDailySnapshotsInput(DataInputModel):
    """Validated input parameters for fetching each guild's latest daily snapshot before `before_day`."""

    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    normalized_guild_names: UniqueClassicRankGuildNormalizedNames
    before_day: PlainDate


class GetClassicRankGuildRosterSnapshotsByIdsInput(DataInputModel):
    """Validated input parameters for fetching guild roster snapshots by primary key IDs."""

    snapshot_ids: UniquePositiveBigInts


class UpsertClassicRankGuildInput(DataInputModel):
    """Validated input parameters for upserting a ClassicRank guild and its latest roster."""

    guild: ValidatedClassicRankGuild
    curr_time: UtcDatetime


class RecordClassicRankGuildDailySnapshotInput(DataInputModel):
    """Validated input parameters for persisting guild metadata, latest roster, and a daily snapshot."""

    guild: ValidatedClassicRankGuild
    utc_day: PlainDate
    curr_time: UtcDatetime
