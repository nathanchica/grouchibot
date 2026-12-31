import ast
from pathlib import Path

import pytest

from services.guild_applications.parser import (
    MAX_ANSWER_LENGTH,
    MAX_SCANNED_MESSAGES,
    MAX_TOTAL_ANSWERS_LENGTH,
    ParsedAnswer,
    ScannedThreadMessage,
    append_attachment_notations,
    format_attachment_notation,
    merge_answer_revisions,
    parse_answer_revisions,
    parse_application_answers,
)
from services.guild_applications.parser_errors import (
    AnswerLengthViolation,
    AnswerParseError,
    AnswerParseErrorCode,
)

_FORBIDDEN_IMPORT_ROOTS = frozenset({"cogs", "handlers", "views", "core", "data", "discord"})


def _msg(
    content: str = "",
    *,
    attachments: tuple[str, ...] = (),
    author_id: int | None = 100,
) -> ScannedThreadMessage:
    return ScannedThreadMessage(
        content=content,
        attachment_filenames=attachments,
        author_id=author_id,
    )


class TestAttachmentNotation:
    def test_format_attachment_notation_sanitizes_whitespace_and_control_chars(self) -> None:
        assert format_attachment_notation(filename="screenshot.png") == "[Attachment: screenshot.png]"
        assert (
            format_attachment_notation(filename="my\n2. spoofed\r\tfile\x00\u200b.png")
            == "[Attachment: my 2. spoofed file.png]"
        )

    def test_format_attachment_notation_falls_back_when_blank_or_invisible(self) -> None:
        assert format_attachment_notation(filename="   \n\t ") == "[Attachment: file]"
        assert format_attachment_notation(filename="\u200b\u2060") == "[Attachment: file]"

    def test_append_attachment_notations_handles_empty_and_non_empty_content(self) -> None:
        assert append_attachment_notations(content="hello", attachment_filenames=()) == "hello"
        assert (
            append_attachment_notations(content="", attachment_filenames=("a.png", "b.pdf"))
            == "[Attachment: a.png]\n[Attachment: b.pdf]"
        )
        assert (
            append_attachment_notations(content="\u200b   ", attachment_filenames=("only.png",))
            == "[Attachment: only.png]"
        )
        assert (
            append_attachment_notations(content="\u200d", attachment_filenames=("zwj.png",)) == "[Attachment: zwj.png]"
        )
        assert (
            append_attachment_notations(content="\u0301", attachment_filenames=("mark.png",))
            == "[Attachment: mark.png]"
        )
        assert (
            append_attachment_notations(content="1. Answer   \u200b", attachment_filenames=("trimmed.png",))
            == "1. Answer\n[Attachment: trimmed.png]"
        )
        assert (
            append_attachment_notations(content="1. Answer\n\u200b", attachment_filenames=("newline.png",))
            == "1. Answer\n[Attachment: newline.png]"
        )
        assert (
            append_attachment_notations(content="  - indented bullet\u200b ", attachment_filenames=("sub.png",))
            == "  - indented bullet\n[Attachment: sub.png]"
        )
        assert (
            append_attachment_notations(content="1. Here is proof   ", attachment_filenames=("gear.png",))
            == "1. Here is proof\n[Attachment: gear.png]"
        )
        assert (
            append_attachment_notations(content="1. Line one\r\nLine two\r", attachment_filenames=("crlf.png",))
            == "1. Line one\nLine two\n[Attachment: crlf.png]"
        )

    def test_crafted_attachment_filename_cannot_spoof_numbered_answer(self) -> None:
        result = parse_application_answers(
            messages=[
                _msg("1. Real answer", attachments=("pic\n2. Fake answer.png",)),
                _msg("2. Actual second answer"),
            ],
            question_count=2,
        )
        assert result == (
            ParsedAnswer(
                question_number=1,
                answer="Real answer\n[Attachment: pic 2. Fake answer.png]",
            ),
            ParsedAnswer(question_number=2, answer="Actual second answer"),
        )

    def test_attachment_only_followup_attaches_to_preceding_answer(self) -> None:
        result = parse_application_answers(
            messages=[
                _msg("1. My gear:"),
                _msg(attachments=("stats.png", "weapon.png")),
                _msg("2. Ready to boss"),
            ],
            question_count=2,
        )
        assert result == (
            ParsedAnswer(
                question_number=1,
                answer="My gear:\n[Attachment: stats.png]\n[Attachment: weapon.png]",
            ),
            ParsedAnswer(question_number=2, answer="Ready to boss"),
        )

    def test_attachment_only_single_question_uses_plain_text_fallback(self) -> None:
        result = parse_application_answers(
            messages=[_msg(attachments=("proof.png",))],
            question_count=1,
        )
        assert result == (ParsedAnswer(question_number=1, answer="[Attachment: proof.png]"),)

    def test_attachment_on_stray_message_before_first_number_is_ignored(self) -> None:
        result = parse_application_answers(
            messages=[
                _msg("Oops wrong screenshot", attachments=("stray.png",)),
                _msg("1. Real answer", attachments=("real.png",)),
            ],
            question_count=1,
        )
        assert result == (
            ParsedAnswer(
                question_number=1,
                answer="Real answer\n[Attachment: real.png]",
            ),
        )

    def test_bare_numbered_prefix_with_attachment_same_or_followup_message(self) -> None:
        same_msg = parse_application_answers(
            messages=[_msg("1.", attachments=("gear.png",))],
            question_count=1,
        )
        assert same_msg == (ParsedAnswer(question_number=1, answer="[Attachment: gear.png]"),)

        followup_msg = parse_application_answers(
            messages=[
                _msg("1."),
                _msg(attachments=("stats.png",)),
            ],
            question_count=1,
        )
        assert followup_msg == (ParsedAnswer(question_number=1, answer="[Attachment: stats.png]"),)


class TestParseApplicationAnswers:
    def test_supports_dot_paren_newline_and_indentation_variants(self) -> None:
        result = parse_application_answers(
            messages=[
                _msg("  1. First\r\n2) Second\r3.\nThird line\n4.   \nFourth"),
            ],
            question_count=4,
        )
        assert result == (
            ParsedAnswer(question_number=1, answer="First"),
            ParsedAnswer(question_number=2, answer="Second"),
            ParsedAnswer(question_number=3, answer="Third line"),
            ParsedAnswer(question_number=4, answer="Fourth"),
        )

    def test_strips_invisible_format_chars_before_numbered_prefix(self) -> None:
        result = parse_application_answers(
            messages=[_msg("\ufeff\u200b1. Hello\n\u200b2. World")],
            question_count=2,
        )
        assert result == (
            ParsedAnswer(question_number=1, answer="Hello"),
            ParsedAnswer(question_number=2, answer="World"),
        )

    def test_preserves_zwj_emoji_and_strips_non_whitespace_control_chars(self) -> None:
        result = parse_application_answers(
            messages=[_msg("1. Family \U0001f468\u200d\U0001f469\u200d\U0001f467\x00!")],
            question_count=1,
        )
        assert result == (ParsedAnswer(question_number=1, answer="Family \U0001f468\u200d\U0001f469\u200d\U0001f467!"),)

    def test_preserves_multiline_subbullets_blank_lines_and_decimals(self) -> None:
        result = parse_application_answers(
            messages=[
                _msg(
                    "1. I play most evenings:\n"
                    "- Monday\n"
                    "* Tuesday\n"
                    "\n"
                    "2.5 hours per day\n"
                    "3.14 is not a question\n"
                    "2. Main is a bishop"
                )
            ],
            question_count=2,
        )
        assert result == (
            ParsedAnswer(
                question_number=1,
                answer="I play most evenings:\n- Monday\n* Tuesday\n\n2.5 hours per day\n3.14 is not a question",
            ),
            ParsedAnswer(question_number=2, answer="Main is a bishop"),
        )

    def test_attaches_followup_messages_and_ignores_leading_stray_text(self) -> None:
        result = parse_application_answers(
            messages=[
                _msg("Hey sorry let me type these out"),
                _msg("One more thought before I start"),
                _msg("1. Part A"),
                _msg("Part B"),
                _msg("2. Answer two"),
            ],
            question_count=2,
        )
        assert result == (
            ParsedAnswer(question_number=1, answer="Part A\nPart B"),
            ParsedAnswer(question_number=2, answer="Answer two"),
        )

    def test_returns_out_of_order_answers_sorted_by_question_number(self) -> None:
        result = parse_application_answers(
            messages=[_msg("3. Three\n1. One\n2. Two")],
            question_count=3,
        )
        assert result == (
            ParsedAnswer(question_number=1, answer="One"),
            ParsedAnswer(question_number=2, answer="Two"),
            ParsedAnswer(question_number=3, answer="Three"),
        )

    def test_single_question_plain_text_and_numbered_modes(self) -> None:
        plain = parse_application_answers(
            messages=[_msg("First message"), _msg("Second message")],
            question_count=1,
        )
        assert plain == (ParsedAnswer(question_number=1, answer="First message\nSecond message"),)

        numbered = parse_application_answers(
            messages=[_msg("Testing mic"), _msg("1. Actual answer")],
            question_count=1,
        )
        assert numbered == (ParsedAnswer(question_number=1, answer="Actual answer"),)

    def test_single_question_rejects_explicit_numbered_errors(self) -> None:
        with pytest.raises(AnswerParseError) as blank_exc:
            parse_application_answers(messages=[_msg("1.   ")], question_count=1)
        assert blank_exc.value.code is AnswerParseErrorCode.BLANK_ANSWERS
        assert blank_exc.value.context.question_numbers == (1,)

        with pytest.raises(AnswerParseError) as range_exc:
            parse_application_answers(messages=[_msg("2. Wrong")], question_count=1)
        assert range_exc.value.code is AnswerParseErrorCode.OUT_OF_RANGE_QUESTIONS
        assert range_exc.value.context.question_numbers == (2,)

        with pytest.raises(AnswerParseError) as dup_exc:
            parse_application_answers(messages=[_msg("1. A\n1. B")], question_count=1)
        assert dup_exc.value.code is AnswerParseErrorCode.DUPLICATE_QUESTIONS
        assert dup_exc.value.context.question_numbers == (1,)

    def test_filters_by_applicant_user_id_while_counting_all_messages_for_limit(self) -> None:
        ok_messages = [
            _msg("Admin chatter", author_id=999),
            _msg("Bot notice", author_id=1),
            _msg("1. Applicant one", author_id=100),
            *(_msg("chatter", author_id=999) for _ in range(MAX_SCANNED_MESSAGES - 4)),
            _msg("2. Applicant two", author_id=100),
        ]
        assert len(ok_messages) == MAX_SCANNED_MESSAGES
        result = parse_application_answers(
            messages=ok_messages,
            question_count=2,
            applicant_user_id=100,
        )
        assert result == (
            ParsedAnswer(question_number=1, answer="Applicant one"),
            ParsedAnswer(question_number=2, answer="Applicant two"),
        )

        too_many_messages = [*ok_messages, _msg("extra admin line", author_id=999)]
        assert len(too_many_messages) == MAX_SCANNED_MESSAGES + 1
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=too_many_messages,
                question_count=2,
                applicant_user_id=100,
            )
        assert exc_info.value.code is AnswerParseErrorCode.TOO_MANY_MESSAGES
        assert exc_info.value.context.actual_count == MAX_SCANNED_MESSAGES + 1
        assert exc_info.value.context.limit == MAX_SCANNED_MESSAGES
        assert exc_info.value.context.is_revision is False

    def test_scanned_message_count_override_triggers_limit_error(self) -> None:
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg("1. Only applicant message")],
                question_count=1,
                scanned_message_count=MAX_SCANNED_MESSAGES + 1,
            )
        assert exc_info.value.code is AnswerParseErrorCode.TOO_MANY_MESSAGES
        assert exc_info.value.context.actual_count == MAX_SCANNED_MESSAGES + 1

    def test_supports_fifty_questions(self) -> None:
        messages = [_msg(f"{i}. Answer {i}") for i in range(1, 51)]
        result = parse_application_answers(messages=messages, question_count=50)
        assert len(result) == 50
        assert result[0] == ParsedAnswer(question_number=1, answer="Answer 1")
        assert result[-1] == ParsedAnswer(question_number=50, answer="Answer 50")


class TestValidationErrorsAndBoundaries:
    def test_no_answers_errors(self) -> None:
        for messages, question_count in (
            ([], 1),
            ([_msg("   "), _msg("\u200b\u2060")], 1),
            ([_msg("just chatting without numbers")], 2),
        ):
            with pytest.raises(AnswerParseError) as exc_info:
                parse_application_answers(messages=messages, question_count=question_count)
            assert exc_info.value.code is AnswerParseErrorCode.NO_ANSWERS
            assert exc_info.value.context.question_count == question_count

    def test_out_of_range_questions_including_zero_and_huge_digits(self) -> None:
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg("0. zero\n1. ok\n3. high\n3. high dup")],
                question_count=2,
            )
        assert exc_info.value.code is AnswerParseErrorCode.OUT_OF_RANGE_QUESTIONS
        assert exc_info.value.context.question_numbers == (0, 3)

        huge = "9" * 5_000
        with pytest.raises(AnswerParseError) as huge_exc:
            parse_application_answers(
                messages=[_msg(f"{huge}. huge")],
                question_count=2,
            )
        assert huge_exc.value.code is AnswerParseErrorCode.OUT_OF_RANGE_QUESTIONS
        assert huge_exc.value.context.question_numbers == (3,)

    def test_duplicate_questions_across_messages_and_leading_zeros(self) -> None:
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg("1. first"), _msg("01. duplicate"), _msg("2. second")],
                question_count=2,
            )
        assert exc_info.value.code is AnswerParseErrorCode.DUPLICATE_QUESTIONS
        assert exc_info.value.context.question_numbers == (1,)

    def test_blank_answers_detected_for_empty_trailing_and_invisible(self) -> None:
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg("1.\n2. ok\n3. \u200b\n4.")],
                question_count=4,
            )
        assert exc_info.value.code is AnswerParseErrorCode.BLANK_ANSWERS
        assert exc_info.value.context.question_numbers == (1, 3, 4)

    def test_missing_questions_reported_sorted(self) -> None:
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg("stray intro"), _msg("2. only two")],
                question_count=4,
            )
        assert exc_info.value.code is AnswerParseErrorCode.MISSING_QUESTIONS
        assert exc_info.value.context.question_numbers == (1, 3, 4)
        assert exc_info.value.context.question_count == 4

    def test_error_priority_order(self) -> None:
        # Out-of-range beats duplicate, blank, missing, and length errors.
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg(f"1.\n1. {'a' * (MAX_ANSWER_LENGTH + 1)}\n9. bad")],
                question_count=3,
            )
        assert exc_info.value.code is AnswerParseErrorCode.OUT_OF_RANGE_QUESTIONS

        # Duplicate beats blank, missing, and length errors.
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg(f"1.\n1. {'a' * (MAX_ANSWER_LENGTH + 1)}")],
                question_count=3,
            )
        assert exc_info.value.code is AnswerParseErrorCode.DUPLICATE_QUESTIONS

        # Blank beats missing and length errors.
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg(f"1.\n2. {'a' * (MAX_ANSWER_LENGTH + 1)}")],
                question_count=3,
            )
        assert exc_info.value.code is AnswerParseErrorCode.BLANK_ANSWERS

        # Missing beats length errors.
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[_msg(f"1. {'a' * (MAX_ANSWER_LENGTH + 1)}")],
                question_count=2,
            )
        assert exc_info.value.code is AnswerParseErrorCode.MISSING_QUESTIONS

    def test_per_answer_length_boundary(self) -> None:
        exact = parse_application_answers(
            messages=[_msg(f"1. {'a' * MAX_ANSWER_LENGTH}")],
            question_count=1,
        )
        assert len(exact[0].answer) == MAX_ANSWER_LENGTH

        with pytest.raises(AnswerParseError) as plain_exc:
            parse_application_answers(
                messages=[_msg("p" * (MAX_ANSWER_LENGTH + 1))],
                question_count=1,
            )
        assert plain_exc.value.code is AnswerParseErrorCode.ANSWER_TOO_LONG
        assert plain_exc.value.context.length_violations == (
            AnswerLengthViolation(question_number=1, actual_length=MAX_ANSWER_LENGTH + 1),
        )

        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(
                messages=[
                    _msg(f"2. {'b' * (MAX_ANSWER_LENGTH + 5)}"),
                    _msg(f"1. {'a' * (MAX_ANSWER_LENGTH + 1)}"),
                ],
                question_count=2,
            )
        assert exc_info.value.code is AnswerParseErrorCode.ANSWER_TOO_LONG
        assert exc_info.value.context.limit == MAX_ANSWER_LENGTH
        assert exc_info.value.context.length_violations == (
            AnswerLengthViolation(question_number=1, actual_length=MAX_ANSWER_LENGTH + 1),
            AnswerLengthViolation(question_number=2, actual_length=MAX_ANSWER_LENGTH + 5),
        )

    def test_total_length_boundary(self) -> None:
        exact_messages = [_msg(f"{i}. {'x' * MAX_ANSWER_LENGTH}") for i in range(1, 26)]
        exact_result = parse_application_answers(messages=exact_messages, question_count=25)
        assert sum(len(answer.answer) for answer in exact_result) == MAX_TOTAL_ANSWERS_LENGTH

        over_messages = [*exact_messages, _msg("26. z")]
        with pytest.raises(AnswerParseError) as exc_info:
            parse_application_answers(messages=over_messages, question_count=26)
        assert exc_info.value.code is AnswerParseErrorCode.TOTAL_LENGTH_EXCEEDED
        assert exc_info.value.context.actual_length == MAX_TOTAL_ANSWERS_LENGTH + 1
        assert exc_info.value.context.limit == MAX_TOTAL_ANSWERS_LENGTH


class TestRevisionsAndMerge:
    def test_parse_answer_revisions_allows_subset_and_ignores_leading_stray_text(self) -> None:
        revisions = parse_answer_revisions(
            messages=[
                _msg("Updating just two answers:"),
                _msg("7. Revised seven", attachments=("update.png",)),
                _msg("3. Revised three"),
            ],
            question_count=10,
        )
        assert revisions == (
            ParsedAnswer(question_number=3, answer="Revised three"),
            ParsedAnswer(question_number=7, answer="Revised seven\n[Attachment: update.png]"),
        )

    def test_parse_answer_revisions_supports_single_question_plain_text(self) -> None:
        revisions = parse_answer_revisions(
            messages=[_msg("Updated plain text")],
            question_count=1,
        )
        assert revisions == (ParsedAnswer(question_number=1, answer="Updated plain text"),)

    def test_parse_answer_revisions_marks_errors_as_revision(self) -> None:
        with pytest.raises(AnswerParseError) as no_ans:
            parse_answer_revisions(messages=[_msg("just chatting")], question_count=3)
        assert no_ans.value.code is AnswerParseErrorCode.NO_ANSWERS
        assert no_ans.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as oor:
            parse_answer_revisions(messages=[_msg("4. out of range")], question_count=3)
        assert oor.value.code is AnswerParseErrorCode.OUT_OF_RANGE_QUESTIONS
        assert oor.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as dup:
            parse_answer_revisions(messages=[_msg("1. a\n1. b")], question_count=3)
        assert dup.value.code is AnswerParseErrorCode.DUPLICATE_QUESTIONS
        assert dup.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as blank:
            parse_answer_revisions(messages=[_msg("2.   ")], question_count=3)
        assert blank.value.code is AnswerParseErrorCode.BLANK_ANSWERS
        assert blank.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as too_long:
            parse_answer_revisions(
                messages=[_msg(f"1. {'x' * (MAX_ANSWER_LENGTH + 1)}")],
                question_count=3,
            )
        assert too_long.value.code is AnswerParseErrorCode.ANSWER_TOO_LONG
        assert too_long.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as too_many:
            parse_answer_revisions(
                messages=[_msg("1. ok")],
                question_count=3,
                scanned_message_count=MAX_SCANNED_MESSAGES + 1,
            )
        assert too_many.value.code is AnswerParseErrorCode.TOO_MANY_MESSAGES
        assert too_many.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as total_exc:
            parse_answer_revisions(
                messages=[_msg(f"{i}. {'x' * MAX_ANSWER_LENGTH}") for i in range(1, 26)] + [_msg("26. z")],
                question_count=26,
            )
        assert total_exc.value.code is AnswerParseErrorCode.TOTAL_LENGTH_EXCEEDED
        assert total_exc.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as filtered_exc:
            parse_answer_revisions(
                messages=[_msg("1. Admin message", author_id=999)],
                question_count=3,
                applicant_user_id=100,
            )
        assert filtered_exc.value.code is AnswerParseErrorCode.NO_ANSWERS
        assert filtered_exc.value.context.is_revision is True

    def test_merge_answer_revisions_preserves_untouched_answers_and_sorts(self) -> None:
        existing = [
            ParsedAnswer(question_number=3, answer="Old 3"),
            ParsedAnswer(question_number=1, answer="Old 1"),
            ParsedAnswer(question_number=2, answer="Old 2"),
        ]
        revisions = [
            ParsedAnswer(question_number=2, answer="  New 2\r\nline 2  "),
        ]
        merged = merge_answer_revisions(existing_answers=existing, revisions=revisions)
        assert merged == (
            ParsedAnswer(question_number=1, answer="Old 1"),
            ParsedAnswer(question_number=2, answer="New 2\nline 2"),
            ParsedAnswer(question_number=3, answer="Old 3"),
        )

    def test_merge_answer_revisions_enforces_merged_total_cap(self) -> None:
        existing = [
            *(ParsedAnswer(question_number=i, answer="a" * MAX_ANSWER_LENGTH) for i in range(1, 25)),
            ParsedAnswer(question_number=25, answer="b" * (MAX_ANSWER_LENGTH - 10)),
            ParsedAnswer(question_number=26, answer="c" * 10),
        ]
        assert sum(len(answer.answer) for answer in existing) == MAX_TOTAL_ANSWERS_LENGTH

        exact_merged = merge_answer_revisions(
            existing_answers=existing,
            revisions=[ParsedAnswer(question_number=26, answer="d" * 10)],
        )
        assert sum(len(item.answer) for item in exact_merged) == MAX_TOTAL_ANSWERS_LENGTH
        assert exact_merged[-1] == ParsedAnswer(question_number=26, answer="d" * 10)

        with pytest.raises(AnswerParseError) as exc_info:
            merge_answer_revisions(
                existing_answers=existing,
                revisions=[ParsedAnswer(question_number=26, answer="c" * 11)],
            )
        assert exc_info.value.code is AnswerParseErrorCode.TOTAL_LENGTH_EXCEEDED
        assert exc_info.value.context.actual_length == MAX_TOTAL_ANSWERS_LENGTH + 1
        assert exc_info.value.context.is_revision is True

    def test_merge_answer_revisions_rejects_invalid_revisions(self) -> None:
        existing = [
            ParsedAnswer(question_number=1, answer="One"),
            ParsedAnswer(question_number=2, answer="Two"),
        ]

        with pytest.raises(AnswerParseError) as empty_exc:
            merge_answer_revisions(existing_answers=existing, revisions=[])
        assert empty_exc.value.code is AnswerParseErrorCode.NO_ANSWERS
        assert empty_exc.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as oor_exc:
            merge_answer_revisions(
                existing_answers=existing,
                revisions=[ParsedAnswer(question_number=3, answer="Three")],
            )
        assert oor_exc.value.code is AnswerParseErrorCode.OUT_OF_RANGE_QUESTIONS
        assert oor_exc.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as dup_exc:
            merge_answer_revisions(
                existing_answers=existing,
                revisions=[
                    ParsedAnswer(question_number=1, answer="A"),
                    ParsedAnswer(question_number=1, answer="B"),
                ],
            )
        assert dup_exc.value.code is AnswerParseErrorCode.DUPLICATE_QUESTIONS
        assert dup_exc.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as blank_exc:
            merge_answer_revisions(
                existing_answers=existing,
                revisions=[ParsedAnswer(question_number=1, answer="\u200b  ")],
            )
        assert blank_exc.value.code is AnswerParseErrorCode.BLANK_ANSWERS
        assert blank_exc.value.context.is_revision is True

        with pytest.raises(AnswerParseError) as long_exc:
            merge_answer_revisions(
                existing_answers=existing,
                revisions=[ParsedAnswer(question_number=1, answer="x" * (MAX_ANSWER_LENGTH + 1))],
            )
        assert long_exc.value.code is AnswerParseErrorCode.ANSWER_TOO_LONG
        assert long_exc.value.context.is_revision is True

    def test_merge_answer_revisions_rejects_corrupted_existing_answers(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            merge_answer_revisions(
                existing_answers=[],
                revisions=[ParsedAnswer(question_number=1, answer="One")],
            )

        with pytest.raises(ValueError, match="duplicate"):
            merge_answer_revisions(
                existing_answers=[
                    ParsedAnswer(question_number=1, answer="One"),
                    ParsedAnswer(question_number=1, answer="Dup"),
                ],
                revisions=[ParsedAnswer(question_number=1, answer="New")],
            )

        with pytest.raises(ValueError, match="contiguous"):
            merge_answer_revisions(
                existing_answers=[
                    ParsedAnswer(question_number=1, answer="One"),
                    ParsedAnswer(question_number=3, answer="Three"),
                ],
                revisions=[ParsedAnswer(question_number=1, answer="New")],
            )

        with pytest.raises(ValueError, match="integers"):
            merge_answer_revisions(
                existing_answers=[ParsedAnswer(question_number=True, answer="One")],
                revisions=[ParsedAnswer(question_number=1, answer="New")],
            )

        with pytest.raises(ValueError, match="integers"):
            merge_answer_revisions(
                existing_answers=[ParsedAnswer(question_number=1, answer="One")],
                revisions=[ParsedAnswer(question_number=True, answer="New")],
            )


class TestDefensiveGuardsAndPurity:
    def test_rejects_invalid_question_count_applicant_and_scanned_count(self) -> None:
        for bad_count in (0, -1, True):
            with pytest.raises(ValueError, match="question_count"):
                parse_application_answers(messages=[], question_count=bad_count)

        with pytest.raises(ValueError, match="applicant_user_id"):
            parse_application_answers(
                messages=[_msg("1. ok", author_id=1)],
                question_count=1,
                applicant_user_id=True,
            )

        for bad_scanned in (0, True):
            with pytest.raises(ValueError, match="scanned_message_count"):
                parse_application_answers(
                    messages=[_msg("1. ok")],
                    question_count=1,
                    scanned_message_count=bad_scanned,
                )

    def test_parser_module_has_no_forbidden_layer_imports(self) -> None:
        parser_path = Path(__file__).resolve().parents[3] / "services" / "guild_applications" / "parser.py"
        tree = ast.parse(parser_path.read_text(encoding="utf-8"))
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported_roots.add(node.module.split(".")[0])

        assert imported_roots.isdisjoint(_FORBIDDEN_IMPORT_ROOTS)
