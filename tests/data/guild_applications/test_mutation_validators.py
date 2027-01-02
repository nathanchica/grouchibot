"""Unit tests for guild applications Pydantic mutation input validators."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from data.guild_applications.mutation_validators import (
    AcceptGuildApplicationInput,
    AttachWaitlistChatThreadInput,
    CancelGuildApplicationInput,
    ClearRemovalCardCleanupInput,
    ClearRemovalWaitlistRoleCleanupInput,
    ConfirmApplicationWaitlistInput,
    CreateDraftApplicationInput,
    CreateManualWaitlistApplicationInput,
    ExtendWaitlistThreadDeleteAfterInput,
    RecoverApplicationThreadInput,
    RejectGuildApplicationInput,
    ReplaceApplicationGuildQuestionsInput,
    TransitionApplicationToManualWaitlistInput,
    UpdateApplicationCardDeliveryInput,
    UpdateApplicationGuildInput,
    UpdateApplicationGuildRolesInput,
    UpdateApplicationThreadMessagesInput,
    UpdateDraftProgressInput,
    UpdateServerApplicationConfigInput,
    UpdateSubmittedAnswersInput,
)
from domain.guild_applications.constants import (
    GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH,
    GUILD_APPLICATION_DESCRIPTION_MAX_LENGTH,
    GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH,
    GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH,
    GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH,
    GuildApplicationDraftStep,
    GuildApplicationResolutionReason,
    GuildApplicationStatus,
)
from utils.constants import MAX_BIGINT
from utils.types import UNSET

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)


def test_config_mutation_validators_normalize_and_enforce_coupling():
    cfg_in = UpdateServerApplicationConfigInput.model_validate(
        {
            "server_id": 100,
            "curr_time": datetime(2026, 12, 31, 12, 0, 0),
            "landing_channel_id": UNSET,
        }
    )
    assert cfg_in.curr_time.tzinfo == UTC
    assert cfg_in.landing_channel_id is UNSET

    guild_in = UpdateApplicationGuildInput.model_validate(
        {
            "server_id": 100,
            "guild_config_id": 5,
            "curr_time": NOW,
            "description": "  Line 1\r\nLine 2  ",
            "welcome_message": "  Welcome {user}!  ",
            "require_character": True,
            "min_character_level": 70,
        }
    )
    assert guild_in.description == "Line 1\nLine 2"
    assert guild_in.welcome_message == "Welcome {user}!"
    assert guild_in.rejection_message is UNSET

    with pytest.raises(ValidationError, match="min_character_level cannot be set"):
        UpdateApplicationGuildInput.model_validate(
            {
                "server_id": 100,
                "guild_config_id": 5,
                "curr_time": NOW,
                "require_character": False,
                "min_character_level": 50,
            }
        )

    with pytest.raises(ValidationError, match="cannot be blank"):
        UpdateApplicationGuildInput.model_validate(
            {
                "server_id": 100,
                "guild_config_id": 5,
                "curr_time": NOW,
                "description": "   \u200b  ",
            }
        )

    with pytest.raises(ValidationError, match=str(GUILD_APPLICATION_DESCRIPTION_MAX_LENGTH)):
        UpdateApplicationGuildInput.model_validate(
            {
                "server_id": 100,
                "guild_config_id": 5,
                "curr_time": NOW,
                "description": "x" * (GUILD_APPLICATION_DESCRIPTION_MAX_LENGTH + 1),
            }
        )

    roles_in = UpdateApplicationGuildRolesInput.model_validate(
        {
            "server_id": 100,
            "guild_config_id": 5,
            "curr_time": NOW,
            "accept_add_role_ids": [10, 20, 10],
            "reject_remove_role_ids": (),
        }
    )
    assert roles_in.accept_add_role_ids == (10, 20)
    assert roles_in.reject_remove_role_ids == ()
    assert roles_in.accept_remove_role_ids is UNSET

    q_in = ReplaceApplicationGuildQuestionsInput.model_validate(
        {
            "server_id": 100,
            "guild_config_id": 5,
            "prompts": ["  Q1?  ", "Q2 line 1\r\nQ2 line 2"],
            "curr_time": NOW,
        }
    )
    assert q_in.prompts == ("Q1?", "Q2 line 1\nQ2 line 2")

    with pytest.raises(ValidationError, match="not a single string"):
        ReplaceApplicationGuildQuestionsInput.model_validate(
            {
                "server_id": 100,
                "guild_config_id": 5,
                "prompts": "Why join?",
                "curr_time": NOW,
            }
        )

    with pytest.raises(ValidationError, match=str(GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH)):
        ReplaceApplicationGuildQuestionsInput.model_validate(
            {
                "server_id": 100,
                "guild_config_id": 5,
                "prompts": ["a" * (GUILD_APPLICATION_QUESTION_PROMPT_MAX_LENGTH + 1)],
                "curr_time": NOW,
            }
        )


def test_draft_and_answer_snapshot_validators():
    draft_in = CreateDraftApplicationInput.model_validate(
        {
            "guild_config_id": 1,
            "server_id": 100,
            "normalized_guild_name": "HIVE",
            "guild_name_snapshot": "  Hive  ",
            "applicant_user_id": 200,
            "curr_time": NOW.astimezone(timezone(timedelta(hours=2))),
            "draft_step": "awaiting_prereqs",
            "req_character_snapshot": True,
            "min_character_level_snapshot": 30,
        }
    )
    assert draft_in.normalized_guild_name == "hive"
    assert draft_in.guild_name_snapshot == "Hive"
    assert draft_in.draft_step == GuildApplicationDraftStep.AWAITING_PREREQS
    assert draft_in.curr_time.tzinfo == UTC

    with pytest.raises(ValidationError, match="min_character_level_snapshot"):
        CreateDraftApplicationInput.model_validate(
            {
                "guild_config_id": 1,
                "server_id": 100,
                "normalized_guild_name": "hive",
                "guild_name_snapshot": "Hive",
                "applicant_user_id": 200,
                "curr_time": NOW,
                "req_character_snapshot": False,
                "min_character_level_snapshot": 30,
            }
        )

    progress_in = UpdateDraftProgressInput.model_validate(
        {
            "server_id": 100,
            "application_id": 9,
            "curr_time": NOW,
            "questions_snapshot": [{"position": 1, "prompt": "  Why join?  "}],
            "character_snapshot": {"name": "Lumi", "level": 50},
            "preferred_name_snapshot": "  Lu  ",
            "timezone_snapshot": "UTC",
        }
    )
    assert progress_in.questions_snapshot == [{"position": 1, "prompt": "Why join?"}]
    assert progress_in.preferred_name_snapshot == "Lu"

    with pytest.raises(ValidationError, match="duplicate question position"):
        UpdateDraftProgressInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "curr_time": NOW,
                "questions_snapshot": [
                    {"position": 1, "prompt": "A"},
                    {"position": 1, "prompt": "B"},
                ],
            }
        )

    # Empty questions_snapshot is allowed for guilds without questions, while gaps and out-of-order positions fail.
    empty_questions_in = UpdateDraftProgressInput.model_validate(
        {
            "server_id": 100,
            "application_id": 9,
            "curr_time": NOW,
            "questions_snapshot": [],
        }
    )
    assert empty_questions_in.questions_snapshot == []

    for bad_questions in (
        [{"position": 2, "prompt": "Only second"}],
        [{"position": 1, "prompt": "First"}, {"position": 3, "prompt": "Third"}],
        [{"position": 2, "prompt": "Second"}, {"position": 1, "prompt": "First"}],
    ):
        with pytest.raises(ValidationError, match="questions_snapshot positions must be contiguous"):
            UpdateDraftProgressInput.model_validate(
                {
                    "server_id": 100,
                    "application_id": 9,
                    "curr_time": NOW,
                    "questions_snapshot": bad_questions,
                }
            )

    for bad_answers in (
        [{"position": 2, "prompt": "Only second", "answer": "Yes"}],
        [
            {"position": 1, "prompt": "First", "answer": "A"},
            {"position": 3, "prompt": "Third", "answer": "C"},
        ],
        [
            {"position": 2, "prompt": "Second", "answer": "B"},
            {"position": 1, "prompt": "First", "answer": "A"},
        ],
    ):
        with pytest.raises(ValidationError, match="questions_answers_snapshot positions must be contiguous"):
            UpdateSubmittedAnswersInput.model_validate(
                {
                    "server_id": 100,
                    "application_id": 9,
                    "expected_edit_prompt_message_id": 500,
                    "questions_answers_snapshot": bad_answers,
                    "curr_time": NOW,
                }
            )

    with pytest.raises(ValidationError, match=str(GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH)):
        UpdateDraftProgressInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "curr_time": NOW,
                "preferred_name_snapshot": "x" * (GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH + 1),
            }
        )

    with pytest.raises(ValidationError, match="non-negative integer"):
        UpdateDraftProgressInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "curr_time": NOW,
                "questions_revision_snapshot": True,
            }
        )

    with pytest.raises(ValidationError, match=str(MAX_BIGINT)):
        UpdateDraftProgressInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "curr_time": NOW,
                "questions_revision_snapshot": MAX_BIGINT + 1,
            }
        )

    # Reject NUL bytes and invisible-only answers in questions_answers_snapshot.
    with pytest.raises(ValidationError, match="non-empty string"):
        UpdateSubmittedAnswersInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "expected_edit_prompt_message_id": 500,
                "questions_answers_snapshot": [{"position": 1, "prompt": "Why?", "answer": "\u200b"}],
                "curr_time": NOW,
            }
        )
    nul_cleaned = UpdateSubmittedAnswersInput.model_validate(
        {
            "server_id": 100,
            "application_id": 9,
            "expected_edit_prompt_message_id": 500,
            "questions_answers_snapshot": [{"position": 1, "prompt": "Why?", "answer": "hi\x00there"}],
            "curr_time": NOW,
        }
    )
    assert "\x00" not in str(nul_cleaned.questions_answers_snapshot[0]["answer"])

    ans_in = UpdateSubmittedAnswersInput.model_validate(
        {
            "server_id": 100,
            "application_id": 9,
            "expected_edit_prompt_message_id": 500,
            "questions_answers_snapshot": [{"position": 1, "prompt": "Why?", "answer": "Line 1\nLine 2"}],
            "curr_time": NOW,
            "transcript_filename": "user-hive-2026-12-31.txt",
        }
    )
    assert ans_in.questions_answers_snapshot[0]["answer"] == "Line 1\nLine 2"

    with pytest.raises(ValidationError, match="cannot be empty"):
        UpdateSubmittedAnswersInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "expected_edit_prompt_message_id": 500,
                "questions_answers_snapshot": [],
                "curr_time": NOW,
            }
        )

    with pytest.raises(ValidationError, match="ASCII letters"):
        UpdateSubmittedAnswersInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "expected_edit_prompt_message_id": 500,
                "questions_answers_snapshot": [{"position": 1, "prompt": "Why?", "answer": "Yes"}],
                "curr_time": NOW,
                "transcript_filename": "bad filename/here.txt",
            }
        )


def test_resolution_and_delivery_validators():
    accept_in = AcceptGuildApplicationInput.model_validate(
        {
            "server_id": 100,
            "application_id": 9,
            "resolved_by_user_id": 300,
            "curr_time": NOW,
            "is_bypassed": True,
            "resolution_reason": "bypassed",
            "allowed_statuses": ["open", GuildApplicationStatus.OPEN],
        }
    )
    assert accept_in.resolution_reason == GuildApplicationResolutionReason.BYPASSED
    assert accept_in.allowed_statuses == (GuildApplicationStatus.OPEN,)

    with pytest.raises(ValidationError, match="must be None when is_bypassed is False"):
        AcceptGuildApplicationInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "resolved_by_user_id": 300,
                "curr_time": NOW,
                "is_bypassed": False,
                "resolution_reason": GuildApplicationResolutionReason.BYPASSED,
            }
        )

    with pytest.raises(ValidationError, match="must be None when is_bypassed is False"):
        AcceptGuildApplicationInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "resolved_by_user_id": 300,
                "curr_time": NOW,
                "is_bypassed": False,
                "resolution_reason": GuildApplicationResolutionReason.LEFT_SERVER,
            }
        )

    for invalid_reason in (
        GuildApplicationResolutionReason.GUILD_REMOVED,
        GuildApplicationResolutionReason.BYPASSED,
    ):
        with pytest.raises(ValidationError, match="Unsupported value"):
            CancelGuildApplicationInput.model_validate(
                {
                    "server_id": 100,
                    "application_id": 9,
                    "resolution_reason": invalid_reason,
                    "curr_time": NOW,
                }
            )

    with pytest.raises(ValidationError, match="must differ"):
        RecoverApplicationThreadInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "expected_old_thread_id": 700,
                "new_thread_id": 700,
                "curr_time": NOW,
            }
        )

    with pytest.raises(ValidationError, match="cannot both be set"):
        AcceptGuildApplicationInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "resolved_by_user_id": 300,
                "curr_time": NOW,
                "thread_delete_after": NOW,
                "thread_deleted_at": NOW,
            }
        )

    with pytest.raises(ValidationError, match="only contain active statuses"):
        AcceptGuildApplicationInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "resolved_by_user_id": 300,
                "curr_time": NOW,
                "allowed_statuses": [GuildApplicationStatus.ACCEPTED],
            }
        )

    with pytest.raises(ValidationError, match="cannot be blank"):
        RejectGuildApplicationInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "resolved_by_user_id": 300,
                "admin_note": "   ",
                "curr_time": NOW,
            }
        )

    with pytest.raises(ValidationError, match=str(GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH)):
        RejectGuildApplicationInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "resolved_by_user_id": 300,
                "admin_note": "x" * (GUILD_APPLICATION_ADMIN_NOTE_MAX_LENGTH + 1),
                "curr_time": NOW,
            }
        )

    with pytest.raises(ValidationError, match="only contain submitted active statuses"):
        RejectGuildApplicationInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "resolved_by_user_id": 300,
                "admin_note": "Not a fit",
                "curr_time": NOW,
                "allowed_statuses": [GuildApplicationStatus.DRAFT],
            }
        )

    with pytest.raises(ValidationError, match="both be set or both be None"):
        UpdateApplicationCardDeliveryInput(
            server_id=100,
            application_id=9,
            expected_card_revision=1,
            card_channel_id=500,
            card_message_id=None,
            curr_time=NOW,
        )

    with pytest.raises(ValidationError, match="both be provided or both omitted"):
        ClearRemovalCardCleanupInput.model_validate(
            {
                "server_id": 100,
                "application_id": 9,
                "curr_time": NOW,
                "card_channel_id": 500,
            }
        )

    msg_in = UpdateApplicationThreadMessagesInput.model_validate(
        {
            "server_id": 100,
            "application_id": 9,
            "curr_time": NOW,
            "expected_status": "waitlist_pending",
            "waitlist_prompt_message_id": 700,
        }
    )
    assert msg_in.expected_status == GuildApplicationStatus.WAITLIST_PENDING
    assert msg_in.waitlist_prompt_message_id == 700


def test_waitlist_v2_mutation_validators():
    with pytest.raises(ValidationError, match="waitlist_status_message_id cannot be set"):
        UpdateServerApplicationConfigInput.model_validate(
            {
                "server_id": 100,
                "curr_time": NOW,
                "waitlist_status_channel_id": None,
                "waitlist_status_message_id": 999,
            }
        )

    confirm_in = ConfirmApplicationWaitlistInput.model_validate(
        {
            "server_id": 100,
            "application_id": 10,
            "curr_time": NOW,
            "thread_delete_after": NOW,
            "assigned_waitlist_role_id": 888,
        }
    )
    assert confirm_in.assigned_waitlist_role_id == 888

    manual_in = CreateManualWaitlistApplicationInput.model_validate(
        {
            "guild_config_id": 1,
            "server_id": 100,
            "normalized_guild_name": "HIVE",
            "guild_name_snapshot": "Hive",
            "applicant_user_id": 200,
            "waitlist_added_by_user_id": 300,
            "curr_time": NOW,
            "waitlist_note": "  Migrated from sheet  ",
            "assigned_waitlist_role_id": 888,
            "character_snapshot": {"name": "Lumi", "is_verified": False},
        }
    )
    assert manual_in.normalized_guild_name == "hive"
    assert manual_in.waitlist_note == "Migrated from sheet"

    with pytest.raises(ValidationError, match=str(GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH)):
        TransitionApplicationToManualWaitlistInput.model_validate(
            {
                "server_id": 100,
                "application_id": 10,
                "waitlist_added_by_user_id": 300,
                "curr_time": NOW,
                "waitlist_note": "x" * (GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH + 1),
            }
        )

    with pytest.raises(ValidationError, match="cannot be blank"):
        CreateManualWaitlistApplicationInput.model_validate(
            {
                "guild_config_id": 1,
                "server_id": 100,
                "normalized_guild_name": "hive",
                "guild_name_snapshot": "Hive",
                "applicant_user_id": 200,
                "waitlist_added_by_user_id": 300,
                "curr_time": NOW,
                "waitlist_note": "   ",
            }
        )

    chat_in = AttachWaitlistChatThreadInput(
        server_id=100,
        application_id=10,
        thread_id=777,
        thread_delete_after=NOW,
        curr_time=NOW,
    )
    assert chat_in.thread_id == 777

    role_clear_in = ClearRemovalWaitlistRoleCleanupInput(
        server_id=100,
        application_id=10,
        curr_time=NOW,
    )
    assert role_clear_in.application_id == 10

    # Deleted-thread recovery is restricted to open and waitlist_pending (never waitlisted).
    with pytest.raises(ValidationError, match="open or waitlist_pending"):
        RecoverApplicationThreadInput.model_validate(
            {
                "server_id": 100,
                "application_id": 10,
                "expected_old_thread_id": 700,
                "new_thread_id": 701,
                "curr_time": NOW,
                "allowed_statuses": [GuildApplicationStatus.WAITLISTED],
            }
        )

    extend_in = ExtendWaitlistThreadDeleteAfterInput(
        server_id=100,
        application_id=10,
        expected_thread_id=700,
        last_activity_at=NOW,
        thread_delete_after=NOW + timedelta(days=7),
        curr_time=NOW,
    )
    assert extend_in.expected_thread_id == 700
