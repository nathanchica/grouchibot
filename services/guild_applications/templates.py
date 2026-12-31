"""Pure template, nickname, thread-name, and transcript utilities for guild applications."""

import io
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from services.guild_applications.template_errors import PreferredNameError
from utils.text import clean_multiline, has_visible_chars, normalize_multiline, normalize_single_line
from utils.validation import is_datetime, is_strict_int

MAX_TEMPLATE_LENGTH: Final[int] = 1_000
DEFAULT_WELCOME_TEMPLATE: Final[str] = "Welcome to {guild}, {user}!"
DEFAULT_REJECTION_TEMPLATE: Final[str] = (
    "Thank you for applying to {guild}. Unfortunately, your application was not accepted at this time."
)
PREFERRED_NAME_MIN_LENGTH: Final[int] = 1
PREFERRED_NAME_MAX_LENGTH: Final[int] = 17
DISCORD_NICKNAME_MAX_LENGTH: Final[int] = 32
NICKNAME_SEPARATOR: Final[str] = " | "
DISCORD_THREAD_NAME_MAX_LENGTH: Final[int] = 100
MAX_TRANSCRIPT_FILENAME_LENGTH: Final[int] = 100

_PLACEHOLDER_RE: Final[re.Pattern[str]] = re.compile(r"\{(user|guild|character|preferred_name)\}")
_THREAD_SLUG_DISALLOWED_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+")
_FILENAME_DISALLOWED_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")
_FILENAME_REPEATED_DOTS_RE: Final[re.Pattern[str]] = re.compile(r"\.{2,}")
_FILENAME_REPEATED_HYPHENS_RE: Final[re.Pattern[str]] = re.compile(r"-{2,}")
_CLOSING_PUNCTUATION: Final[frozenset[str]] = frozenset(".,!?;:)]")
_OPENING_BRACKETS: Final[frozenset[str]] = frozenset("([")
_HORIZONTAL_WHITESPACE: Final[str] = " \t"
_ZERO_WIDTH_JOINER: Final[str] = "\u200d"
_TRANSCRIPT_TIMESTAMP_FORMAT: Final[str] = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True, slots=True, kw_only=True)
class TemplateContext:
    """Snapshot values substituted into guild application welcome and rejection templates."""

    user_id: int
    guild_name: str
    character_name: str | None = None
    preferred_name: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class TranscriptQuestionAnswer:
    """Single numbered question and answer pair rendered into a `.txt` transcript."""

    question_number: int
    prompt: str
    answer: str


@dataclass(frozen=True, slots=True, kw_only=True)
class TranscriptMetadata:
    """Snapshot metadata displayed in the header of a guild application `.txt` transcript."""

    guild_name: str
    applicant_display_name: str
    applicant_username: str
    applicant_user_id: int
    submitted_at: datetime | None = None
    edited_at: datetime | None = None
    timezone: str | None = None
    character_name: str | None = None
    character_job: str | None = None
    character_level: int | None = None
    character_guild: str | None = None
    preferred_name: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _TemplateToken:
    """Single literal or absent-placeholder token produced during template scanning."""

    is_absent: bool
    text: str


def _validate_positive_int(*, value: int, field_name: str) -> None:
    """Ensures a value is a positive non-bool integer."""
    if not is_strict_int(value) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer")


def _validate_non_negative_int(*, value: int, field_name: str) -> None:
    """Ensures a value is a non-negative non-bool integer."""
    if not is_strict_int(value) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")


def _normalize_optional_single_line(*, text: str | None) -> str | None:
    """Normalizes an optional string to a single visible line, preserving None."""
    return normalize_single_line(text=text) if text is not None else None


def _strip_trailing_space_and_zwj(*, text: str) -> str:
    """Removes trailing whitespace and dangling zero-width joiners after prefix slicing."""
    end = len(text)
    while end > 0 and (text[end - 1].isspace() or text[end - 1] == _ZERO_WIDTH_JOINER):
        end -= 1
    return text[:end]


def _to_utc(*, timestamp: datetime, field_name: str) -> datetime:
    """Validates a datetime object (not a date) and converts it to UTC."""
    if not is_datetime(timestamp):
        raise ValueError(f"{field_name} must be a datetime")
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=UTC)
    return timestamp.astimezone(UTC)


def _resolve_template_values(*, context: TemplateContext) -> dict[str, str | None]:
    """Validates template context fields and maps placeholder names to single-pass values."""
    _validate_positive_int(value=context.user_id, field_name="user_id")
    normalized_guild = normalize_single_line(text=context.guild_name)
    if normalized_guild is None:
        raise ValueError("guild_name must contain visible characters")

    normalized_character = _normalize_optional_single_line(text=context.character_name)
    normalized_preferred = _normalize_optional_single_line(text=context.preferred_name)
    return {
        "user": f"<@{context.user_id}>",
        "guild": normalized_guild,
        "character": normalized_character,
        "preferred_name": normalized_preferred,
    }


def _collapse_template_tokens(*, tokens: list[_TemplateToken]) -> list[_TemplateToken]:
    """Merges adjacent text tokens and collapses whitespace-only gaps between absent placeholders."""
    changed = True
    current = tokens
    while changed:
        changed = False
        # First pass: join neighboring non-absent text runs so spacing rules see the full side text.
        merged: list[_TemplateToken] = []
        for token in current:
            if not token.is_absent and merged and not merged[-1].is_absent:
                merged[-1] = _TemplateToken(is_absent=False, text=merged[-1].text + token.text)
                changed = True
            else:
                merged.append(token)

        # Second pass: turn `absent + [ \t]* + absent` into one absent gap so spaces do not linger.
        collapsed: list[_TemplateToken] = []
        idx = 0
        while idx < len(merged):
            is_absent_pair_gap = (
                merged[idx].is_absent
                and idx + 2 < len(merged)
                and not merged[idx + 1].is_absent
                and merged[idx + 1].text.strip(_HORIZONTAL_WHITESPACE) == ""
                and merged[idx + 2].is_absent
            )
            if is_absent_pair_gap:
                collapsed.append(_TemplateToken(is_absent=True, text=""))
                idx += 3
                changed = True
            elif merged[idx].is_absent and collapsed and collapsed[-1].is_absent:
                idx += 1
                changed = True
            else:
                collapsed.append(merged[idx])
                idx += 1
        current = collapsed
    return current


def _render_template_line(*, line: str, values: dict[str, str | None]) -> tuple[str, bool]:
    """Renders one template line in a single pass, returning `(rendered_line, should_drop_line)`."""
    # Phase 1: Tokenize literal text and known placeholders in a single regex scan.
    # Substituted values are appended directly as plain text and are never re-scanned.
    tokens: list[_TemplateToken] = []
    cursor = 0
    has_absent_placeholder = False
    for match in _PLACEHOLDER_RE.finditer(line):
        if match.start() > cursor:
            tokens.append(_TemplateToken(is_absent=False, text=line[cursor : match.start()]))
        placeholder_name = match.group(1)
        resolved = values[placeholder_name]
        if resolved is None:
            tokens.append(_TemplateToken(is_absent=True, text=""))
            has_absent_placeholder = True
        else:
            tokens.append(_TemplateToken(is_absent=False, text=resolved))
        cursor = match.end()
    if cursor < len(line):
        tokens.append(_TemplateToken(is_absent=False, text=line[cursor:]))

    if not has_absent_placeholder:
        return ("".join(token.text for token in tokens), False)

    # Drop lines that contained absent placeholders and no remaining visible characters.
    if not any(has_visible_chars(text=token.text) for token in tokens if not token.is_absent):
        return ("", True)

    # Phase 2: Collapse adjacent absent gaps, then trim stray spaces around each remaining gap.
    collapsed = _collapse_template_tokens(tokens=tokens)
    rendered = ""
    idx = 0
    while idx < len(collapsed):
        token = collapsed[idx]
        if not token.is_absent:
            rendered += token.text
            idx += 1
            continue

        left = rendered
        if idx + 1 < len(collapsed):
            right = collapsed[idx + 1].text
            idx += 2
        else:
            right = ""
            idx += 1

        if left.rstrip(_HORIZONTAL_WHITESPACE) == "":
            rendered = right.lstrip(_HORIZONTAL_WHITESPACE)
        elif right.lstrip(_HORIZONTAL_WHITESPACE) == "":
            rendered = left.rstrip(_HORIZONTAL_WHITESPACE)
        elif left[-1] in _HORIZONTAL_WHITESPACE and right[0] in _HORIZONTAL_WHITESPACE:
            rendered = f"{left.rstrip(_HORIZONTAL_WHITESPACE)} {right.lstrip(_HORIZONTAL_WHITESPACE)}"
        elif left[-1] in _HORIZONTAL_WHITESPACE and right[0] in _CLOSING_PUNCTUATION:
            rendered = left.rstrip(_HORIZONTAL_WHITESPACE) + right
        elif left[-1] in _OPENING_BRACKETS and right[0] in _HORIZONTAL_WHITESPACE:
            rendered = left + right.lstrip(_HORIZONTAL_WHITESPACE)
        else:
            rendered = left + right

    return (rendered, False)


def _render_single_template(*, template: str, values: dict[str, str | None]) -> str:
    """Renders all lines of a template and collapses duplicate blank lines created by dropped lines."""
    normalized = clean_multiline(text=template)
    kept_lines: list[str] = []
    dropped_previous = False

    for raw_line in normalized.split("\n"):
        rendered_line, was_dropped = _render_template_line(line=raw_line, values=values)
        if was_dropped:
            dropped_previous = True
            continue
        # If a dropped placeholder line sat between two blank lines, keep only one blank line.
        if (
            dropped_previous
            and rendered_line.strip(_HORIZONTAL_WHITESPACE) == ""
            and kept_lines
            and kept_lines[-1].strip(_HORIZONTAL_WHITESPACE) == ""
        ):
            dropped_previous = False
            continue
        kept_lines.append(rendered_line)
        dropped_previous = False

    return "\n".join(kept_lines).strip()


def _slugify_thread_part(*, text: str) -> str:
    """Converts text to a lowercase ASCII alphanumeric slug separated by single hyphens."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return _THREAD_SLUG_DISALLOWED_RE.sub("-", ascii_text.lower()).strip("-")


def _sanitize_filename_part(*, text: str) -> str:
    """Sanitizes a filename segment strictly to `[A-Za-z0-9._-]` without dot or hyphen runs."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    replaced = _FILENAME_DISALLOWED_RE.sub("-", ascii_text)
    collapsed_dots = _FILENAME_REPEATED_DOTS_RE.sub(".", replaced)
    collapsed_hyphens = _FILENAME_REPEATED_HYPHENS_RE.sub("-", collapsed_dots)
    return collapsed_hyphens.strip("._-")


def _fit_two_parts(*, first: str, second: str, max_combined: int, strip_chars: str) -> tuple[str, str]:
    """Truncates two non-empty segments cleanly so their combined length fits `max_combined`."""
    if len(first) + len(second) <= max_combined:
        return (first, second)

    # Give the shorter segment its full length when it fits inside half the budget; otherwise split evenly.
    half_second = max_combined // 2
    half_first = max_combined - half_second
    if len(second) <= half_second:
        first_limit = max_combined - len(second)
        second_limit = len(second)
    elif len(first) <= half_first:
        first_limit = len(first)
        second_limit = max_combined - len(first)
    else:
        first_limit = half_first
        second_limit = half_second

    return (first[:first_limit].rstrip(strip_chars), second[:second_limit].rstrip(strip_chars))


def render_application_template(
    *,
    template: str | None,
    default_template: str,
    context: TemplateContext,
) -> str:
    """Renders a template once without re-expanding substituted values, falling back on empty output."""
    values = _resolve_template_values(context=context)
    if template is not None:
        rendered = _render_single_template(template=template, values=values)
        if rendered and has_visible_chars(text=rendered):
            return rendered

    fallback = _render_single_template(template=default_template, values=values)
    if not fallback or not has_visible_chars(text=fallback):
        raise ValueError("default_template must render to non-empty text")
    return fallback


def render_welcome_message(*, template: str | None, context: TemplateContext) -> str:
    """Renders a guild welcome message, falling back to `DEFAULT_WELCOME_TEMPLATE` when blank."""
    return render_application_template(
        template=template,
        default_template=DEFAULT_WELCOME_TEMPLATE,
        context=context,
    )


def render_rejection_message(*, template: str | None, context: TemplateContext) -> str:
    """Renders a guild rejection message, falling back to `DEFAULT_REJECTION_TEMPLATE` when blank."""
    return render_application_template(
        template=template,
        default_template=DEFAULT_REJECTION_TEMPLATE,
        context=context,
    )


def normalize_preferred_name(*, raw_name: str) -> str:
    """Normalizes a preferred name to a single visible line between 1 and 17 characters."""
    normalized = normalize_single_line(text=raw_name)
    if normalized is None:
        raise PreferredNameError.empty(
            min_length=PREFERRED_NAME_MIN_LENGTH,
            max_length=PREFERRED_NAME_MAX_LENGTH,
        )
    if len(normalized) > PREFERRED_NAME_MAX_LENGTH:
        raise PreferredNameError.too_long(
            actual_length=len(normalized),
            min_length=PREFERRED_NAME_MIN_LENGTH,
            max_length=PREFERRED_NAME_MAX_LENGTH,
        )
    return normalized


def build_server_nickname(*, preferred_name: str, character_name: str | None = None) -> str:
    """Builds a Discord server nickname within the 32-character cap from application snapshots."""
    normalized_preferred = normalize_preferred_name(raw_name=preferred_name)
    normalized_character = _normalize_optional_single_line(text=character_name)
    if normalized_character is None:
        return normalized_preferred

    combined = f"{normalized_character}{NICKNAME_SEPARATOR}{normalized_preferred}"
    if len(combined) <= DISCORD_NICKNAME_MAX_LENGTH:
        return combined

    # Keep the separator and preferred name intact by truncating the character name prefix.
    # Because preferred_name is capped at 17 chars and separator is 3 chars, max_character_len is at least 12.
    max_character_len = DISCORD_NICKNAME_MAX_LENGTH - len(NICKNAME_SEPARATOR) - len(normalized_preferred)
    truncated_character = _strip_trailing_space_and_zwj(text=normalized_character[:max_character_len])
    if not truncated_character or not has_visible_chars(text=truncated_character):
        return normalized_preferred
    return f"{truncated_character}{NICKNAME_SEPARATOR}{normalized_preferred}"


def build_application_thread_name(
    *,
    applicant_username: str,
    applicant_user_id: int,
    guild_name: str | None = None,
    guild_fallback_id: int | None = None,
) -> str:
    """Builds a channel-safe lowercase thread name within Discord's 100-character limit."""
    _validate_positive_int(value=applicant_user_id, field_name="applicant_user_id")
    user_slug = _slugify_thread_part(text=applicant_username) or f"user-{applicant_user_id}"

    if guild_name is None:
        if guild_fallback_id is not None:
            _validate_positive_int(value=guild_fallback_id, field_name="guild_fallback_id")
        return user_slug[:DISCORD_THREAD_NAME_MAX_LENGTH].rstrip("-")

    if guild_fallback_id is None:
        raise ValueError("guild_fallback_id is required when guild_name is provided")
    _validate_positive_int(value=guild_fallback_id, field_name="guild_fallback_id")

    guild_slug = _slugify_thread_part(text=guild_name) or f"guild-{guild_fallback_id}"
    # Reserve 1 character for the separating hyphen between username and guild name.
    user_part, guild_part = _fit_two_parts(
        first=user_slug,
        second=guild_slug,
        max_combined=DISCORD_THREAD_NAME_MAX_LENGTH - 1,
        strip_chars="-",
    )
    return f"{user_part}-{guild_part}"


def build_transcript_filename(
    *,
    applicant_username: str,
    applicant_user_id: int,
    guild_name: str,
    submitted_at: datetime,
    guild_fallback_id: int | None = None,
) -> str:
    """Builds a sanitized `.txt` transcript filename using the UTC submission date."""
    _validate_positive_int(value=applicant_user_id, field_name="applicant_user_id")
    if guild_fallback_id is not None:
        _validate_positive_int(value=guild_fallback_id, field_name="guild_fallback_id")

    utc_submitted_at = _to_utc(timestamp=submitted_at, field_name="submitted_at")
    date_str = utc_submitted_at.strftime("%Y-%m-%d")
    suffix = f"-application-{date_str}.txt"

    user_part = _sanitize_filename_part(text=applicant_username) or f"user-{applicant_user_id}"
    guild_fallback = f"guild-{guild_fallback_id}" if guild_fallback_id is not None else "guild"
    guild_part = _sanitize_filename_part(text=guild_name) or guild_fallback

    # Reserve space for the single hyphen between username and guild name plus the fixed suffix.
    fitted_user, fitted_guild = _fit_two_parts(
        first=user_part,
        second=guild_part,
        max_combined=MAX_TRANSCRIPT_FILENAME_LENGTH - len(suffix) - 1,
        strip_chars="._-",
    )
    return f"{fitted_user}-{fitted_guild}{suffix}"


def render_transcript_text(
    *,
    metadata: TranscriptMetadata,
    entries: Sequence[TranscriptQuestionAnswer],
) -> str:
    """Renders a clean UTF-8 LF `.txt` transcript from persisted application snapshots."""
    # Phase 1: Validate required metadata and entry integrity.
    _validate_positive_int(value=metadata.applicant_user_id, field_name="metadata.applicant_user_id")
    guild_name = normalize_single_line(text=metadata.guild_name)
    if guild_name is None:
        raise ValueError("metadata.guild_name must contain visible characters")

    if metadata.character_level is not None:
        _validate_non_negative_int(value=metadata.character_level, field_name="metadata.character_level")

    submitted_utc = (
        _to_utc(timestamp=metadata.submitted_at, field_name="metadata.submitted_at")
        if metadata.submitted_at is not None
        else None
    )
    edited_utc = (
        _to_utc(timestamp=metadata.edited_at, field_name="metadata.edited_at")
        if metadata.edited_at is not None
        else None
    )

    if not entries:
        raise ValueError("entries must contain at least one question and answer")

    seen_numbers: set[int] = set()
    for entry in entries:
        _validate_positive_int(value=entry.question_number, field_name="entry.question_number")
        if entry.question_number in seen_numbers:
            raise ValueError(f"entries contains duplicate question number {entry.question_number}")
        seen_numbers.add(entry.question_number)

    # Phase 2: Build the transcript header using only populated snapshot fields.
    display_name = normalize_single_line(text=metadata.applicant_display_name) or f"User {metadata.applicant_user_id}"
    username = normalize_single_line(text=metadata.applicant_username) or f"user-{metadata.applicant_user_id}"

    lines = [
        "Guild Application Transcript",
        "============================",
        f"Guild: {guild_name}",
        f"Applicant: {display_name} (@{username}, ID: {metadata.applicant_user_id})",
    ]
    if submitted_utc is not None:
        lines.append(f"Submitted (UTC): {submitted_utc.strftime(_TRANSCRIPT_TIMESTAMP_FORMAT)} UTC")
    if edited_utc is not None:
        lines.append(f"Last Edited (UTC): {edited_utc.strftime(_TRANSCRIPT_TIMESTAMP_FORMAT)} UTC")

    preferred_name = _normalize_optional_single_line(text=metadata.preferred_name)
    if preferred_name is not None:
        lines.append(f"Preferred Name: {preferred_name}")

    timezone_name = _normalize_optional_single_line(text=metadata.timezone)
    if timezone_name is not None:
        lines.append(f"Timezone: {timezone_name}")

    character_name = _normalize_optional_single_line(text=metadata.character_name)
    if character_name is not None:
        character_details: list[str] = []
        character_job = _normalize_optional_single_line(text=metadata.character_job)
        level_job_parts: list[str] = []
        if metadata.character_level is not None:
            level_job_parts.append(f"Lv. {metadata.character_level}")
        if character_job is not None:
            level_job_parts.append(character_job)
        if level_job_parts:
            character_details.append(" ".join(level_job_parts))

        character_guild = _normalize_optional_single_line(text=metadata.character_guild)
        if character_guild is not None:
            character_details.append(f"Guild: {character_guild}")

        if character_details:
            lines.append(f"Character: {character_name} ({', '.join(character_details)})")
        else:
            lines.append(f"Character: {character_name}")

    # Phase 3: Append numbered questions and multiline answers sorted by question number.
    lines.extend(["", "Responses", "---------"])
    for index, entry in enumerate(sorted(entries, key=lambda row: row.question_number)):
        if index > 0:
            lines.append("")
        normalized_prompt = normalize_single_line(text=entry.prompt) or "(blank question)"
        normalized_answer = normalize_multiline(text=entry.answer) or "(blank answer)"
        lines.append(f"Q{entry.question_number}: {normalized_prompt}")
        lines.append(f"A{entry.question_number}:")
        lines.append(normalized_answer)

    return "\n".join(lines) + "\n"


def build_transcript_buffer(
    *,
    metadata: TranscriptMetadata,
    entries: Sequence[TranscriptQuestionAnswer],
) -> io.BytesIO:
    """Encodes a rendered application transcript into an in-memory UTF-8 `BytesIO` buffer."""
    text = render_transcript_text(metadata=metadata, entries=entries)
    buffer = io.BytesIO(text.encode("utf-8"))
    buffer.seek(0)
    return buffer
