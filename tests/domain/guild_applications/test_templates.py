import re
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from domain.guild_applications.constants import (
    DISCORD_THREAD_NAME_MAX_LENGTH,
    GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
    GUILD_APPLICATION_TEMPLATE_MAX_LENGTH,
    GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH,
)
from domain.guild_applications.template_errors import (
    PreferredNameError,
    PreferredNameErrorCode,
    PreferredNameErrorContext,
)
from domain.guild_applications.templates import (
    DEFAULT_REJECTION_TEMPLATE,
    DEFAULT_WELCOME_TEMPLATE,
    DISCORD_NICKNAME_MAX_LENGTH,
    PREFERRED_NAME_MIN_LENGTH,
    TemplateContext,
    TranscriptMetadata,
    TranscriptQuestionAnswer,
    build_application_thread_name,
    build_server_nickname,
    build_transcript_filename,
    encode_transcript_bytes,
    normalize_preferred_name,
    render_application_template,
    render_rejection_message,
    render_transcript_text,
    render_welcome_message,
)

_THREAD_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TRANSCRIPT_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _ctx(
    *,
    user_id: int = 123456789,
    guild_name: str = "Windia Knights",
    character_name: str | None = None,
    preferred_name: str | None = None,
) -> TemplateContext:
    return TemplateContext(
        user_id=user_id,
        guild_name=guild_name,
        character_name=character_name,
        preferred_name=preferred_name,
    )


def _metadata(
    *,
    guild_name: str = "Windia Knights",
    applicant_display_name: str = "Alice Display",
    applicant_username: str = "alice_dev",
    applicant_user_id: int = 42,
    submitted_at: datetime | None = datetime(2026, 12, 31, 4, 15, 30, tzinfo=UTC),
    edited_at: datetime | None = None,
    tz_name: str | None = None,
    character_name: str | None = None,
    character_job: str | None = None,
    character_level: int | None = None,
    character_guild: str | None = None,
    preferred_name: str | None = None,
) -> TranscriptMetadata:
    return TranscriptMetadata(
        guild_name=guild_name,
        applicant_display_name=applicant_display_name,
        applicant_username=applicant_username,
        applicant_user_id=applicant_user_id,
        submitted_at=submitted_at,
        edited_at=edited_at,
        timezone=tz_name,
        character_name=character_name,
        character_job=character_job,
        character_level=character_level,
        character_guild=character_guild,
        preferred_name=preferred_name,
    )


class TestTemplateRendering:
    def test_default_welcome_and_rejection_messages(self) -> None:
        context = _ctx(user_id=99, guild_name="MapleCrew")
        assert DEFAULT_WELCOME_TEMPLATE == "Welcome to {guild}, {user}!"
        assert render_welcome_message(template=None, context=context) == "Welcome to MapleCrew, <@99>!"
        assert render_rejection_message(template=None, context=context) == (
            "Thank you for applying to MapleCrew. Unfortunately, your application was not accepted at this time."
        )
        assert "{guild}" in DEFAULT_REJECTION_TEMPLATE

    def test_substitutes_all_placeholders(self) -> None:
        context = _ctx(
            user_id=7,
            guild_name="SkyGuild",
            character_name="HeroBob",
            preferred_name="Bob",
        )
        result = render_welcome_message(
            template="Hi {user} ({preferred_name} / {character}), welcome to {guild}!",
            context=context,
        )
        assert result == "Hi <@7> (Bob / HeroBob), welcome to SkyGuild!"

    def test_single_pass_prevents_recursive_placeholder_expansion(self) -> None:
        context = _ctx(
            user_id=10,
            guild_name="{preferred_name}",
            character_name="{user}",
            preferred_name="{character}",
        )
        result = render_welcome_message(
            template="{user} | {guild} | {character} | {preferred_name}",
            context=context,
        )
        assert result == "<@10> | {preferred_name} | {user} | {character}"
        assert GUILD_APPLICATION_TEMPLATE_MAX_LENGTH == 1_000

        # A literal absent placeholder inside a present value must remain verbatim and not collapse.
        literal_absent_ctx = _ctx(user_id=10, guild_name="Foo {character}", character_name=None)
        assert (
            render_welcome_message(
                template="Welcome to {guild}!",
                context=literal_absent_ctx,
            )
            == "Welcome to Foo {character}!"
        )

    def test_slash_separator_preserves_word_boundary_when_placeholder_absent(self) -> None:
        context = _ctx(user_id=1, guild_name="Windia", character_name=None, preferred_name="Bob")
        assert (
            render_welcome_message(
                template="Hi {preferred_name}/{character} welcome to {guild}!",
                context=context,
            )
            == "Hi Bob/ welcome to Windia!"
        )

    def test_unknown_placeholders_and_stray_braces_stay_untouched(self) -> None:
        context = _ctx(user_id=5, guild_name="Henesys")
        result = render_welcome_message(
            template="Hello {user}, {foo} {USER} {unclosed } stray!",
            context=context,
        )
        assert result == "Hello <@5>, {foo} {USER} {unclosed } stray!"

    def test_collapses_absent_optional_placeholders_cleanly(self) -> None:
        for absent in (None, "", "   \t ", "\u200b\u2060"):
            context = _ctx(user_id=1, guild_name="Kerning", character_name=absent, preferred_name=absent)
            assert render_welcome_message(template="Welcome {user} {character}!", context=context) == "Welcome <@1>!"
            assert (
                render_welcome_message(template="Welcome {character} {preferred_name} {user}!", context=context)
                == "Welcome <@1>!"
            )
            assert (
                render_welcome_message(template="Welcome ({character} {user})!", context=context) == "Welcome (<@1>)!"
            )
            assert (
                render_welcome_message(template="Welcome {user} {character} to {guild}.", context=context)
                == "Welcome <@1> to Kerning."
            )
            assert render_welcome_message(template="{character}   {user}", context=context) == "<@1>"
            assert render_welcome_message(template="{user}   {preferred_name}", context=context) == "<@1>"

    def test_multiline_drops_only_empty_placeholder_lines_and_collapses_adjacent_blanks(self) -> None:
        context = _ctx(user_id=12, guild_name="Orbis", character_name=None, preferred_name="Pat")
        template = "Welcome {user}!\n\n{character}\n\nPreferred: {preferred_name}\n\nSee you in {guild}."
        assert render_welcome_message(template=template, context=context) == (
            "Welcome <@12>!\n\nPreferred: Pat\n\nSee you in Orbis."
        )

    def test_empty_or_collapsed_custom_template_falls_back_to_default(self) -> None:
        context = _ctx(user_id=3, guild_name="ElNath")
        for template in (None, "", "   \n\t ", "\u200b", "{character}", "  {character}  {preferred_name} \n"):
            assert render_welcome_message(template=template, context=context) == "Welcome to ElNath, <@3>!"
            assert render_rejection_message(template=template, context=context) == (
                "Thank you for applying to ElNath. Unfortunately, your application was not accepted at this time."
            )

    def test_defensive_validation_rejects_bad_context_or_default_template(self) -> None:
        for bad_id in (0, -5, True):
            with pytest.raises(ValueError, match="user_id"):
                render_welcome_message(template=None, context=_ctx(user_id=bad_id))

        for bad_guild in ("", "   ", "\u200b"):
            with pytest.raises(ValueError, match="guild_name"):
                render_welcome_message(template=None, context=_ctx(guild_name=bad_guild))

        with pytest.raises(ValueError, match="default_template"):
            render_application_template(template=None, default_template="{character}", context=_ctx())


class TestPreferredNameAndNickname:
    def test_normalize_preferred_name_trims_collapses_and_keeps_zwj_emoji(self) -> None:
        assert normalize_preferred_name(raw_name="  Alice\t\nSmith \x00\u200b ") == "Alice Smith"
        assert normalize_preferred_name(raw_name="A") == "A"
        assert (
            normalize_preferred_name(raw_name="x" * GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH)
            == "x" * GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH
        )
        zwj_emoji = "\U0001f469\u200d\U0001f4bb"
        assert normalize_preferred_name(raw_name=f" {zwj_emoji} Dev ") == f"{zwj_emoji} Dev"

    def test_normalize_preferred_name_raises_typed_errors(self) -> None:
        for blank in ("", "   \n\t ", "\u200b\u2060", "\x00"):
            with pytest.raises(PreferredNameError) as exc_info:
                normalize_preferred_name(raw_name=blank)
            assert exc_info.value.code is PreferredNameErrorCode.EMPTY
            assert exc_info.value.context == PreferredNameErrorContext(
                min_length=PREFERRED_NAME_MIN_LENGTH,
                max_length=GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
            )

        with pytest.raises(PreferredNameError) as too_long_exc:
            normalize_preferred_name(raw_name="x" * (GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH + 1))
        assert too_long_exc.value.code is PreferredNameErrorCode.TOO_LONG
        assert too_long_exc.value.context == PreferredNameErrorContext(
            min_length=PREFERRED_NAME_MIN_LENGTH,
            max_length=GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
            actual_length=GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH + 1,
        )

    def test_build_server_nickname_handles_preferred_only_and_exact_boundary(self) -> None:
        assert build_server_nickname(preferred_name="  Alex ") == "Alex"
        assert build_server_nickname(preferred_name="Alex", character_name="   ") == "Alex"
        assert build_server_nickname(preferred_name="Alex", character_name="\u200b") == "Alex"
        assert build_server_nickname(preferred_name="Alex", character_name="HeroAlex") == "HeroAlex | Alex"

        exact_char = "C" * 12
        exact_pref = "P" * 17
        exact_nick = build_server_nickname(preferred_name=exact_pref, character_name=exact_char)
        assert exact_nick == f"{exact_char} | {exact_pref}"
        assert len(exact_nick) == DISCORD_NICKNAME_MAX_LENGTH

    def test_build_server_nickname_truncates_character_prefix_to_32_chars(self) -> None:
        long_char = "CharacterName TwentyFive!"
        long_pref = "P" * 17
        nick = build_server_nickname(preferred_name=long_pref, character_name=long_char)
        assert len(nick) == DISCORD_NICKNAME_MAX_LENGTH
        assert nick.endswith(f" | {long_pref}")
        prefix = nick[: -len(f" | {long_pref}")]
        assert prefix == prefix.rstrip()
        assert len(prefix) == 12

        # Cut lands right after a space at index 11; trailing whitespace must be stripped.
        spaced_nick = build_server_nickname(preferred_name=long_pref, character_name=f"{'A' * 11} {'B' * 10}")
        assert spaced_nick == f"{'A' * 11} | {long_pref}"

        # Cut lands right after a ZWJ or whitespace + ZWJ; both must be stripped before the separator.
        zwj_cut_nick = build_server_nickname(preferred_name=long_pref, character_name=f"{'A' * 11}\u200d{'B' * 5}")
        assert zwj_cut_nick == f"{'A' * 11} | {long_pref}"

        space_zwj_cut_nick = build_server_nickname(
            preferred_name=long_pref,
            character_name=f"{'A' * 10} \u200d{'B' * 5}",
        )
        assert space_zwj_cut_nick == f"{'A' * 10} | {long_pref}"

        # Prefix made purely of combining marks falls back to preferred name alone.
        invisible_prefix_nick = build_server_nickname(
            preferred_name=long_pref,
            character_name=f"{'\u0301' * 12}Hero",
        )
        assert invisible_prefix_nick == long_pref

        # Preferred name validation errors propagate through build_server_nickname.
        with pytest.raises(PreferredNameError) as exc_info:
            build_server_nickname(
                preferred_name="x" * (GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH + 1), character_name="Hero"
            )
        assert exc_info.value.code is PreferredNameErrorCode.TOO_LONG


class TestThreadNameBuilder:
    def test_builds_dedicated_and_shared_thread_names(self) -> None:
        assert (
            build_application_thread_name(
                applicant_username="Alice_Dev!!",
                applicant_user_id=101,
            )
            == "alice-dev"
        )
        assert (
            build_application_thread_name(
                applicant_username="José.Café",
                applicant_user_id=101,
                guild_name="Windia Knights!",
                guild_fallback_id=7,
            )
            == "jose-cafe-windia-knights"
        )

    def test_uses_fallbacks_for_non_ascii_or_symbol_only_names(self) -> None:
        assert build_application_thread_name(applicant_username="日本語🎉", applicant_user_id=555) == "user-555"
        assert (
            build_application_thread_name(
                applicant_username="!!!",
                applicant_user_id=555,
                guild_name="日本語",
                guild_fallback_id=9,
            )
            == "user-555-guild-9"
        )

    def test_enforces_100_char_cap_for_single_and_two_part_names(self) -> None:
        single = build_application_thread_name(applicant_username="a" * 150, applicant_user_id=1)
        assert len(single) == DISCORD_THREAD_NAME_MAX_LENGTH
        assert _THREAD_NAME_RE.fullmatch(single)

        long_both = build_application_thread_name(
            applicant_username="u" * 90,
            applicant_user_id=1,
            guild_name="g" * 90,
            guild_fallback_id=2,
        )
        assert len(long_both) <= DISCORD_THREAD_NAME_MAX_LENGTH
        assert _THREAD_NAME_RE.fullmatch(long_both)
        assert long_both.startswith("u" * 40)
        assert long_both.endswith("g" * 40)

        long_user_short_guild = build_application_thread_name(
            applicant_username="u" * 120,
            applicant_user_id=1,
            guild_name="maple",
            guild_fallback_id=2,
        )
        assert len(long_user_short_guild) == DISCORD_THREAD_NAME_MAX_LENGTH
        assert long_user_short_guild.endswith("-maple")

        short_user_long_guild = build_application_thread_name(
            applicant_username="alice",
            applicant_user_id=1,
            guild_name="g" * 120,
            guild_fallback_id=2,
        )
        assert len(short_user_long_guild) == DISCORD_THREAD_NAME_MAX_LENGTH
        assert short_user_long_guild.startswith("alice-")

        # Cut lands directly on a hyphen separator; trailing hyphens must be stripped cleanly.
        hyphen_cut_single = build_application_thread_name(applicant_username="a-" * 60, applicant_user_id=1)
        assert len(hyphen_cut_single) <= DISCORD_THREAD_NAME_MAX_LENGTH
        assert _THREAD_NAME_RE.fullmatch(hyphen_cut_single)

        hyphen_cut_both = build_application_thread_name(
            applicant_username="u-" * 45,
            applicant_user_id=1,
            guild_name="g-" * 45,
            guild_fallback_id=2,
        )
        assert len(hyphen_cut_both) <= DISCORD_THREAD_NAME_MAX_LENGTH
        assert _THREAD_NAME_RE.fullmatch(hyphen_cut_both)

    def test_defensive_validation_on_thread_name_ids(self) -> None:
        for bad_id in (0, -1, True):
            with pytest.raises(ValueError, match="applicant_user_id"):
                build_application_thread_name(applicant_username="alice", applicant_user_id=bad_id)

        with pytest.raises(ValueError, match="guild_fallback_id"):
            build_application_thread_name(
                applicant_username="alice",
                applicant_user_id=1,
                guild_name="Windia",
            )

        with pytest.raises(ValueError, match="guild_fallback_id"):
            build_application_thread_name(
                applicant_username="alice",
                applicant_user_id=1,
                guild_name="Windia",
                guild_fallback_id=True,
            )

        for bad_guild_id in (0, True):
            with pytest.raises(ValueError, match="guild_fallback_id"):
                build_application_thread_name(
                    applicant_username="alice",
                    applicant_user_id=1,
                    guild_name=None,
                    guild_fallback_id=bad_guild_id,
                )


class TestTranscriptFilenameAndBuilder:
    def test_transcript_filename_sanitizes_and_uses_utc_date(self) -> None:
        aware_est = datetime(2026, 12, 31, 23, 30, 0, tzinfo=timezone(timedelta(hours=-5)))
        filename = build_transcript_filename(
            applicant_username="Alice_Dev",
            applicant_user_id=77,
            guild_name="Windia Knights",
            submitted_at=aware_est,
        )
        assert filename == "Alice_Dev-Windia-Knights-application-2027-01-01.txt"
        assert _TRANSCRIPT_FILENAME_RE.fullmatch(filename)

        naive_dt = datetime(2026, 5, 6, 12, 0, 0)
        traversal = build_transcript_filename(
            applicant_username="../etc/passwd",
            applicant_user_id=77,
            guild_name="a..b--c",
            submitted_at=naive_dt,
        )
        assert traversal == "etc-passwd-a.b-c-application-2026-05-06.txt"
        assert ".." not in traversal
        assert _TRANSCRIPT_FILENAME_RE.fullmatch(traversal)

    def test_transcript_filename_fallbacks_and_length_cap(self) -> None:
        submitted_at = datetime(2026, 12, 31, 1, 0, 0, tzinfo=UTC)
        fallback_with_id = build_transcript_filename(
            applicant_username="🎉",
            applicant_user_id=88,
            guild_name="日本語",
            submitted_at=submitted_at,
            guild_fallback_id=12,
        )
        assert fallback_with_id == "user-88-guild-12-application-2026-12-31.txt"

        fallback_no_id = build_transcript_filename(
            applicant_username="...",
            applicant_user_id=88,
            guild_name="---",
            submitted_at=submitted_at,
        )
        assert fallback_no_id == "user-88-guild-application-2026-12-31.txt"

        capped = build_transcript_filename(
            applicant_username="u" * 90,
            applicant_user_id=88,
            guild_name="g" * 90,
            submitted_at=submitted_at,
        )
        assert len(capped) <= GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH
        assert capped.endswith("-application-2026-12-31.txt")
        assert _TRANSCRIPT_FILENAME_RE.fullmatch(capped)

        # Cut lands on a dot separator inside the username; trailing dots/hyphens must be stripped before joining.
        dot_cut = build_transcript_filename(
            applicant_username=f"{'a' * 35}.{'b' * 30}",
            applicant_user_id=88,
            guild_name=f"{'g' * 35}_{'h' * 30}",
            submitted_at=submitted_at,
        )
        assert len(dot_cut) <= GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH
        assert dot_cut.endswith("-application-2026-12-31.txt")
        assert ".." not in dot_cut
        assert "--" not in dot_cut
        assert ".-" not in dot_cut
        assert "_-" not in dot_cut
        assert _TRANSCRIPT_FILENAME_RE.fullmatch(dot_cut)

    def test_render_transcript_text_full_and_minimal(self) -> None:
        full_text = render_transcript_text(
            metadata=_metadata(
                edited_at=datetime(2026, 12, 31, 5, 0, 0, tzinfo=UTC),
                tz_name="America/Los_Angeles",
                character_name="HeroAlice",
                character_job="Hero",
                character_level=142,
                character_guild="OldGuild",
                preferred_name="Alice",
            ),
            entries=[
                TranscriptQuestionAnswer(
                    question_number=2,
                    prompt="Share a screenshot",
                    answer="Line 1\r\nLine 2\x00\n[Attachment: proof.png]",
                ),
                TranscriptQuestionAnswer(
                    question_number=1,
                    prompt="Why join?",
                    answer="Love bossing 🎉",
                ),
            ],
        )
        assert full_text == (
            "Guild Application Transcript\n"
            "============================\n"
            "Guild: Windia Knights\n"
            "Applicant: Alice Display (@alice_dev, ID: 42)\n"
            "Submitted (UTC): 2026-12-31 04:15:30 UTC\n"
            "Last Edited (UTC): 2026-12-31 05:00:00 UTC\n"
            "Preferred Name: Alice\n"
            "Timezone: America/Los_Angeles\n"
            "Character: HeroAlice (Lv. 142 Hero, Guild: OldGuild)\n"
            "\n"
            "Responses\n"
            "---------\n"
            "Q1: Why join?\n"
            "A1:\n"
            "Love bossing 🎉\n"
            "\n"
            "Q2: Share a screenshot\n"
            "A2:\n"
            "Line 1\n"
            "Line 2\n"
            "[Attachment: proof.png]\n"
        )

        minimal_text = render_transcript_text(
            metadata=_metadata(
                applicant_display_name="   ",
                applicant_username="\u200b",
                submitted_at=None,
            ),
            entries=[TranscriptQuestionAnswer(question_number=1, prompt="Hello?", answer="World")],
        )
        assert "Applicant: User 42 (@user-42, ID: 42)\n" in minimal_text
        assert "Submitted (UTC):" not in minimal_text
        assert "Last Edited (UTC):" not in minimal_text
        assert "Preferred Name:" not in minimal_text
        assert "Timezone:" not in minimal_text
        assert "Character:" not in minimal_text

    def test_render_transcript_text_converts_timestamps_and_handles_partial_character_and_blanks(self) -> None:
        aware_est = datetime(2026, 12, 31, 23, 30, 0, tzinfo=timezone(timedelta(hours=-5)))
        naive_edited = datetime(2027, 1, 2, 6, 15, 0)

        # Naive and offset timestamps normalize to UTC, and blank question/answer fall back symmetrically.
        text_name_only = render_transcript_text(
            metadata=_metadata(
                submitted_at=aware_est,
                edited_at=naive_edited,
                character_name="SoloHero",
            ),
            entries=[TranscriptQuestionAnswer(question_number=1, prompt="   ", answer="\u200d")],
        )
        assert "Submitted (UTC): 2027-01-01 04:30:00 UTC\n" in text_name_only
        assert "Last Edited (UTC): 2027-01-02 06:15:00 UTC\n" in text_name_only
        assert "Character: SoloHero\n" in text_name_only
        assert "Q1: (blank question)\nA1:\n(blank answer)\n" in text_name_only

        text_level_only = render_transcript_text(
            metadata=_metadata(character_name="LevelHero", character_level=70),
            entries=[TranscriptQuestionAnswer(question_number=1, prompt="Q", answer="A")],
        )
        assert "Character: LevelHero (Lv. 70)\n" in text_level_only

        text_level_zero = render_transcript_text(
            metadata=_metadata(character_name="BeginnerHero", character_level=0),
            entries=[TranscriptQuestionAnswer(question_number=1, prompt="Q", answer="A")],
        )
        assert "Character: BeginnerHero (Lv. 0)\n" in text_level_zero

        text_job_only = render_transcript_text(
            metadata=_metadata(character_name="JobHero", character_job="Priest"),
            entries=[TranscriptQuestionAnswer(question_number=1, prompt="Q", answer="A")],
        )
        assert "Character: JobHero (Priest)\n" in text_job_only

        text_guild_only = render_transcript_text(
            metadata=_metadata(character_name="GuildHero", character_guild="Former"),
            entries=[TranscriptQuestionAnswer(question_number=1, prompt="Q", answer="A")],
        )
        assert "Character: GuildHero (Guild: Former)\n" in text_guild_only

        # Missing character_name omits the Character line even when character_level is populated.
        text_no_char_name = render_transcript_text(
            metadata=_metadata(character_name=None, character_level=70),
            entries=[TranscriptQuestionAnswer(question_number=1, prompt="Q", answer="A")],
        )
        assert "Character:" not in text_no_char_name

    def test_encode_transcript_bytes_returns_utf8_bytes(self) -> None:
        metadata = _metadata(preferred_name="Alice")
        entries = [TranscriptQuestionAnswer(question_number=1, prompt="Q?", answer="Ans ✨")]
        encoded = encode_transcript_bytes(metadata=metadata, entries=entries)
        assert isinstance(encoded, bytes)
        assert encoded.decode("utf-8") == render_transcript_text(metadata=metadata, entries=entries)

    def test_defensive_validation_on_transcript_helpers(self) -> None:
        entries = [TranscriptQuestionAnswer(question_number=1, prompt="Q?", answer="A")]
        with pytest.raises(ValueError, match="submitted_at"):
            build_transcript_filename(
                applicant_username="alice",
                applicant_user_id=1,
                guild_name="Windia",
                submitted_at=date(2026, 12, 31),  # type: ignore[arg-type]
            )

        for bad_id in (0, True):
            with pytest.raises(ValueError, match="applicant_user_id"):
                build_transcript_filename(
                    applicant_username="alice",
                    applicant_user_id=bad_id,
                    guild_name="Windia",
                    submitted_at=datetime(2026, 12, 31, 4, 0, 0, tzinfo=UTC),
                )

            with pytest.raises(ValueError, match="guild_fallback_id"):
                build_transcript_filename(
                    applicant_username="alice",
                    applicant_user_id=1,
                    guild_name="Windia",
                    submitted_at=datetime(2026, 12, 31, 4, 0, 0, tzinfo=UTC),
                    guild_fallback_id=bad_id,
                )

        with pytest.raises(ValueError, match=r"metadata\.applicant_user_id"):
            render_transcript_text(metadata=_metadata(applicant_user_id=0), entries=entries)

        with pytest.raises(ValueError, match=r"metadata\.applicant_user_id"):
            render_transcript_text(metadata=_metadata(applicant_user_id=True), entries=entries)

        with pytest.raises(ValueError, match=r"metadata\.submitted_at"):
            render_transcript_text(
                metadata=_metadata(submitted_at=date(2026, 12, 31)),  # type: ignore[arg-type]
                entries=entries,
            )

        with pytest.raises(ValueError, match=r"metadata\.edited_at"):
            render_transcript_text(
                metadata=_metadata(edited_at=date(2026, 12, 31)),  # type: ignore[arg-type]
                entries=entries,
            )

        with pytest.raises(ValueError, match="entries"):
            render_transcript_text(metadata=_metadata(), entries=[])

        with pytest.raises(ValueError, match="duplicate"):
            render_transcript_text(
                metadata=_metadata(),
                entries=[
                    TranscriptQuestionAnswer(question_number=1, prompt="One", answer="A"),
                    TranscriptQuestionAnswer(question_number=1, prompt="Two", answer="B"),
                ],
            )

        with pytest.raises(ValueError, match="question_number"):
            render_transcript_text(
                metadata=_metadata(),
                entries=[TranscriptQuestionAnswer(question_number=True, prompt="One", answer="A")],
            )

        for bad_level in (-1, True):
            with pytest.raises(ValueError, match=r"metadata\.character_level"):
                render_transcript_text(metadata=_metadata(character_level=bad_level), entries=entries)

        with pytest.raises(ValueError, match="guild_name"):
            render_transcript_text(metadata=_metadata(guild_name="   "), entries=entries)
