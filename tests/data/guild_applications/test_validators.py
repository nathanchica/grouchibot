"""Unit tests for guild applications data-layer Pydantic query validators."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from data.guild_applications.validators import (
    GetActiveApplicationsForThreadHealthCheckInput,
    GetActiveGuildApplicationInput,
    GetAllIndexedApplicationRowsInput,
    GetApplicantApplicationsInput,
    GetApplicantIndexedApplicationsInput,
    GetApplicationGuildConfigByKeyInput,
    GetApplicationGuildConfigInput,
    GetApplicationsDueForKeepaliveInput,
    GetApplicationsDueForThreadDeletionInput,
    GetExpiredDraftApplicationsInput,
    GetGuildApplicationByThreadInput,
    GetGuildApplicationInput,
    GetGuildApplicationsByStatusInput,
    GetGuildApplicationStatusCountsInput,
    GetGuildWaitlistEntriesInput,
    GetIndexedApplicantApplicationIdsInput,
    GetPendingRemovalCleanupInput,
    GetResolvedApplicationsWithOpenThreadsInput,
    GetServerActiveApplicationCountsInput,
    GetServerApplicationConfigInput,
    GetTrackedApplicationThreadInput,
    GetWaitlistPendingByOfferedTimeInput,
)
from domain.guild_applications.constants import GuildApplicationStatus


def test_guild_key_and_id_validators_normalize_and_reject_invalid():
    cfg_in = GetServerApplicationConfigInput(server_id="123")  # type: ignore[arg-type]
    assert cfg_in.server_id == 123
    assert cfg_in.use_cache is True

    by_key = GetApplicationGuildConfigByKeyInput(
        server_id=100,
        world="  WINDIA ",
        normalized_guild_name="  My Guild  ",
    )
    assert by_key.world == "windia"
    assert by_key.normalized_guild_name == "my guild"

    active_in = GetActiveGuildApplicationInput(
        server_id=100,
        normalized_guild_name="Hive",
        applicant_user_id=200,
    )
    assert active_in.world == "windia"
    assert active_in.normalized_guild_name == "hive"

    for model_cls, bad_kwargs in (
        (GetServerApplicationConfigInput, {"server_id": 0}),
        (GetApplicationGuildConfigInput, {"server_id": 100, "guild_config_id": 0}),
        (GetGuildApplicationInput, {"application_id": -1}),
        (GetGuildApplicationByThreadInput, {"thread_id": False}),
        (
            GetResolvedApplicationsWithOpenThreadsInput,
            {"server_id": 100, "normalized_guild_name": " ", "applicant_user_id": 200},
        ),
        (GetTrackedApplicationThreadInput, {"thread_id": 0}),
        (GetIndexedApplicantApplicationIdsInput, {"server_id": 100, "applicant_user_id": 0}),
        (GetApplicantIndexedApplicationsInput, {"server_id": -1, "applicant_user_id": 200}),
        (GetGuildWaitlistEntriesInput, {"server_id": 100, "normalized_guild_name": "hive", "world": "bad world!"}),
        (GetGuildApplicationStatusCountsInput, {"server_id": 0, "normalized_guild_name": "hive"}),
        (GetServerActiveApplicationCountsInput, {"server_id": 0}),
        (GetAllIndexedApplicationRowsInput, {"server_id": 0}),
        (GetPendingRemovalCleanupInput, {"limit": 0}),
    ):
        with pytest.raises(ValidationError):
            model_cls.model_validate(bad_kwargs)


def test_statuses_validators_dedupe_and_reject_raw_strings():
    default_applicant_in = GetApplicantApplicationsInput(server_id=100, applicant_user_id=200)
    assert default_applicant_in.statuses is None

    applicant_in = GetApplicantApplicationsInput.model_validate(
        {
            "server_id": 100,
            "applicant_user_id": 200,
            "statuses": ["OPEN", GuildApplicationStatus.DRAFT, "open"],
        }
    )
    assert applicant_in.statuses == (GuildApplicationStatus.OPEN, GuildApplicationStatus.DRAFT)

    by_status = GetGuildApplicationsByStatusInput.model_validate(
        {
            "server_id": 100,
            "normalized_guild_name": "Hive",
            "statuses": ("waitlisted", "WAITLIST_PENDING", "waitlisted"),
        }
    )
    assert by_status.statuses == (GuildApplicationStatus.WAITLISTED, GuildApplicationStatus.WAITLIST_PENDING)

    # Empty sequences are valid and signal a zero-DB short-circuit downstream.
    empty_in = GetGuildApplicationsByStatusInput.model_validate(
        {"server_id": 100, "normalized_guild_name": "hive", "statuses": []}
    )
    assert empty_in.statuses == ()

    with pytest.raises(ValidationError):
        GetApplicantApplicationsInput.model_validate({"server_id": 100, "applicant_user_id": 200, "statuses": "open"})
    with pytest.raises(ValidationError):
        GetGuildApplicationsByStatusInput.model_validate(
            {"server_id": 100, "normalized_guild_name": "hive", "statuses": "open"}
        )
    with pytest.raises(ValidationError):
        GetGuildApplicationsByStatusInput.model_validate(
            {"server_id": 100, "normalized_guild_name": "hive", "statuses": ["not_a_status"]}
        )


def test_keepalive_and_datetime_validators():
    naive = datetime(2026, 12, 31, 12, 0, 0)
    offset = datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone(timedelta(hours=-8)))
    expected_utc = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)

    default_keepalive = GetApplicationsDueForKeepaliveInput(keepalive_before=naive)
    assert default_keepalive.keepalive_before == expected_utc
    assert default_keepalive.server_id is None
    assert default_keepalive.limit is None

    scoped_keepalive = GetApplicationsDueForKeepaliveInput(
        keepalive_before=offset,
        server_id=100,
        limit=25,
    )
    assert scoped_keepalive.keepalive_before == expected_utc
    assert scoped_keepalive.server_id == 100
    assert scoped_keepalive.limit == 25

    with pytest.raises(ValidationError):
        GetApplicationsDueForKeepaliveInput.model_validate({"keepalive_before": "2026-12-31T12:00:00Z"})
    with pytest.raises(ValidationError):
        GetApplicationsDueForKeepaliveInput.model_validate(
            {"keepalive_before": offset, "statuses": [GuildApplicationStatus.OPEN]}
        )

    assert (
        GetActiveApplicationsForThreadHealthCheckInput(null_thread_created_before=offset).null_thread_created_before
        == expected_utc
    )
    assert GetExpiredDraftApplicationsInput(inactive_before=naive).inactive_before == expected_utc
    assert GetWaitlistPendingByOfferedTimeInput(offered_before=offset).offered_before == expected_utc
    assert GetApplicationsDueForThreadDeletionInput(delete_before=naive).delete_before == expected_utc
    with pytest.raises(ValidationError):
        GetExpiredDraftApplicationsInput.model_validate({"inactive_before": "2026-12-31T12:00:00Z"})
