"""Typed domain validation errors for guild application answer parsing and merging."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from services.errors import ServiceError


class AnswerParseErrorCode(StrEnum):
    """Structured error codes for guild application answer parsing and merging."""

    TOO_MANY_MESSAGES = "guild_application_answers_too_many_messages"
    NO_ANSWERS = "guild_application_answers_no_answers"
    OUT_OF_RANGE_QUESTIONS = "guild_application_answers_out_of_range_questions"
    DUPLICATE_QUESTIONS = "guild_application_answers_duplicate_questions"
    BLANK_ANSWERS = "guild_application_answers_blank_answers"
    MISSING_QUESTIONS = "guild_application_answers_missing_questions"
    ANSWER_TOO_LONG = "guild_application_answers_answer_too_long"
    TOTAL_LENGTH_EXCEEDED = "guild_application_answers_total_length_exceeded"


@dataclass(frozen=True, slots=True, kw_only=True)
class AnswerLengthViolation:
    """Length violation metadata for a single over-limit answer."""

    question_number: int
    actual_length: int


@dataclass(frozen=True, slots=True, kw_only=True)
class AnswerParseErrorContext:
    """Structured metadata attached to guild application answer parse failures."""

    question_count: int | None = None
    question_numbers: tuple[int, ...] = ()
    length_violations: tuple[AnswerLengthViolation, ...] = ()
    limit: int | None = None
    actual_count: int | None = None
    actual_length: int | None = None
    is_revision: bool = False


class AnswerParseError(ServiceError[AnswerParseErrorCode, AnswerParseErrorContext]):
    """Domain validation error raised when guild application answers cannot be parsed or merged."""

    @classmethod
    def too_many_messages(
        cls,
        *,
        actual_count: int,
        max_messages: int,
        is_revision: bool = False,
    ) -> Self:
        return cls(
            code=AnswerParseErrorCode.TOO_MANY_MESSAGES,
            context=AnswerParseErrorContext(
                limit=max_messages,
                actual_count=actual_count,
                is_revision=is_revision,
            ),
        )

    @classmethod
    def no_answers(cls, *, question_count: int, is_revision: bool = False) -> Self:
        return cls(
            code=AnswerParseErrorCode.NO_ANSWERS,
            context=AnswerParseErrorContext(
                question_count=question_count,
                is_revision=is_revision,
            ),
        )

    @classmethod
    def out_of_range_questions(
        cls,
        *,
        question_numbers: Sequence[int],
        question_count: int,
        is_revision: bool = False,
    ) -> Self:
        resolved = tuple(question_numbers)
        if not resolved:
            raise ValueError("question_numbers must contain at least one question number")
        return cls(
            code=AnswerParseErrorCode.OUT_OF_RANGE_QUESTIONS,
            context=AnswerParseErrorContext(
                question_count=question_count,
                question_numbers=resolved,
                is_revision=is_revision,
            ),
        )

    @classmethod
    def duplicate_questions(
        cls,
        *,
        question_numbers: Sequence[int],
        question_count: int,
        is_revision: bool = False,
    ) -> Self:
        resolved = tuple(question_numbers)
        if not resolved:
            raise ValueError("question_numbers must contain at least one question number")
        return cls(
            code=AnswerParseErrorCode.DUPLICATE_QUESTIONS,
            context=AnswerParseErrorContext(
                question_count=question_count,
                question_numbers=resolved,
                is_revision=is_revision,
            ),
        )

    @classmethod
    def blank_answers(
        cls,
        *,
        question_numbers: Sequence[int],
        question_count: int,
        is_revision: bool = False,
    ) -> Self:
        resolved = tuple(question_numbers)
        if not resolved:
            raise ValueError("question_numbers must contain at least one question number")
        return cls(
            code=AnswerParseErrorCode.BLANK_ANSWERS,
            context=AnswerParseErrorContext(
                question_count=question_count,
                question_numbers=resolved,
                is_revision=is_revision,
            ),
        )

    @classmethod
    def missing_questions(
        cls,
        *,
        question_numbers: Sequence[int],
        question_count: int,
    ) -> Self:
        resolved = tuple(question_numbers)
        if not resolved:
            raise ValueError("question_numbers must contain at least one question number")
        return cls(
            code=AnswerParseErrorCode.MISSING_QUESTIONS,
            context=AnswerParseErrorContext(
                question_count=question_count,
                question_numbers=resolved,
                is_revision=False,
            ),
        )

    @classmethod
    def answer_too_long(
        cls,
        *,
        violations: Sequence[AnswerLengthViolation],
        max_length: int,
        is_revision: bool = False,
    ) -> Self:
        resolved = tuple(violations)
        if not resolved:
            raise ValueError("violations must contain at least one AnswerLengthViolation")
        return cls(
            code=AnswerParseErrorCode.ANSWER_TOO_LONG,
            context=AnswerParseErrorContext(
                length_violations=resolved,
                limit=max_length,
                is_revision=is_revision,
            ),
        )

    @classmethod
    def total_length_exceeded(
        cls,
        *,
        actual_length: int,
        max_length: int,
        is_revision: bool = False,
    ) -> Self:
        return cls(
            code=AnswerParseErrorCode.TOTAL_LENGTH_EXCEEDED,
            context=AnswerParseErrorContext(
                limit=max_length,
                actual_length=actual_length,
                is_revision=is_revision,
            ),
        )
