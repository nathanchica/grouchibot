"""Strict Pydantic input validators for guild applications data-layer mutations."""

import re
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Annotated, Any, Final, cast

from pydantic import AfterValidator, BeforeValidator, model_validator

from data.classicrank.constants import (
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_GUILD_NAME_MAX_LENGTH,
)
from data.classicrank.validators import (
    ClassicRankGuildNormalizedName,
    ClassicRankWorld,
    ValidatedClassicRankGuild,
)
from data.common.validators import (
    DataInputModel,
    NonNegativeBigInt,
    PositiveBigInt,
    SnowflakeId,
    UnsetOrNullableSnowflakeId,
    UnsetOrUniqueSnowflakeTuple,
    UtcDatetime,
    coerce_non_string_iterable,
    str_enum_validator,
    unset_aware_before_validator,
)
from data.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH,
    GUILD_APPLICATION_DESCRIPTION_MAX_LENGTH,
    GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH,
    GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
    GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH,
    GUILD_APPLICATION_TEMPLATE_MAX_LENGTH,
    GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH,
    GUILD_APPLICATION_TRANSCRIPT_FILENAME_PATTERN,
    GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH,
    GUILD_APPLICATIONS_MAX_QUESTIONS,
    SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    GuildApplicationDraftStep,
    GuildApplicationResolutionReason,
    GuildApplicationStatus,
)
from data.guild_applications.validators import GuildApplicationStatusField
from data.user_settings.constants import USER_TIMEZONE_MAX_LENGTH, USER_TIMEZONE_PATTERN
from utils.constants import MAX_BIGINT
from utils.text import normalize_multiline, normalize_single_line
from utils.types import UNSET, UnsetType
from utils.validation import is_strict_int

_MAX_INT32: Final[int] = (1 << 31) - 1
_TRANSCRIPT_FILENAME_RE: Final[re.Pattern[str]] = re.compile(GUILD_APPLICATION_TRANSCRIPT_FILENAME_PATTERN)
_TIMEZONE_RE: Final[re.Pattern[str]] = re.compile(USER_TIMEZONE_PATTERN)


def _normalize_required_single_line(*, value: object, field_name: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = normalize_single_line(text=value)
    if normalized is None:
        raise ValueError(f"{field_name} cannot be blank")
    if len(normalized) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters")
    return normalized


def _normalize_optional_single_line(*, value: object, field_name: str, max_length: int) -> str | None:
    if value is None:
        return None
    return _normalize_required_single_line(value=value, field_name=field_name, max_length=max_length)


def _normalize_required_multiline(*, value: object, field_name: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = normalize_multiline(text=value)
    if normalized is None:
        raise ValueError(f"{field_name} cannot be blank")
    if len(normalized) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters")
    return normalized


def _normalize_optional_multiline(*, value: object, field_name: str, max_length: int) -> str | None:
    if value is None:
        return None
    return _normalize_required_multiline(value=value, field_name=field_name, max_length=max_length)


def _require_positive_int32(value: object) -> int:
    if not is_strict_int(value) or value <= 0 or value > _MAX_INT32:
        raise ValueError(f"must be a positive integer up to {_MAX_INT32}")
    return value


def _require_optional_positive_int32(value: object) -> int | None:
    if value is None:
        return None
    return _require_positive_int32(value)


def _require_optional_non_negative_bigint(value: object) -> int | None:
    if value is None:
        return None
    if not is_strict_int(value) or value < 0 or value > MAX_BIGINT:
        raise ValueError(f"must be a non-negative integer up to {MAX_BIGINT}")
    return value


def _require_optional_transcript_filename(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("transcript_filename must be a string")
    stripped = value.strip()
    if not stripped or len(stripped) > GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH:
        raise ValueError(
            f"transcript_filename must be between 1 and {GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH} characters"
        )
    if _TRANSCRIPT_FILENAME_RE.fullmatch(stripped) is None:
        raise ValueError("transcript_filename must contain only ASCII letters, digits, '.', '_', or '-'")
    return stripped


def _require_optional_timezone_snapshot(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("timezone_snapshot must be a string")
    stripped = value.strip()
    if not stripped or len(stripped) > USER_TIMEZONE_MAX_LENGTH:
        raise ValueError(f"timezone_snapshot must be between 1 and {USER_TIMEZONE_MAX_LENGTH} characters")
    if _TIMEZONE_RE.fullmatch(stripped) is None:
        raise ValueError("timezone_snapshot contains invalid characters")
    return stripped


def _nullable_str_enum_fn[E: StrEnum](enum_cls: type[E]) -> Callable[[object], E | None]:
    """Builds a validator callable delegating non-`None` values to `str_enum_validator`."""
    # str_enum_validator builds a single-argument validator; narrow Pydantic's broader BeforeValidator.func union.
    enum_validator = cast(Callable[[object], E], str_enum_validator(enum_cls).func)

    def _validate(value: object) -> E | None:
        if value is None:
            return None
        return enum_validator(value)

    return _validate


def _coerce_question_prompts(value: object) -> tuple[str, ...]:
    items = coerce_non_string_iterable(
        value,
        error_message="prompts must be an iterable of question strings, not a single string or mapping",
    )
    return tuple(
        _normalize_required_multiline(
            value=item,
            field_name="prompt",
            max_length=GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH,
        )
        for item in items
    )


def _require_question_position(value: object, *, seen_positions: set[int]) -> int:
    if not is_strict_int(value) or value < 1 or value > GUILD_APPLICATIONS_MAX_QUESTIONS:
        raise ValueError(f"question position must be an integer between 1 and {GUILD_APPLICATIONS_MAX_QUESTIONS}")
    if value in seen_positions:
        raise ValueError(f"duplicate question position '{value}'")
    seen_positions.add(value)
    return value


def _require_contiguous_question_positions(*, positions: list[int], field_name: str) -> None:
    # Snapshots are rendered and parsed as 1..N questions, so reject gaps or out-of-order positions.
    if positions != list(range(1, len(positions) + 1)):
        raise ValueError(f"{field_name} positions must be contiguous 1..{len(positions)} in order")


def _normalize_optional_questions_snapshot(value: object) -> list[dict[str, object]] | None:
    if value is None:
        return None
    items = coerce_non_string_iterable(
        value,
        error_message="questions_snapshot must be an iterable of question mappings",
    )
    normalized: list[dict[str, object]] = []
    seen_positions: set[int] = set()
    positions: list[int] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("questions_snapshot entries must be mappings")
        if set(item.keys()) != {"position", "prompt"}:
            raise ValueError("questions_snapshot entries must contain exactly 'position' and 'prompt'")
        position = _require_question_position(item["position"], seen_positions=seen_positions)
        prompt = _normalize_required_multiline(
            value=item["prompt"],
            field_name="questions_snapshot.prompt",
            max_length=GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH,
        )
        positions.append(position)
        normalized.append({"position": position, "prompt": prompt})
    _require_contiguous_question_positions(positions=positions, field_name="questions_snapshot")
    return normalized


def _normalize_questions_answers_entries(value: object) -> list[dict[str, object]]:
    items = coerce_non_string_iterable(
        value,
        error_message="questions_answers_snapshot must be an iterable of answer mappings",
    )
    normalized: list[dict[str, object]] = []
    seen_positions: set[int] = set()
    positions: list[int] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("questions_answers_snapshot entries must be mappings")
        if set(item.keys()) != {"position", "prompt", "answer"}:
            raise ValueError("questions_answers_snapshot entries must contain exactly 'position', 'prompt', 'answer'")
        position = _require_question_position(item["position"], seen_positions=seen_positions)
        prompt = _normalize_required_multiline(
            value=item["prompt"],
            field_name="questions_answers_snapshot.prompt",
            max_length=GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH,
        )
        raw_answer = item["answer"]
        if not isinstance(raw_answer, str):
            raise ValueError("questions_answers_snapshot.answer must be a non-empty string")
        # Normalize via normalize_multiline to reject NUL bytes, unsafe Cc/Cf chars, and invisible-only text.
        answer = normalize_multiline(text=raw_answer)
        if answer is None:
            raise ValueError("questions_answers_snapshot.answer must be a non-empty string")
        positions.append(position)
        normalized.append({"position": position, "prompt": prompt, "answer": answer})
    _require_contiguous_question_positions(positions=positions, field_name="questions_answers_snapshot")
    return normalized


def _normalize_optional_questions_answers_snapshot(value: object) -> list[dict[str, object]] | None:
    if value is None:
        return None
    return _normalize_questions_answers_entries(value)


def _normalize_optional_character_snapshot(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("character_snapshot must be a mapping")
    if not value:
        raise ValueError("character_snapshot cannot be empty")
    if not all(isinstance(key, str) and key for key in value):
        raise ValueError("character_snapshot keys must be non-empty strings")
    return dict(value)


def _coerce_statuses_tuple(value: object) -> tuple[object, ...]:
    return coerce_non_string_iterable(
        value,
        error_message="allowed_statuses must be an iterable of GuildApplicationStatus values",
    )


def _require_nonempty_active_statuses(
    items: tuple[GuildApplicationStatus, ...],
) -> tuple[GuildApplicationStatus, ...]:
    deduped = tuple(dict.fromkeys(items))
    if not deduped:
        raise ValueError("allowed_statuses must contain at least one status")
    invalid = [status.value for status in deduped if status not in ACTIVE_GUILD_APPLICATION_STATUSES]
    if invalid:
        raise ValueError(f"allowed_statuses must only contain active statuses, got: {', '.join(invalid)}")
    return deduped


def _require_nonempty_submitted_active_statuses(
    items: tuple[GuildApplicationStatus, ...],
) -> tuple[GuildApplicationStatus, ...]:
    deduped = tuple(dict.fromkeys(items))
    if not deduped:
        raise ValueError("allowed_statuses must contain at least one status")
    invalid = [status.value for status in deduped if status not in SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES]
    if invalid:
        raise ValueError(f"allowed_statuses must only contain submitted active statuses, got: {', '.join(invalid)}")
    return deduped


def _require_nonempty_recoverable_statuses(
    items: tuple[GuildApplicationStatus, ...],
) -> tuple[GuildApplicationStatus, ...]:
    recoverable = (GuildApplicationStatus.OPEN, GuildApplicationStatus.WAITLIST_PENDING)
    deduped = tuple(dict.fromkeys(items))
    if not deduped:
        raise ValueError("allowed_statuses must contain at least one status")
    invalid = [status.value for status in deduped if status not in recoverable]
    if invalid:
        raise ValueError(f"allowed_statuses must only contain open or waitlist_pending, got: {', '.join(invalid)}")
    return deduped


def _require_thread_outcome_exclusive(
    *,
    thread_delete_after: object,
    thread_deleted_at: object,
) -> None:
    if thread_delete_after is not None and thread_deleted_at is not None:
        raise ValueError("thread_delete_after and thread_deleted_at cannot both be set")


def _require_card_pointer_pair(*, card_channel_id: int | None, card_message_id: int | None) -> None:
    if (card_channel_id is None) != (card_message_id is None):
        raise ValueError("card_channel_id and card_message_id must both be set or both be None")


def _optional_single_line_validator(*, field_name: str, max_length: int) -> BeforeValidator:
    return BeforeValidator(
        lambda value: _normalize_optional_single_line(value=value, field_name=field_name, max_length=max_length)
    )


def _optional_multiline_validator(*, field_name: str, max_length: int) -> BeforeValidator:
    return BeforeValidator(
        lambda value: _normalize_optional_multiline(value=value, field_name=field_name, max_length=max_length)
    )


GuildNameSnapshot = Annotated[
    str,
    BeforeValidator(
        lambda value: _normalize_required_single_line(
            value=value,
            field_name="guild_name_snapshot",
            max_length=CLASSICRANK_GUILD_NAME_MAX_LENGTH,
        )
    ),
]
OptionalDiscordNameSnapshot = Annotated[
    str | None,
    _optional_single_line_validator(
        field_name="discord_name_snapshot",
        max_length=GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH,
    ),
]
UnsetOrNullableDiscordNameSnapshot = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(
        lambda value: _normalize_optional_single_line(
            value=value,
            field_name="discord_name_snapshot",
            max_length=GUILD_APPLICATION_DISCORD_NAME_MAX_LENGTH,
        )
    ),
]
OptionalPreferredNameSnapshot = Annotated[
    str | None,
    _optional_single_line_validator(
        field_name="preferred_name_snapshot",
        max_length=GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
    ),
]
UnsetOrNullablePreferredNameSnapshot = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(
        lambda value: _normalize_optional_single_line(
            value=value,
            field_name="preferred_name_snapshot",
            max_length=GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
        )
    ),
]
UnsetOrNullableDescription = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(
        lambda value: _normalize_optional_multiline(
            value=value,
            field_name="description",
            max_length=GUILD_APPLICATION_DESCRIPTION_MAX_LENGTH,
        )
    ),
]
UnsetOrNullableTemplate = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(
        lambda value: _normalize_optional_multiline(
            value=value,
            field_name="template",
            max_length=GUILD_APPLICATION_TEMPLATE_MAX_LENGTH,
        )
    ),
]
OptionalAdminNote = Annotated[
    str | None,
    _optional_multiline_validator(
        field_name="admin_note",
        max_length=GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH,
    ),
]
OptionalWaitlistNote = Annotated[
    str | None,
    _optional_multiline_validator(
        field_name="waitlist_note",
        max_length=GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH,
    ),
]
RequiredAdminNote = Annotated[
    str,
    BeforeValidator(
        lambda value: _normalize_required_multiline(
            value=value,
            field_name="admin_note",
            max_length=GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH,
        )
    ),
]
OptionalRejectionOverride = Annotated[
    str | None,
    _optional_multiline_validator(
        field_name="rejection_message_override",
        max_length=GUILD_APPLICATION_TEMPLATE_MAX_LENGTH,
    ),
]
OptionalPositiveInt32 = Annotated[int | None, BeforeValidator(_require_optional_positive_int32)]
UnsetOrNullablePositiveInt32 = Annotated[
    int | UnsetType | None,
    unset_aware_before_validator(_require_optional_positive_int32),
]
UnsetOrNullableNonNegativeBigInt = Annotated[
    int | UnsetType | None,
    unset_aware_before_validator(_require_optional_non_negative_bigint),
]
OptionalTranscriptFilename = Annotated[str | None, BeforeValidator(_require_optional_transcript_filename)]
UnsetOrNullableTranscriptFilename = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(_require_optional_transcript_filename),
]
OptionalTimezoneSnapshot = Annotated[str | None, BeforeValidator(_require_optional_timezone_snapshot)]
UnsetOrNullableTimezoneSnapshot = Annotated[
    str | UnsetType | None,
    unset_aware_before_validator(_require_optional_timezone_snapshot),
]
_draft_step_fn = _nullable_str_enum_fn(GuildApplicationDraftStep)
OptionalDraftStep = Annotated[GuildApplicationDraftStep | None, BeforeValidator(_draft_step_fn)]
UnsetOrNullableDraftStep = Annotated[
    GuildApplicationDraftStep | UnsetType | None,
    unset_aware_before_validator(_draft_step_fn),
]
OptionalResolutionReason = Annotated[
    GuildApplicationResolutionReason | None,
    BeforeValidator(_nullable_str_enum_fn(GuildApplicationResolutionReason)),
]
OptionalQuestionsSnapshot = Annotated[
    list[dict[str, object]] | None,
    BeforeValidator(_normalize_optional_questions_snapshot),
]
UnsetOrNullableQuestionsSnapshot = Annotated[
    list[dict[str, object]] | UnsetType | None,
    unset_aware_before_validator(_normalize_optional_questions_snapshot),
]
RequiredQuestionsAnswersSnapshot = Annotated[
    list[dict[str, object]],
    BeforeValidator(_normalize_questions_answers_entries),
]
OptionalQuestionsAnswersSnapshot = Annotated[
    list[dict[str, object]] | None,
    BeforeValidator(_normalize_optional_questions_answers_snapshot),
]
UnsetOrNullableQuestionsAnswersSnapshot = Annotated[
    list[dict[str, object]] | UnsetType | None,
    unset_aware_before_validator(_normalize_optional_questions_answers_snapshot),
]
OptionalCharacterSnapshot = Annotated[
    dict[str, Any] | None,
    BeforeValidator(_normalize_optional_character_snapshot),
]
UnsetOrNullableCharacterSnapshot = Annotated[
    dict[str, Any] | UnsetType | None,
    unset_aware_before_validator(_normalize_optional_character_snapshot),
]
QuestionPrompts = Annotated[tuple[str, ...], BeforeValidator(_coerce_question_prompts)]
NonEmptyActiveStatuses = Annotated[
    tuple[GuildApplicationStatusField, ...],
    BeforeValidator(_coerce_statuses_tuple),
    AfterValidator(_require_nonempty_active_statuses),
]
NonEmptySubmittedActiveStatuses = Annotated[
    tuple[GuildApplicationStatusField, ...],
    BeforeValidator(_coerce_statuses_tuple),
    AfterValidator(_require_nonempty_submitted_active_statuses),
]
NonEmptyRecoverableStatuses = Annotated[
    tuple[GuildApplicationStatusField, ...],
    BeforeValidator(_coerce_statuses_tuple),
    AfterValidator(_require_nonempty_recoverable_statuses),
]
OptionalApplicationStatus = Annotated[
    GuildApplicationStatus | None,
    BeforeValidator(_nullable_str_enum_fn(GuildApplicationStatus)),
]


class UpdateServerApplicationConfigInput(DataInputModel):
    """Validated inputs for creating or updating server-level guild applications settings."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    landing_channel_id: UnsetOrNullableSnowflakeId = UNSET
    waitlist_status_channel_id: UnsetOrNullableSnowflakeId = UNSET
    waitlist_status_message_id: UnsetOrNullableSnowflakeId = UNSET
    waitlist_role_id: UnsetOrNullableSnowflakeId = UNSET

    @model_validator(mode="after")
    def _check_waitlist_status_message_requires_channel(self) -> "UpdateServerApplicationConfigInput":
        if (
            self.waitlist_status_channel_id is None
            and not isinstance(self.waitlist_status_message_id, UnsetType)
            and self.waitlist_status_message_id is not None
        ):
            raise ValueError("waitlist_status_message_id cannot be set when waitlist_status_channel_id is None")
        return self


class RegisterApplicationGuildInput(DataInputModel):
    """Validated inputs for registering a ClassicRank-verified guild under a server."""

    server_id: SnowflakeId
    guild: ValidatedClassicRankGuild
    curr_time: UtcDatetime


class UpdateApplicationGuildInput(DataInputModel):
    """Validated partial updates for a registered guild's application configuration."""

    server_id: SnowflakeId
    guild_config_id: PositiveBigInt
    curr_time: UtcDatetime
    is_paused: bool | UnsetType = UNSET
    description: UnsetOrNullableDescription = UNSET
    open_channel_id: UnsetOrNullableSnowflakeId = UNSET
    waitlist_channel_id: UnsetOrNullableSnowflakeId = UNSET
    archive_channel_id: UnsetOrNullableSnowflakeId = UNSET
    threads_parent_channel_id: UnsetOrNullableSnowflakeId = UNSET
    welcome_channel_id: UnsetOrNullableSnowflakeId = UNSET
    show_waitlist_position: bool | UnsetType = UNSET
    require_timezone: bool | UnsetType = UNSET
    require_character: bool | UnsetType = UNSET
    min_character_level: UnsetOrNullablePositiveInt32 = UNSET
    require_preferred_name: bool | UnsetType = UNSET
    welcome_message: UnsetOrNullableTemplate = UNSET
    rejection_message: UnsetOrNullableTemplate = UNSET
    launcher_message_id: UnsetOrNullableSnowflakeId = UNSET
    dashboard_message_id: UnsetOrNullableSnowflakeId = UNSET
    waitlist_index_message_id: UnsetOrNullableSnowflakeId = UNSET

    @model_validator(mode="after")
    def _check_min_level_with_character_flag(self) -> "UpdateApplicationGuildInput":
        if (
            self.require_character is False
            and not isinstance(self.min_character_level, UnsetType)
            and self.min_character_level is not None
        ):
            raise ValueError("min_character_level cannot be set when require_character is False")
        return self


class UpdateApplicationGuildRolesInput(DataInputModel):
    """Validated role-action replacements for a guild's accept/reject outcomes."""

    server_id: SnowflakeId
    guild_config_id: PositiveBigInt
    curr_time: UtcDatetime
    accept_add_role_ids: UnsetOrUniqueSnowflakeTuple = UNSET
    accept_remove_role_ids: UnsetOrUniqueSnowflakeTuple = UNSET
    reject_add_role_ids: UnsetOrUniqueSnowflakeTuple = UNSET
    reject_remove_role_ids: UnsetOrUniqueSnowflakeTuple = UNSET


class ReplaceApplicationGuildQuestionsInput(DataInputModel):
    """Validated full replacement list of prompts for a guild's application questions."""

    server_id: SnowflakeId
    guild_config_id: PositiveBigInt
    prompts: QuestionPrompts
    curr_time: UtcDatetime


class RemoveApplicationGuildInput(DataInputModel):
    """Validated inputs for removing a registered guild and archiving/marking its active apps."""

    server_id: SnowflakeId
    guild_config_id: PositiveBigInt
    curr_time: UtcDatetime


class ResetServerApplicationConfigInput(DataInputModel):
    """Validated inputs for resetting a server's entire guild applications configuration."""

    server_id: SnowflakeId
    curr_time: UtcDatetime


class CreateDraftApplicationInput(DataInputModel):
    """Validated inputs for reserving a new `draft` guild application."""

    guild_config_id: PositiveBigInt
    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    guild_name_snapshot: GuildNameSnapshot
    applicant_user_id: SnowflakeId
    curr_time: UtcDatetime
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    draft_step: OptionalDraftStep = GuildApplicationDraftStep.AWAITING_PREREQS
    req_timezone_snapshot: bool = False
    req_character_snapshot: bool = False
    min_character_level_snapshot: OptionalPositiveInt32 = None
    req_preferred_name_snapshot: bool = False
    applicant_username_snapshot: OptionalDiscordNameSnapshot = None
    applicant_display_name_snapshot: OptionalDiscordNameSnapshot = None

    @model_validator(mode="after")
    def _check_min_level_snapshot(self) -> "CreateDraftApplicationInput":
        if self.min_character_level_snapshot is not None and not self.req_character_snapshot:
            raise ValueError("min_character_level_snapshot requires req_character_snapshot to be True")
        return self


class AttachDraftThreadInput(DataInputModel):
    """Validated inputs for attaching a private thread to a fresh `draft` (and optionally auto-submitting)."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    thread_id: SnowflakeId
    curr_time: UtcDatetime
    promote_to_open: bool = False
    prereqs_launcher_message_id: SnowflakeId | None = None
    questions_message_id: SnowflakeId | None = None
    questions_revision_snapshot: NonNegativeBigInt | None = None
    questions_snapshot: OptionalQuestionsSnapshot = None
    timezone_snapshot: OptionalTimezoneSnapshot = None
    transcript_filename: OptionalTranscriptFilename = None
    questions_answers_snapshot: OptionalQuestionsAnswersSnapshot = None
    thread_status_message_id: SnowflakeId | None = None


class UpdateDraftProgressInput(DataInputModel):
    """Validated partial updates while an applicant progresses through a `draft` application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime
    touch_activity: bool = True
    draft_step: UnsetOrNullableDraftStep = UNSET
    timezone_confirmed: bool | UnsetType = UNSET
    character_confirmed: bool | UnsetType = UNSET
    preferred_name_confirmed: bool | UnsetType = UNSET
    prereqs_launcher_message_id: UnsetOrNullableSnowflakeId = UNSET
    questions_revision_snapshot: UnsetOrNullableNonNegativeBigInt = UNSET
    questions_snapshot: UnsetOrNullableQuestionsSnapshot = UNSET
    questions_message_id: UnsetOrNullableSnowflakeId = UNSET
    timezone_snapshot: UnsetOrNullableTimezoneSnapshot = UNSET
    character_snapshot: UnsetOrNullableCharacterSnapshot = UNSET
    preferred_name_snapshot: UnsetOrNullablePreferredNameSnapshot = UNSET
    applicant_username_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET
    applicant_display_name_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET


class SubmitDraftApplicationInput(DataInputModel):
    """Validated inputs for promoting a `draft` application into `open` status."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime
    questions_answers_snapshot: OptionalQuestionsAnswersSnapshot = None
    transcript_filename: OptionalTranscriptFilename = None
    timezone_snapshot: UnsetOrNullableTimezoneSnapshot = UNSET
    character_snapshot: UnsetOrNullableCharacterSnapshot = UNSET
    preferred_name_snapshot: UnsetOrNullablePreferredNameSnapshot = UNSET
    applicant_username_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET
    applicant_display_name_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET
    thread_status_message_id: UnsetOrNullableSnowflakeId = UNSET


class SetApplicationEditPromptInput(DataInputModel):
    """Validated inputs for setting or clearing a submitted application's active edit prompt pointer."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    edit_prompt_message_id: SnowflakeId | None
    curr_time: UtcDatetime
    expected_edit_prompt_message_id: UnsetOrNullableSnowflakeId = UNSET


class UpdateSubmittedAnswersInput(DataInputModel):
    """Validated inputs for saving revised answers on an active submitted application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    expected_edit_prompt_message_id: SnowflakeId
    questions_answers_snapshot: RequiredQuestionsAnswersSnapshot
    curr_time: UtcDatetime
    require_open_thread: bool = True
    transcript_filename: UnsetOrNullableTranscriptFilename = UNSET
    applicant_username_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET
    applicant_display_name_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET

    @model_validator(mode="after")
    def _check_nonempty_answers(self) -> "UpdateSubmittedAnswersInput":
        if not self.questions_answers_snapshot:
            raise ValueError("questions_answers_snapshot cannot be empty when saving revised answers")
        return self


class OfferApplicationWaitlistInput(DataInputModel):
    """Validated inputs for moving an `open` application into `waitlist_pending`."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime
    waitlist_prompt_message_id: UnsetOrNullableSnowflakeId = UNSET
    thread_status_message_id: UnsetOrNullableSnowflakeId = UNSET


class ConfirmApplicationWaitlistInput(DataInputModel):
    """Validated inputs for confirming a `waitlist_pending` application into `waitlisted`."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime
    waitlist_prompt_message_id: UnsetOrNullableSnowflakeId = UNSET
    thread_status_message_id: UnsetOrNullableSnowflakeId = UNSET
    thread_delete_after: UtcDatetime | None = None
    assigned_waitlist_role_id: SnowflakeId | None = None


class CreateManualWaitlistApplicationInput(DataInputModel):
    """Validated inputs for manually creating a threadless `waitlisted` application record."""

    guild_config_id: PositiveBigInt
    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    guild_name_snapshot: GuildNameSnapshot
    applicant_user_id: SnowflakeId
    waitlist_added_by_user_id: SnowflakeId
    curr_time: UtcDatetime
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    waitlist_note: OptionalWaitlistNote = None
    assigned_waitlist_role_id: SnowflakeId | None = None
    timezone_snapshot: OptionalTimezoneSnapshot = None
    character_snapshot: OptionalCharacterSnapshot = None
    preferred_name_snapshot: OptionalPreferredNameSnapshot = None
    applicant_username_snapshot: OptionalDiscordNameSnapshot = None
    applicant_display_name_snapshot: OptionalDiscordNameSnapshot = None


class TransitionApplicationToManualWaitlistInput(DataInputModel):
    """Validated inputs for moving an existing `draft` or `open` application directly into `waitlisted`."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    waitlist_added_by_user_id: SnowflakeId
    curr_time: UtcDatetime
    waitlist_note: OptionalWaitlistNote = None
    assigned_waitlist_role_id: SnowflakeId | None = None
    thread_delete_after: UtcDatetime | None = None
    timezone_snapshot: UnsetOrNullableTimezoneSnapshot = UNSET
    character_snapshot: UnsetOrNullableCharacterSnapshot = UNSET
    preferred_name_snapshot: UnsetOrNullablePreferredNameSnapshot = UNSET
    applicant_username_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET
    applicant_display_name_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET


class ReorderGuildWaitlistInput(DataInputModel):
    """Validated inputs for moving a waitlisted application to a target 1-based position."""

    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    application_id: PositiveBigInt
    new_position: PositiveBigInt
    curr_time: UtcDatetime
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD


class AcceptGuildApplicationInput(DataInputModel):
    """Validated inputs for transitioning an active application to `accepted`."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    resolved_by_user_id: SnowflakeId
    curr_time: UtcDatetime
    admin_note: OptionalAdminNote = None
    is_bypassed: bool = False
    resolution_reason: OptionalResolutionReason = None
    thread_delete_after: UtcDatetime | None = None
    thread_deleted_at: UtcDatetime | None = None
    allowed_statuses: NonEmptyActiveStatuses = ACTIVE_GUILD_APPLICATION_STATUSES
    applicant_username_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET
    applicant_display_name_snapshot: UnsetOrNullableDiscordNameSnapshot = UNSET

    @model_validator(mode="after")
    def _check_accept_invariants(self) -> "AcceptGuildApplicationInput":
        _require_thread_outcome_exclusive(
            thread_delete_after=self.thread_delete_after,
            thread_deleted_at=self.thread_deleted_at,
        )
        if not self.is_bypassed and self.resolution_reason is not None:
            raise ValueError("resolution_reason must be None when is_bypassed is False")
        if (
            self.is_bypassed
            and self.resolution_reason is not None
            and self.resolution_reason != GuildApplicationResolutionReason.BYPASSED
        ):
            raise ValueError("resolution_reason must be 'bypassed' or None when is_bypassed is True")
        return self


class CreateBypassedAcceptedApplicationInput(DataInputModel):
    """Validated inputs for recording a bypassed acceptance when no active application exists."""

    guild_config_id: PositiveBigInt
    server_id: SnowflakeId
    normalized_guild_name: ClassicRankGuildNormalizedName
    guild_name_snapshot: GuildNameSnapshot
    applicant_user_id: SnowflakeId
    resolved_by_user_id: SnowflakeId
    curr_time: UtcDatetime
    world: ClassicRankWorld = CLASSICRANK_DEFAULT_WORLD
    admin_note: OptionalAdminNote = None
    timezone_snapshot: OptionalTimezoneSnapshot = None
    applicant_username_snapshot: OptionalDiscordNameSnapshot = None
    applicant_display_name_snapshot: OptionalDiscordNameSnapshot = None


class RejectGuildApplicationInput(DataInputModel):
    """Validated inputs for transitioning an active submitted application to `rejected`."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    resolved_by_user_id: SnowflakeId
    admin_note: RequiredAdminNote
    curr_time: UtcDatetime
    rejection_message_override: OptionalRejectionOverride = None
    thread_delete_after: UtcDatetime | None = None
    thread_deleted_at: UtcDatetime | None = None
    allowed_statuses: NonEmptySubmittedActiveStatuses = SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES

    @model_validator(mode="after")
    def _check_thread_outcome(self) -> "RejectGuildApplicationInput":
        _require_thread_outcome_exclusive(
            thread_delete_after=self.thread_delete_after,
            thread_deleted_at=self.thread_deleted_at,
        )
        return self


class CancelGuildApplicationInput(DataInputModel):
    """Validated inputs for transitioning an active application to `user_cancelled`."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    resolution_reason: Annotated[
        GuildApplicationResolutionReason,
        str_enum_validator(
            GuildApplicationResolutionReason,
            allowed=(
                GuildApplicationResolutionReason.APPLICANT_CANCELLED,
                GuildApplicationResolutionReason.DECLINED_WAITLIST,
                GuildApplicationResolutionReason.WAITLIST_TIMEOUT,
                GuildApplicationResolutionReason.LEFT_SERVER,
                GuildApplicationResolutionReason.DRAFT_TIMEOUT,
                GuildApplicationResolutionReason.THREAD_DELETED,
            ),
        ),
    ]
    curr_time: UtcDatetime
    resolved_by_user_id: SnowflakeId | None = None
    thread_deleted_at: UtcDatetime | None = None
    allowed_statuses: NonEmptyActiveStatuses = ACTIVE_GUILD_APPLICATION_STATUSES


class RecoverApplicationThreadInput(DataInputModel):
    """Validated inputs for attaching a replacement thread to an `open` or `waitlist_pending` application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    expected_old_thread_id: SnowflakeId | None
    new_thread_id: SnowflakeId
    curr_time: UtcDatetime
    allowed_statuses: NonEmptyRecoverableStatuses = (
        GuildApplicationStatus.OPEN,
        GuildApplicationStatus.WAITLIST_PENDING,
    )
    questions_message_id: UnsetOrNullableSnowflakeId = UNSET
    thread_status_message_id: UnsetOrNullableSnowflakeId = UNSET
    waitlist_prompt_message_id: UnsetOrNullableSnowflakeId = UNSET

    @model_validator(mode="after")
    def _check_distinct_thread_ids(self) -> "RecoverApplicationThreadInput":
        if self.expected_old_thread_id == self.new_thread_id:
            raise ValueError("new_thread_id must differ from expected_old_thread_id")
        return self


class ClearActiveApplicationThreadInput(DataInputModel):
    """Validated inputs for clearing a deleted `thread_id` from an active submitted application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    expected_thread_id: SnowflakeId
    curr_time: UtcDatetime
    allowed_statuses: NonEmptySubmittedActiveStatuses = SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES
    bump_card_revision: bool = False


class MarkApplicationThreadDeletedInput(DataInputModel):
    """Validated inputs for recording `thread_deleted_at` on a terminal application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime
    expected_thread_id: UnsetOrNullableSnowflakeId = UNSET
    bump_card_revision: bool = True


class AttachDecisionThreadInput(DataInputModel):
    """Validated inputs for attaching a post-decision thread to a resolved application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    thread_id: SnowflakeId
    thread_delete_after: UtcDatetime
    curr_time: UtcDatetime


class AttachWaitlistChatThreadInput(DataInputModel):
    """Validated inputs for attaching an on-demand `Chat` thread to a threadless `waitlisted` row."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    thread_id: SnowflakeId
    thread_delete_after: UtcDatetime
    curr_time: UtcDatetime


class UpdateApplicationCardDeliveryInput(DataInputModel):
    """Validated inputs for persisting delivered card pointers guarded by `card_revision`."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    expected_card_revision: NonNegativeBigInt
    card_channel_id: SnowflakeId | None
    card_message_id: SnowflakeId | None
    curr_time: UtcDatetime
    clear_removal_card_cleanup_pending: bool = False
    clear_card_resend_pending: bool = False

    @model_validator(mode="after")
    def _check_card_pointer_pair(self) -> "UpdateApplicationCardDeliveryInput":
        _require_card_pointer_pair(
            card_channel_id=self.card_channel_id,
            card_message_id=self.card_message_id,
        )
        return self


class UpdateApplicationThreadMessagesInput(DataInputModel):
    """Validated inputs for updating tracked thread message pointers on an application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime
    expected_status: OptionalApplicationStatus = None
    expected_thread_id: UnsetOrNullableSnowflakeId = UNSET
    prereqs_launcher_message_id: UnsetOrNullableSnowflakeId = UNSET
    questions_message_id: UnsetOrNullableSnowflakeId = UNSET
    edit_prompt_message_id: UnsetOrNullableSnowflakeId = UNSET
    thread_status_message_id: UnsetOrNullableSnowflakeId = UNSET
    waitlist_prompt_message_id: UnsetOrNullableSnowflakeId = UNSET


class RecordApplicationActivityInput(DataInputModel):
    """Validated inputs for monotonically advancing `last_activity_at` on an application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    activity_at: UtcDatetime
    curr_time: UtcDatetime


class ExtendWaitlistThreadDeleteAfterInput(DataInputModel):
    """Validated inputs for extending a `waitlisted` thread's auto-delete deadline after newer activity."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    expected_thread_id: SnowflakeId
    last_activity_at: UtcDatetime
    thread_delete_after: UtcDatetime
    curr_time: UtcDatetime


class RecordApplicationKeepaliveInput(DataInputModel):
    """Validated inputs for updating `last_keepalive_at` on an `open` application."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime


class RecordWaitlistReminderSentInput(DataInputModel):
    """Validated inputs for marking a `waitlist_pending` Day-5 reminder as delivered."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime


class ClearRemovalCardCleanupInput(DataInputModel):
    """Validated inputs for clearing `removal_card_cleanup_pending` on a `guild_removed` row."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime
    card_channel_id: UnsetOrNullableSnowflakeId = UNSET
    card_message_id: UnsetOrNullableSnowflakeId = UNSET

    @model_validator(mode="after")
    def _check_card_pointer_pair(self) -> "ClearRemovalCardCleanupInput":
        has_channel = not isinstance(self.card_channel_id, UnsetType)
        has_message = not isinstance(self.card_message_id, UnsetType)
        if has_channel != has_message:
            raise ValueError("card_channel_id and card_message_id must both be provided or both omitted")
        if has_channel and has_message:
            _require_card_pointer_pair(
                card_channel_id=self.card_channel_id if not isinstance(self.card_channel_id, UnsetType) else None,
                card_message_id=self.card_message_id if not isinstance(self.card_message_id, UnsetType) else None,
            )
        return self


class ClearRemovalThreadCleanupInput(DataInputModel):
    """Validated inputs for clearing `removal_thread_cleanup_pending` on a `guild_removed` row."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime


class ClearRemovalWaitlistRoleCleanupInput(DataInputModel):
    """Validated inputs for clearing `removal_waitlist_role_cleanup_pending` on a `guild_removed` row."""

    server_id: SnowflakeId
    application_id: PositiveBigInt
    curr_time: UtcDatetime
