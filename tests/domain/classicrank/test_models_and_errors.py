"""Unit tests for pure ClassicRank domain models and error helpers."""

from datetime import UTC, datetime

from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from domain.classicrank.models import (
    ClassicRankBatchLookupResult,
    ClassicRankCharacter,
    ClassicRankGuild,
    ClassicRankGuildRosterMember,
    ClassicRankGuildSearchMatch,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)


def _sample_character(*, name: str = "Cafe\u0301") -> ClassicRankCharacter:
    return ClassicRankCharacter(
        world=CLASSICRANK_DEFAULT_WORLD,
        name=name,
        display_name=name,
        level=120,
        fame=10,
    )


def test_classicrank_error_constructors_and_is_transient() -> None:
    invalid = ClassicRankError.invalid_name(name="bad name", reason="whitespace")
    assert invalid.code is ClassicRankErrorCode.INVALID_NAME
    assert invalid.is_transient is False

    not_found = ClassicRankError.not_found(name="Ghost")
    assert not_found.code is ClassicRankErrorCode.NOT_FOUND
    assert not_found.context.world == CLASSICRANK_DEFAULT_WORLD
    assert not_found.is_transient is False

    auth_failed = ClassicRankError.auth_failed(status_code=401, reason="bad key")
    assert auth_failed.code is ClassicRankErrorCode.AUTH_FAILED
    assert auth_failed.is_transient is False

    rate_limited = ClassicRankError.rate_limited(retry_after_seconds=2.5, name="Hero", world="windia")
    assert rate_limited.code is ClassicRankErrorCode.RATE_LIMITED
    assert rate_limited.context.status_code == 429
    assert rate_limited.context.retry_after_seconds == 2.5
    assert rate_limited.is_transient is True

    unavailable = ClassicRankError.upstream_unavailable(status_code=503, reason="down")
    assert unavailable.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE
    assert unavailable.is_transient is True

    invalid_response = ClassicRankError.invalid_response(reason="bad json", status_code=200)
    assert invalid_response.code is ClassicRankErrorCode.INVALID_RESPONSE
    assert invalid_response.is_transient is True


def test_model_normalized_name_properties() -> None:
    member = ClassicRankGuildRosterMember(name="Cafe\u0301")
    guild = ClassicRankGuild(world="windia", name="Cafe\u0301 Guild")
    character = _sample_character()
    match = ClassicRankGuildSearchMatch(world="windia", name="Cafe\u0301 Guild")

    assert member.normalized_name == "caf\u00e9"
    assert guild.normalized_name == "caf\u00e9 guild"
    assert character.normalized_name == "caf\u00e9"
    assert match.normalized_name == "caf\u00e9 guild"


def test_lookup_result_is_stale_and_batch_lookup_get() -> None:
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    character = _sample_character(name="Cafe\u0301")
    api_result = ClassicRankLookupResult(character=character, fetched_at=now, source=ClassicRankLookupSource.API)
    cache_result = ClassicRankLookupResult(character=character, fetched_at=now, source=ClassicRankLookupSource.CACHE)
    stale_result = ClassicRankLookupResult(
        character=character,
        fetched_at=now,
        source=ClassicRankLookupSource.STALE_FALLBACK,
    )

    assert api_result.is_stale is False
    assert cache_result.is_stale is False
    assert stale_result.is_stale is True

    batch = ClassicRankBatchLookupResult(results=(("  Cafe\u0301  ", api_result),))
    assert batch.get(name="CAF\u00c9") is api_result
    assert batch.get(name="  caf\u00e9 ") is api_result
    assert batch.get(name="Missing") is None
