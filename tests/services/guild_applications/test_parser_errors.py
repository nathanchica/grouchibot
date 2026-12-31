import ast
from pathlib import Path

import pytest

from services.guild_applications.parser_errors import (
    AnswerLengthViolation,
    AnswerParseError,
    AnswerParseErrorCode,
    AnswerParseErrorContext,
)

_FORBIDDEN_IMPORT_ROOTS = frozenset({"cogs", "handlers", "views", "core", "data", "discord"})


class TestAnswerParseErrorConstructors:
    def test_builds_expected_codes_and_contexts(self) -> None:
        too_many = AnswerParseError.too_many_messages(actual_count=501, max_messages=500, is_revision=True)
        assert too_many.code is AnswerParseErrorCode.TOO_MANY_MESSAGES
        assert too_many.context == AnswerParseErrorContext(limit=500, actual_count=501, is_revision=True)

        no_answers = AnswerParseError.no_answers(question_count=3, is_revision=True)
        assert no_answers.code is AnswerParseErrorCode.NO_ANSWERS
        assert no_answers.context == AnswerParseErrorContext(question_count=3, is_revision=True)

        out_of_range = AnswerParseError.out_of_range_questions(
            question_numbers=(0, 4),
            question_count=3,
            is_revision=False,
        )
        assert out_of_range.code is AnswerParseErrorCode.OUT_OF_RANGE_QUESTIONS
        assert out_of_range.context == AnswerParseErrorContext(
            question_count=3,
            question_numbers=(0, 4),
            is_revision=False,
        )

        duplicates = AnswerParseError.duplicate_questions(question_numbers=[2], question_count=3, is_revision=True)
        assert duplicates.code is AnswerParseErrorCode.DUPLICATE_QUESTIONS
        assert duplicates.context == AnswerParseErrorContext(
            question_count=3,
            question_numbers=(2,),
            is_revision=True,
        )

        blank = AnswerParseError.blank_answers(question_numbers=[1, 3], question_count=3, is_revision=False)
        assert blank.code is AnswerParseErrorCode.BLANK_ANSWERS
        assert blank.context == AnswerParseErrorContext(
            question_count=3,
            question_numbers=(1, 3),
            is_revision=False,
        )

        missing = AnswerParseError.missing_questions(question_numbers=[2], question_count=3)
        assert missing.code is AnswerParseErrorCode.MISSING_QUESTIONS
        assert missing.context == AnswerParseErrorContext(
            question_count=3,
            question_numbers=(2,),
            is_revision=False,
        )

        violation = AnswerLengthViolation(question_number=1, actual_length=4_001)
        too_long = AnswerParseError.answer_too_long(violations=[violation], max_length=4_000, is_revision=True)
        assert too_long.code is AnswerParseErrorCode.ANSWER_TOO_LONG
        assert too_long.context == AnswerParseErrorContext(
            length_violations=(violation,),
            limit=4_000,
            is_revision=True,
        )

        total_exceeded = AnswerParseError.total_length_exceeded(
            actual_length=100_001,
            max_length=100_000,
            is_revision=False,
        )
        assert total_exceeded.code is AnswerParseErrorCode.TOTAL_LENGTH_EXCEEDED
        assert total_exceeded.context == AnswerParseErrorContext(
            limit=100_000,
            actual_length=100_001,
            is_revision=False,
        )

    def test_error_constructors_reject_empty_sequences(self) -> None:
        with pytest.raises(ValueError, match="question_numbers"):
            AnswerParseError.out_of_range_questions(question_numbers=(), question_count=1)
        with pytest.raises(ValueError, match="question_numbers"):
            AnswerParseError.duplicate_questions(question_numbers=(), question_count=1)
        with pytest.raises(ValueError, match="question_numbers"):
            AnswerParseError.blank_answers(question_numbers=(), question_count=1)
        with pytest.raises(ValueError, match="question_numbers"):
            AnswerParseError.missing_questions(question_numbers=(), question_count=1)
        with pytest.raises(ValueError, match="violations"):
            AnswerParseError.answer_too_long(violations=(), max_length=4_000)


def test_parser_errors_module_has_no_forbidden_layer_imports() -> None:
    errors_path = Path(__file__).resolve().parents[3] / "services" / "guild_applications" / "parser_errors.py"
    tree = ast.parse(errors_path.read_text(encoding="utf-8"))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported_roots.add(node.module.split(".")[0])

    assert imported_roots.isdisjoint(_FORBIDDEN_IMPORT_ROOTS)
