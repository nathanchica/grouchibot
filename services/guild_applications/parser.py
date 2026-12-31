"""Pure numbered-answer and revision parser for guild application thread scans."""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from services.guild_applications.parser_errors import AnswerLengthViolation, AnswerParseError
from utils.validation import is_strict_int

MAX_SCANNED_MESSAGES: Final[int] = 500
MAX_ANSWER_LENGTH: Final[int] = 4_000
MAX_TOTAL_ANSWERS_LENGTH: Final[int] = 100_000

_DEFAULT_ATTACHMENT_FILENAME: Final[str] = "file"
_ZERO_WIDTH_JOINER: Final[str] = "\u200d"
# Unicode general category prefixes for control/format (C), separator (Z), and combining mark (M) characters.
_INVISIBLE_CATEGORY_PREFIXES: Final[frozenset[str]] = frozenset({"C", "Z", "M"})
# Clamp digit prefixes longer than 1,000 digits (reachable inside a 2,000-character Discord message)
# to guard int() conversion against Python's int_max_str_digits limit.
_MAX_PARSED_QUESTION_NUMBER_DIGITS: Final[int] = 1_000
# Match lines like "1. Answer", "1) Answer", or standalone "1." followed by a newline.
# Require whitespace or end-of-line after "." or ")" so decimals like "1.5 hours" do not split.
_NUMBERED_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*([0-9]+)[.)](?:\s+(.*)|\s*)$")


@dataclass(frozen=True, slots=True, kw_only=True)
class ScannedThreadMessage:
    """Plain representation of a scanned Discord thread message."""

    content: str = ""
    attachment_filenames: tuple[str, ...] = ()
    author_id: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedAnswer:
    """Single validated answer keyed by its 1-based question number."""

    question_number: int
    answer: str


@dataclass(slots=True, kw_only=True)
class _RawNumberedEntry:
    """Mutable accumulator for lines belonging to a single numbered entry during scanning."""

    question_number: int
    lines: list[str]


def _strip_unsafe_chars(*, text: str) -> str:
    """Removes control characters (except whitespace) and Unicode Cf characters except ZWJ."""
    cleaned_chars: list[str] = []
    for ch in text:
        category = unicodedata.category(ch)
        # Keep ZWJ (U+200D) so multi-codepoint emojis stay intact.
        if category == "Cf" and ch != _ZERO_WIDTH_JOINER:
            continue
        if category == "Cc" and not ch.isspace():
            continue
        cleaned_chars.append(ch)
    return "".join(cleaned_chars)


def _normalize_multiline_text(*, text: str) -> str:
    """Strips unsafe characters and normalizes CRLF/CR line endings to LF."""
    return _strip_unsafe_chars(text=text).replace("\r\n", "\n").replace("\r", "\n")


def _has_visible_chars(*, text: str) -> bool:
    """Returns True when text contains at least one visible non-format, non-mark character."""
    return any(unicodedata.category(ch)[0] not in _INVISIBLE_CATEGORY_PREFIXES for ch in text)


def _normalize_answer_text(*, text: str) -> str | None:
    """Cleans unsafe characters, normalizes line endings, and returns None if no visible text remains."""
    cleaned = _normalize_multiline_text(text=text).strip()
    if not cleaned or not _has_visible_chars(text=cleaned):
        return None
    return cleaned


def _parse_question_number(*, raw_digits: str, question_count: int) -> int:
    """Parses a matched question number string without risking int_max_str_digits errors."""
    stripped = raw_digits.lstrip("0")
    if not stripped:
        return 0
    # Clamp digit prefixes longer than 1,000 digits (reachable inside a 2,000-character Discord message)
    # to question_count + 1 to guard int() conversion against Python's int_max_str_digits limit.
    if len(stripped) > _MAX_PARSED_QUESTION_NUMBER_DIGITS:
        return question_count + 1
    return int(stripped)


def _validate_question_count(*, question_count: int) -> None:
    """Ensures question_count is a positive non-bool integer."""
    if not is_strict_int(question_count) or question_count < 1:
        raise ValueError("question_count must be a positive integer")


def _validate_scan_limit(
    *,
    messages: Sequence[ScannedThreadMessage],
    scanned_message_count: int | None,
    is_revision: bool,
) -> None:
    """Checks the total scanned message count (including non-applicant messages) against the cap."""
    if scanned_message_count is not None and (
        not is_strict_int(scanned_message_count) or scanned_message_count < len(messages)
    ):
        raise ValueError("scanned_message_count must be an integer >= len(messages)")

    effective_count = len(messages) if scanned_message_count is None else scanned_message_count
    if effective_count > MAX_SCANNED_MESSAGES:
        raise AnswerParseError.too_many_messages(
            actual_count=effective_count,
            max_messages=MAX_SCANNED_MESSAGES,
            is_revision=is_revision,
        )


def _validate_answer_lengths(*, answers: Sequence[ParsedAnswer], is_revision: bool) -> None:
    """Enforces per-answer and combined total character limits across answers."""
    violations = sorted(
        (
            AnswerLengthViolation(question_number=answer.question_number, actual_length=len(answer.answer))
            for answer in answers
            if len(answer.answer) > MAX_ANSWER_LENGTH
        ),
        key=lambda violation: violation.question_number,
    )
    if violations:
        raise AnswerParseError.answer_too_long(
            violations=violations,
            max_length=MAX_ANSWER_LENGTH,
            is_revision=is_revision,
        )

    total_length = sum(len(answer.answer) for answer in answers)
    if total_length > MAX_TOTAL_ANSWERS_LENGTH:
        raise AnswerParseError.total_length_exceeded(
            actual_length=total_length,
            max_length=MAX_TOTAL_ANSWERS_LENGTH,
            is_revision=is_revision,
        )


def _validate_and_normalize_entries(
    *,
    entries: Sequence[tuple[int, str]],
    question_count: int,
    is_revision: bool,
) -> dict[int, str]:
    """Validates question ranges, duplicates, and blanks in priority order and returns normalized text."""
    out_of_range = tuple(
        sorted(
            {
                question_number
                for question_number, _ in entries
                if question_number < 1 or question_number > question_count
            }
        )
    )
    if out_of_range:
        raise AnswerParseError.out_of_range_questions(
            question_numbers=out_of_range,
            question_count=question_count,
            is_revision=is_revision,
        )

    counts: dict[int, int] = {}
    for question_number, _ in entries:
        counts[question_number] = counts.get(question_number, 0) + 1
    duplicates = tuple(sorted(number for number, count in counts.items() if count > 1))
    if duplicates:
        raise AnswerParseError.duplicate_questions(
            question_numbers=duplicates,
            question_count=question_count,
            is_revision=is_revision,
        )

    blank_numbers: list[int] = []
    normalized_by_number: dict[int, str] = {}
    for question_number, raw_text in entries:
        normalized = _normalize_answer_text(text=raw_text)
        if normalized is None:
            blank_numbers.append(question_number)
        else:
            normalized_by_number[question_number] = normalized

    if blank_numbers:
        raise AnswerParseError.blank_answers(
            question_numbers=sorted(blank_numbers),
            question_count=question_count,
            is_revision=is_revision,
        )

    return normalized_by_number


def _parse_messages(
    *,
    messages: Sequence[ScannedThreadMessage],
    question_count: int,
    applicant_user_id: int | None,
    scanned_message_count: int | None,
    require_all_questions: bool,
    is_revision: bool,
) -> tuple[ParsedAnswer, ...]:
    """Shared scanner and validator for initial submissions and post-submission revisions."""
    # Phase 1: Validate inputs and enforce the 500-message history cap before author filtering
    # so bot and admin messages still count toward the scan ceiling.
    _validate_question_count(question_count=question_count)
    if applicant_user_id is not None and not is_strict_int(applicant_user_id):
        raise ValueError("applicant_user_id must be an integer")
    _validate_scan_limit(
        messages=messages,
        scanned_message_count=scanned_message_count,
        is_revision=is_revision,
    )

    if applicant_user_id is None:
        relevant_messages = messages
    else:
        relevant_messages = [message for message in messages if message.author_id == applicant_user_id]

    # Phase 2: Combine text with sanitized attachment notations and scan line by line.
    raw_entries: list[_RawNumberedEntry] = []
    all_lines: list[str] = []

    for message in relevant_messages:
        combined = append_attachment_notations(
            content=message.content,
            attachment_filenames=message.attachment_filenames,
        )
        cleaned = _normalize_multiline_text(text=combined)
        if not cleaned or not _has_visible_chars(text=cleaned):
            continue

        for line in cleaned.split("\n"):
            all_lines.append(line)
            match = _NUMBERED_LINE_RE.match(line)
            if match is not None:
                question_number = _parse_question_number(
                    raw_digits=match.group(1),
                    question_count=question_count,
                )
                first_line = match.group(2)
                entry_lines = [first_line] if first_line is not None else []
                raw_entries.append(_RawNumberedEntry(question_number=question_number, lines=entry_lines))
            elif raw_entries:
                # Attach non-numbered continuation lines and follow-up messages to the active entry.
                raw_entries[-1].lines.append(line)

    # Phase 3: Handle plain-text fallback when there is only one question and no numbered prefix.
    if not raw_entries:
        if question_count == 1:
            plain_text = _normalize_answer_text(text="\n".join(all_lines))
            if plain_text is not None:
                single_answer = (ParsedAnswer(question_number=1, answer=plain_text),)
                _validate_answer_lengths(answers=single_answer, is_revision=is_revision)
                return single_answer
        raise AnswerParseError.no_answers(question_count=question_count, is_revision=is_revision)

    # Phase 4: Validate parsed entries in deterministic priority order.
    normalized_by_number = _validate_and_normalize_entries(
        entries=[(entry.question_number, "\n".join(entry.lines)) for entry in raw_entries],
        question_count=question_count,
        is_revision=is_revision,
    )

    if require_all_questions:
        missing = tuple(number for number in range(1, question_count + 1) if number not in normalized_by_number)
        if missing:
            raise AnswerParseError.missing_questions(
                question_numbers=missing,
                question_count=question_count,
            )

    parsed = tuple(
        ParsedAnswer(question_number=number, answer=normalized_by_number[number])
        for number in sorted(normalized_by_number)
    )
    _validate_answer_lengths(answers=parsed, is_revision=is_revision)
    return parsed


def format_attachment_notation(*, filename: str) -> str:
    """Formats a single attachment filename into a safe single-line `[Attachment: <name>]` tag."""
    # Collapse whitespace and strip control chars so crafted filenames cannot inject newline prefixes.
    cleaned = " ".join(_strip_unsafe_chars(text=filename).split())
    if not cleaned or not _has_visible_chars(text=cleaned):
        cleaned = _DEFAULT_ATTACHMENT_FILENAME
    return f"[Attachment: {cleaned}]"


def append_attachment_notations(*, content: str, attachment_filenames: Sequence[str]) -> str:
    """Appends `[Attachment: <filename>]` lines to a message body when attachments are present."""
    if not attachment_filenames:
        return content

    notation_block = "\n".join(format_attachment_notation(filename=name) for name in attachment_filenames)
    cleaned_content = _normalize_multiline_text(text=content)
    # Treat messages containing only whitespace, format chars, or combining marks as attachment-only.
    if not cleaned_content.strip() or not _has_visible_chars(text=cleaned_content):
        return notation_block
    return f"{cleaned_content.rstrip()}\n{notation_block}"


def parse_application_answers(
    *,
    messages: Sequence[ScannedThreadMessage],
    question_count: int,
    applicant_user_id: int | None = None,
    scanned_message_count: int | None = None,
) -> tuple[ParsedAnswer, ...]:
    """Parses and validates a complete set of numbered answers covering questions `1..question_count`."""
    return _parse_messages(
        messages=messages,
        question_count=question_count,
        applicant_user_id=applicant_user_id,
        scanned_message_count=scanned_message_count,
        require_all_questions=True,
        is_revision=False,
    )


def parse_answer_revisions(
    *,
    messages: Sequence[ScannedThreadMessage],
    question_count: int,
    applicant_user_id: int | None = None,
    scanned_message_count: int | None = None,
) -> tuple[ParsedAnswer, ...]:
    """Parses and validates a subset of numbered answer revisions within `1..question_count`."""
    return _parse_messages(
        messages=messages,
        question_count=question_count,
        applicant_user_id=applicant_user_id,
        scanned_message_count=scanned_message_count,
        require_all_questions=False,
        is_revision=True,
    )


def merge_answer_revisions(
    *,
    existing_answers: Sequence[ParsedAnswer],
    revisions: Sequence[ParsedAnswer],
) -> tuple[ParsedAnswer, ...]:
    """Merges validated answer revisions onto an existing `1..N` answer list and re-checks length caps."""
    # Phase 1: Validate existing answer integrity (expected to cover contiguous 1..N).
    if not existing_answers:
        raise ValueError("existing_answers must not be empty")

    existing_by_number: dict[int, str] = {}
    for answer in existing_answers:
        if not is_strict_int(answer.question_number):
            raise ValueError("existing_answers question_number values must be integers")
        if answer.question_number in existing_by_number:
            raise ValueError(f"existing_answers contains duplicate question number {answer.question_number}")
        existing_by_number[answer.question_number] = answer.answer

    question_count = len(existing_by_number)
    expected_numbers = set(range(1, question_count + 1))
    if set(existing_by_number) != expected_numbers:
        raise ValueError("existing_answers must contain contiguous question numbers 1..N")

    # Phase 2: Validate revisions in the same priority order used by parsing.
    if not revisions:
        raise AnswerParseError.no_answers(question_count=question_count, is_revision=True)

    for revision in revisions:
        if not is_strict_int(revision.question_number):
            raise ValueError("revisions question_number values must be integers")

    normalized_revisions = _validate_and_normalize_entries(
        entries=[(revision.question_number, revision.answer) for revision in revisions],
        question_count=question_count,
        is_revision=True,
    )

    # Phase 3: Apply updates in 1..N order and enforce per-answer and merged total limits.
    merged_by_number = dict(existing_by_number)
    merged_by_number.update(normalized_revisions)
    merged = tuple(
        ParsedAnswer(question_number=number, answer=merged_by_number[number]) for number in range(1, question_count + 1)
    )
    _validate_answer_lengths(answers=merged, is_revision=True)
    return merged
