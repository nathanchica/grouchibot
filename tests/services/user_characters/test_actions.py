import dataclasses
import logging
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from pydantic import ValidationError

from data import client as db_client
from data.classicrank import executors as cr_executors
from data.classicrank.cache import put_cached_classicrank_character
from data.classicrank.models import ClassicRankCharacterRecord, ClassicRankDailyHistoryRecord
from data.classicrank.queries import get_classicrank_daily_history_for_day, get_latest_prior_classicrank_history
from data.common.errors import (
    DatabaseUnavailableError,
    DuplicateRecordError,
    UserCharacterAlreadyRegisteredError,
    UserCharacterCapacityError,
)
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from data.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH, USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter
from services.classicrank import daily_levelups
from services.classicrank.constants import CLASSICRANK_SNAPSHOT_TTL_SECONDS
from services.classicrank.daily_levelups import capture_daily_character_history
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import (
    ClassicRankBatchLookupResult,
    ClassicRankCharacter,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from services.context import GuildContext
from services.errors import AdminPermissionError, CommonErrorCode
from services.user_characters import actions
from services.user_characters.errors import (
    UserCharactersError,
    UserCharactersErrorCode,
    UserCharactersErrorContext,
)
from services.user_characters.types import (
    AddUserCharacterResult,
    CharacterOwnerLookupResult,
    FoundCharacterRegistration,
    MissingCharacterRegistration,
    RemoveUserCharacterResult,
    ServerCharacterEntry,
    ServerCharactersSnapshot,
    UnavailableCharacterRegistration,
    UnregisteredServerMemberEntry,
    UnregisteredServerMembersSnapshot,
    UserCharactersSnapshot,
)
from utils.metrics import MetricsCollector, set_metrics_collector


def test_user_characters_error_constructors_and_frozen_dtos() -> None:
    guild_err = UserCharactersError.guild_only()
    assert guild_err.code is CommonErrorCode.GUILD_ONLY
    assert guild_err.context == UserCharactersErrorContext()

    missing_err = UserCharactersError.name_missing(action="add")
    assert missing_err.code is UserCharactersErrorCode.NAME_MISSING
    assert missing_err.context == UserCharactersErrorContext(action="add", limit=USER_CHARACTER_NAME_MAX_LENGTH)

    long_err = UserCharactersError.name_too_long(name="x" * 26, action="remove")
    assert long_err.code is UserCharactersErrorCode.NAME_TOO_LONG
    assert long_err.context.name == "x" * 26
    assert long_err.context.action == "remove"
    assert long_err.context.limit == USER_CHARACTER_NAME_MAX_LENGTH

    exists_err = UserCharactersError.already_exists(name="Hero")
    assert exists_err.code is UserCharactersErrorCode.ALREADY_EXISTS
    assert exists_err.context.name == "Hero"

    other_err = UserCharactersError.already_registered_by_other(name="Hero")
    assert other_err.code is UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER
    assert other_err.context.name == "Hero"

    cap_err = UserCharactersError.capacity_reached(max_characters=10, current_count=10)
    assert cap_err.code is UserCharactersErrorCode.CAPACITY_REACHED
    assert cap_err.context.limit == 10
    assert cap_err.context.current_count == 10

    not_found_err = UserCharactersError.character_not_found(name="Hero")
    assert not_found_err.code is UserCharactersErrorCode.CHARACTER_NOT_FOUND
    assert not_found_err.context.name == "Hero"

    member_err = UserCharactersError.member_not_found(user_id=222)
    assert member_err.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
    assert member_err.context.user_id == "222"
    assert member_err.context.action == "list"

    parse_err = UserCharactersError.parse(
        code=UserCharactersErrorCode.PARSE_UNKNOWN_ACTION,
        action="bogus",
        token="bogus",
    )
    assert parse_err.code is UserCharactersErrorCode.PARSE_UNKNOWN_ACTION
    assert parse_err.context.action == "bogus"
    assert parse_err.context.token == "bogus"

    with pytest.raises(ValueError, match="Unsupported user characters parse error code"):
        UserCharactersError.parse(
            code=UserCharactersErrorCode.ALREADY_EXISTS,
            action="add",
        )
    with pytest.raises(ValueError, match="Unsupported user characters parse error code"):
        UserCharactersError.parse(
            code=UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER,
            action="add",
        )

    char = UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero")
    snapshot = UserCharactersSnapshot(user_id=222, characters=(char,), max_characters=USER_MAX_CHARACTERS)
    add_res = AddUserCharacterResult(character=char)
    remove_res = RemoveUserCharacterResult(character=char)
    lookup_res = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="Hero",
            display_name="Hero",
            level=94,
            fame=220,
        ),
        fetched_at=datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC),
        source=ClassicRankLookupSource.API,
    )
    prepare_found = FoundCharacterRegistration(character_name="Hero", lookup_result=lookup_res)
    prepare_missing = MissingCharacterRegistration(character_name="Ghost")
    prepare_unavailable = UnavailableCharacterRegistration(character_name="Timeout")
    for obj, field_name, new_value in (
        (snapshot, "max_characters", 20),
        (add_res, "character", char),
        (remove_res, "character", char),
        (prepare_found, "character_name", "Other"),
        (prepare_missing, "character_name", "Other"),
        (prepare_unavailable, "character_name", "Other"),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)


def test_validate_character_name_normalizes_and_rejects_invalid() -> None:
    assert actions.validate_character_name(raw_name="Hero", action="add") == "Hero"
    assert actions.validate_character_name(raw_name="  Dark\n\t Knight  ", action="add") == "Dark Knight"
    assert actions.validate_character_name(raw_name="Cafe\u0301", action="add") == "Caf\u00e9"
    assert actions.validate_character_name(raw_name="x" * USER_CHARACTER_NAME_MAX_LENGTH) == (
        "x" * USER_CHARACTER_NAME_MAX_LENGTH
    )

    for bad_missing in (None, "", "   ", "\u200b", "\x00"):
        with pytest.raises(UserCharactersError) as exc_info:
            actions.validate_character_name(raw_name=bad_missing, action="add")
        assert exc_info.value.code is UserCharactersErrorCode.NAME_MISSING
        assert exc_info.value.context.action == "add"

    with pytest.raises(ValidationError) as non_str_exc:
        actions.validate_character_name(raw_name=123, action="add")
    assert actions.map_user_character_validation_error(error=non_str_exc.value, action="add") is None

    with pytest.raises(UserCharactersError) as long_exc:
        actions.validate_character_name(raw_name="x" * (USER_CHARACTER_NAME_MAX_LENGTH + 1), action="remove")
    assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
    assert long_exc.value.context.action == "remove"
    assert long_exc.value.context.limit == USER_CHARACTER_NAME_MAX_LENGTH


async def test_load_user_characters_accepts_int_and_user_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    chars = [UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0)]
    get_mock = AsyncMock(return_value=chars)
    monkeypatch.setattr(actions, "get_user_characters", get_mock)

    snap_int = await actions.load_user_characters(user=222)
    assert snap_int.user_id == 222
    assert snap_int.characters == tuple(chars)
    assert snap_int.max_characters == USER_MAX_CHARACTERS
    get_mock.assert_awaited_once_with(user_id=222, use_cache=True)

    get_mock.reset_mock()
    user_obj = SimpleNamespace(id=222)
    snap_obj = await actions.load_user_characters(user=user_obj, use_cache=False)  # type: ignore[arg-type]
    assert snap_obj.user_id == 222
    assert snap_obj.classicrank_lookup is None
    get_mock.assert_awaited_once_with(user_id=222, use_cache=False)


async def test_load_user_characters_classicrank_enrichment_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 9, 13, 0, 0, tzinfo=UTC)
    ctx = GuildContext(guild_id=111, curr_time=t0)

    # UserCharactersSnapshot.get_classicrank_character handles None, missing, and case-insensitive match
    grouchi_cr = ClassicRankCharacter(
        world="windia",
        name="grouchi",
        display_name="grouchi",
        level=60,
        job="Bandit",
        fame=10,
        profile_url="https://classicrank.com/user/windia/grouchi",
    )
    batch_res = ClassicRankBatchLookupResult(
        results=(
            (
                "grouchi",
                ClassicRankLookupResult(
                    character=grouchi_cr,
                    fetched_at=t0,
                    source=ClassicRankLookupSource.API,
                ),
            ),
        ),
        missing_names=("Unscanned",),
    )
    plain_snap = UserCharactersSnapshot(user_id=222, characters=())
    assert plain_snap.get_classicrank_character(name="grouchi") is None
    enriched_snap = UserCharactersSnapshot(user_id=222, characters=(), classicrank_lookup=batch_res)
    assert enriched_snap.get_classicrank_character(name="GROUCHI") is grouchi_cr
    assert enriched_snap.get_classicrank_character(name="Missing") is None

    # Default include_classicrank=False and empty characters do not call lookup_classicrank_characters
    chars = [
        UserCharacter(id=1, user_id=222, name="grouchi", normalized_name="grouchi", created_at=t0),
        UserCharacter(id=2, user_id=222, name="Unscanned", normalized_name="unscanned", created_at=t0),
    ]
    get_mock = AsyncMock(return_value=chars)
    lookup_batch_mock = AsyncMock(return_value=batch_res)
    monkeypatch.setattr(actions, "get_user_characters", get_mock)
    monkeypatch.setattr(actions, "lookup_classicrank_characters", lookup_batch_mock)

    no_enrich = await actions.load_user_characters(user=222, ctx=ctx)
    assert no_enrich.classicrank_lookup is None
    lookup_batch_mock.assert_not_awaited()

    get_mock.return_value = []
    empty_enrich = await actions.load_user_characters(user=222, include_classicrank=True, ctx=ctx)
    assert empty_enrich.classicrank_lookup is None
    lookup_batch_mock.assert_not_awaited()

    # Populated characters with include_classicrank=True pass ctx.curr_time (or explicit curr_time override)
    get_mock.return_value = chars
    snap_ctx = await actions.load_user_characters(user=222, use_cache=False, include_classicrank=True, ctx=ctx)
    assert snap_ctx.classicrank_lookup is batch_res
    lookup_batch_mock.assert_awaited_once_with(names=["grouchi", "Unscanned"], curr_time=t0)

    lookup_batch_mock.reset_mock()
    snap_now = await actions.load_user_characters(
        user=222,
        use_cache=False,
        include_classicrank=True,
        ctx=ctx,
        curr_time=t1,
    )
    assert snap_now.classicrank_lookup is batch_res
    lookup_batch_mock.assert_awaited_once_with(names=["grouchi", "Unscanned"], curr_time=t1)

    # ClassicRankError (non-auth) and unexpected exceptions degrade gracefully with warning log
    for err, expected_fragment in (
        (ClassicRankError.invalid_name(name="bad", reason="invalid_chars"), "invalid_name"),
        (RuntimeError("unexpected"), "Unexpected error during ClassicRank list lookup"),
    ):
        caplog.clear()
        lookup_batch_mock.reset_mock()
        lookup_batch_mock.side_effect = err
        with caplog.at_level("WARNING", logger="services.user_characters.actions"):
            degraded = await actions.load_user_characters(user=222, include_classicrank=True, ctx=ctx)
        assert degraded.characters == tuple(chars)
        assert degraded.classicrank_lookup is None
        assert any(expected_fragment in rec.message for rec in caplog.records)

    # AUTH_FAILED degrades gracefully without emitting duplicate warning log
    caplog.clear()
    lookup_batch_mock.reset_mock()
    lookup_batch_mock.side_effect = ClassicRankError.auth_failed(status_code=401, reason="bad_key")
    with caplog.at_level("WARNING", logger="services.user_characters.actions"):
        auth_degraded = await actions.load_user_characters(user=222, include_classicrank=True, ctx=ctx)
    assert auth_degraded.characters == tuple(chars)
    assert auth_degraded.classicrank_lookup is None
    assert caplog.records == []


async def test_add_user_character_persists_translates_errors_and_records_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 9, 13, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    saved = UserCharacter(id=1, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=t0)
    create_mock = AsyncMock(return_value=saved)
    monkeypatch.setattr(actions, "create_user_character", create_mock)

    ctx = GuildContext(guild_id=111, curr_time=t0)
    user_obj = SimpleNamespace(id=222)
    res_ctx = await actions.add_user_character(
        user=user_obj,  # type: ignore[arg-type]
        raw_name="  Dark\t Knight  ",
        ctx=ctx,
    )
    assert res_ctx.character is saved
    create_mock.assert_awaited_once_with(user_id=222, name="Dark Knight", curr_time=t0)

    # Explicit `curr_time` overrides `ctx.curr_time`, and omitting `ctx` records against GLOBAL_METRIC_SERVER_ID
    create_mock.reset_mock()
    res_global = await actions.add_user_character(user=222, raw_name="Bishop", curr_time=t1)
    assert res_global.character is saved
    create_mock.assert_awaited_once_with(user_id=222, name="Bishop", curr_time=t1)

    # UserCharacterAlreadyRegisteredError -> ALREADY_REGISTERED_BY_OTHER (no metric recorded)
    monkeypatch.setattr(
        actions,
        "create_user_character",
        AsyncMock(side_effect=UserCharacterAlreadyRegisteredError(name="Dark Knight", owner_user_id=333)),
    )
    with pytest.raises(UserCharactersError) as other_exc:
        await actions.add_user_character(user=222, raw_name="Dark Knight", ctx=ctx)
    assert other_exc.value.code is UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER
    assert other_exc.value.context.name == "Dark Knight"
    assert other_exc.value.context.user_id == "333"

    # Constraint-race path without a known owner leaves user_id unset
    monkeypatch.setattr(
        actions,
        "create_user_character",
        AsyncMock(side_effect=UserCharacterAlreadyRegisteredError(name="Dark Knight", owner_user_id=None)),
    )
    with pytest.raises(UserCharactersError) as unknown_owner_exc:
        await actions.add_user_character(user=222, raw_name="Dark Knight", ctx=ctx)
    assert unknown_owner_exc.value.code is UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER
    assert unknown_owner_exc.value.context.user_id is None

    # DuplicateRecordError -> ALREADY_EXISTS (no metric recorded)
    monkeypatch.setattr(actions, "create_user_character", AsyncMock(side_effect=DuplicateRecordError("dup")))
    with pytest.raises(UserCharactersError) as dup_exc:
        await actions.add_user_character(user=222, raw_name="Dark Knight", ctx=ctx)
    assert dup_exc.value.code is UserCharactersErrorCode.ALREADY_EXISTS
    assert dup_exc.value.context.name == "Dark Knight"

    # UserCharacterCapacityError -> CAPACITY_REACHED (no metric recorded)
    monkeypatch.setattr(
        actions,
        "create_user_character",
        AsyncMock(side_effect=UserCharacterCapacityError(max_characters=10, current_count=10, requested_count=1)),
    )
    with pytest.raises(UserCharactersError) as cap_exc:
        await actions.add_user_character(user=222, raw_name="Eleventh", ctx=ctx)
    assert cap_exc.value.code is UserCharactersErrorCode.CAPACITY_REACHED
    assert cap_exc.value.context.limit == 10
    assert cap_exc.value.context.current_count == 10

    # Invalid name rejects before calling create_user_character
    fail_create_mock = AsyncMock()
    monkeypatch.setattr(actions, "create_user_character", fail_create_mock)
    with pytest.raises(UserCharactersError) as bad_exc:
        await actions.add_user_character(user=222, raw_name="   ", ctx=ctx)
    assert bad_exc.value.code is UserCharactersErrorCode.NAME_MISSING
    fail_create_mock.assert_not_awaited()

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_CHARACTER_ADDED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_CHARACTER_ADDED)] == (1, MetricUserType.REGULAR)


async def test_prepare_add_user_character_checks_eligibility_and_classicrank_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 9, 13, 0, 0, tzinfo=UTC)
    ctx = GuildContext(guild_id=111, curr_time=t0)

    by_name_mock = AsyncMock(return_value=None)
    get_chars_mock = AsyncMock(return_value=[])
    lookup_mock = AsyncMock()
    monkeypatch.setattr(actions, "get_user_character_by_name", by_name_mock)
    monkeypatch.setattr(actions, "get_user_characters", get_chars_mock)
    monkeypatch.setattr(actions, "lookup_classicrank_character", lookup_mock)

    # Invalid name rejects before any DB or ClassicRank calls
    with pytest.raises(UserCharactersError) as missing_exc:
        await actions.prepare_add_user_character(user=222, raw_name="   ", ctx=ctx)
    assert missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
    with pytest.raises(UserCharactersError) as long_exc:
        await actions.prepare_add_user_character(user=222, raw_name="x" * (USER_CHARACTER_NAME_MAX_LENGTH + 1), ctx=ctx)
    assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
    by_name_mock.assert_not_awaited()
    get_chars_mock.assert_not_awaited()
    lookup_mock.assert_not_awaited()

    # Global match owned by caller raises ALREADY_EXISTS before get_user_characters or ClassicRank lookup
    by_name_mock.return_value = UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0)
    with pytest.raises(UserCharactersError) as self_dup_exc:
        await actions.prepare_add_user_character(user=222, raw_name="hero", ctx=ctx)
    assert self_dup_exc.value.code is UserCharactersErrorCode.ALREADY_EXISTS
    assert self_dup_exc.value.context.name == "hero"
    get_chars_mock.assert_not_awaited()
    lookup_mock.assert_not_awaited()

    # Global match owned by another user raises ALREADY_REGISTERED_BY_OTHER before get_user_characters or ClassicRank
    by_name_mock.return_value = UserCharacter(
        id=2,
        user_id=333,
        name="TakenHero",
        normalized_name="takenhero",
        created_at=t0,
    )
    with pytest.raises(UserCharactersError) as other_dup_exc:
        await actions.prepare_add_user_character(user=222, raw_name="TakenHero", ctx=ctx)
    assert other_dup_exc.value.code is UserCharactersErrorCode.ALREADY_REGISTERED_BY_OTHER
    assert other_dup_exc.value.context.name == "TakenHero"
    assert other_dup_exc.value.context.user_id == "333"
    get_chars_mock.assert_not_awaited()
    lookup_mock.assert_not_awaited()

    # Defense-in-depth self-duplicate check in get_user_characters raises ALREADY_EXISTS
    by_name_mock.return_value = None
    get_chars_mock.return_value = [
        UserCharacter(id=3, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
    ]
    with pytest.raises(UserCharactersError) as fallback_dup_exc:
        await actions.prepare_add_user_character(user=222, raw_name="HERO", ctx=ctx)
    assert fallback_dup_exc.value.code is UserCharactersErrorCode.ALREADY_EXISTS
    get_chars_mock.assert_awaited_once_with(user_id=222, use_cache=False)
    lookup_mock.assert_not_awaited()

    # Capacity reached raises CAPACITY_REACHED before ClassicRank lookup
    get_chars_mock.return_value = [
        UserCharacter(id=idx + 1, user_id=222, name=f"Char {idx + 1}", normalized_name=f"char {idx + 1}")
        for idx in range(USER_MAX_CHARACTERS)
    ]
    with pytest.raises(UserCharactersError) as cap_exc:
        await actions.prepare_add_user_character(user=222, raw_name="Eleventh", ctx=ctx)
    assert cap_exc.value.code is UserCharactersErrorCode.CAPACITY_REACHED
    assert cap_exc.value.context.limit == USER_MAX_CHARACTERS
    assert cap_exc.value.context.current_count == USER_MAX_CHARACTERS
    lookup_mock.assert_not_awaited()

    # ClassicRank FOUND adopts canonical capitalization when normalized key matches
    # and passes ctx.curr_time / explicit curr_time
    get_chars_mock.return_value = []
    found_result = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="Asianeu",
            display_name="Asianeu",
            level=94,
            job="Hunter",
            fame=220,
        ),
        fetched_at=t0,
        source=ClassicRankLookupSource.API,
    )
    lookup_mock.return_value = found_result
    prep_found = await actions.prepare_add_user_character(user=222, raw_name="  asianeu ", ctx=ctx)
    assert isinstance(prep_found, FoundCharacterRegistration)
    assert prep_found.lookup_result is found_result
    assert prep_found.character_name == "Asianeu"
    lookup_mock.assert_awaited_once_with(name="asianeu", curr_time=t0)

    # Mismatched ClassicRank name preserves requested name, and explicit `curr_time` overrides `ctx.curr_time`
    mismatched_result = ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="OtherName",
            display_name="OtherName",
            level=50,
            fame=10,
        ),
        fetched_at=t1,
        source=ClassicRankLookupSource.CACHE,
    )
    lookup_mock.reset_mock()
    lookup_mock.return_value = mismatched_result
    prep_mismatched = await actions.prepare_add_user_character(user=222, raw_name="asianeu", ctx=ctx, curr_time=t1)
    assert isinstance(prep_mismatched, FoundCharacterRegistration)
    assert prep_mismatched.lookup_result is mismatched_result
    assert prep_mismatched.character_name == "asianeu"
    lookup_mock.assert_awaited_once_with(name="asianeu", curr_time=t1)

    # NOT_FOUND and INVALID_NAME map to MissingCharacterRegistration
    for not_found_err, raw_name, expected_name in (
        (ClassicRankError.not_found(name="Unscanned", world="windia"), "Unscanned", "Unscanned"),
        (
            ClassicRankError.invalid_name(name="Dark Knight", reason="whitespace"),
            "  Dark   Knight ",
            "Dark Knight",
        ),
    ):
        lookup_mock.reset_mock()
        lookup_mock.side_effect = not_found_err
        prep_not_found = await actions.prepare_add_user_character(user=222, raw_name=raw_name, ctx=ctx)
        assert prep_not_found == MissingCharacterRegistration(character_name=expected_name)

    # RATE_LIMITED, UPSTREAM_UNAVAILABLE, INVALID_RESPONSE map to UnavailableCharacterRegistration with a warning log
    for avail_err in (
        ClassicRankError.rate_limited(retry_after_seconds=30.0, name="Hero", world="windia"),
        ClassicRankError.upstream_unavailable(status_code=503, reason="outage"),
        ClassicRankError.invalid_response(reason="bad_json", status_code=200),
    ):
        caplog.clear()
        lookup_mock.reset_mock()
        lookup_mock.side_effect = avail_err
        with caplog.at_level("WARNING", logger="services.user_characters.actions"):
            prep_unavail = await actions.prepare_add_user_character(user=222, raw_name="Hero", ctx=ctx)
        assert prep_unavail == UnavailableCharacterRegistration(character_name="Hero")
        assert any(avail_err.code.value in rec.message for rec in caplog.records)

    # AUTH_FAILED maps to UnavailableCharacterRegistration without emitting duplicate warning log
    caplog.clear()
    lookup_mock.reset_mock()
    lookup_mock.side_effect = ClassicRankError.auth_failed(status_code=401, reason="bad_key")
    with caplog.at_level("WARNING", logger="services.user_characters.actions"):
        prep_auth = await actions.prepare_add_user_character(user=222, raw_name="Hero", ctx=ctx)
    assert prep_auth == UnavailableCharacterRegistration(character_name="Hero")
    assert caplog.records == []


async def test_remove_user_character_deletes_translates_not_found_and_records_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    deleted_row = UserCharacter(id=1, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=t0)
    delete_mock = AsyncMock(return_value=deleted_row)
    monkeypatch.setattr(actions, "delete_user_character", delete_mock)

    ctx = GuildContext(guild_id=111, curr_time=t0)
    res_ctx = await actions.remove_user_character(user=222, raw_name="  dark   knight ", ctx=ctx)
    assert res_ctx.character is deleted_row
    delete_mock.assert_awaited_once_with(user_id=222, name="dark knight")

    delete_mock.reset_mock()
    await actions.remove_user_character(user=222, raw_name="Bishop")
    delete_mock.assert_awaited_once_with(user_id=222, name="Bishop")

    # Missing character raises CHARACTER_NOT_FOUND without recording metric
    monkeypatch.setattr(actions, "delete_user_character", AsyncMock(return_value=None))
    with pytest.raises(UserCharactersError) as missing_exc:
        await actions.remove_user_character(user=222, raw_name="Unknown", ctx=ctx)
    assert missing_exc.value.code is UserCharactersErrorCode.CHARACTER_NOT_FOUND
    assert missing_exc.value.context.name == "Unknown"

    # Invalid name rejects before calling delete_user_character
    fail_delete_mock = AsyncMock()
    monkeypatch.setattr(actions, "delete_user_character", fail_delete_mock)
    with pytest.raises(UserCharactersError) as bad_exc:
        await actions.remove_user_character(user=222, raw_name="x" * (USER_CHARACTER_NAME_MAX_LENGTH + 1), ctx=ctx)
    assert bad_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
    fail_delete_mock.assert_not_awaited()

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_CHARACTER_REMOVED)] == (1, MetricUserType.UNKNOWN)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_CHARACTER_REMOVED)] == (1, MetricUserType.REGULAR)


async def test_search_user_character_candidates_ranks_prefix_before_substring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    chars = [
        UserCharacter(id=1, user_id=222, name="Shadow Hero", normalized_name="shadow hero", created_at=t0),
        UserCharacter(id=2, user_id=222, name="Heroic", normalized_name="heroic", created_at=t0),
        UserCharacter(id=3, user_id=222, name="Caf\u00e9 Mage", normalized_name="caf\u00e9 mage", created_at=t0),
        UserCharacter(id=4, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
    ]
    get_mock = AsyncMock(return_value=chars)
    monkeypatch.setattr(actions, "get_user_characters", get_mock)

    assert await actions.search_user_character_candidates(user=222, limit=0) == []

    # Empty/whitespace query preserves insert order
    all_candidates = await actions.search_user_character_candidates(user=222, query="   ")
    assert [c.name for c in all_candidates] == ["Shadow Hero", "Heroic", "Caf\u00e9 Mage", "Hero"]
    get_mock.assert_awaited_once_with(user_id=222, use_cache=True)

    # Prefix matches ("Heroic", "Hero") precede substring match ("Shadow Hero") while preserving insert order
    matched = await actions.search_user_character_candidates(user=222, query="  HERO ", limit=2, use_cache=False)
    assert [c.name for c in matched] == ["Heroic", "Hero"]
    get_mock.assert_awaited_with(user_id=222, use_cache=False)

    matched_all = await actions.search_user_character_candidates(user=222, query="hero")
    assert [c.name for c in matched_all] == ["Heroic", "Hero", "Shadow Hero"]

    # Unicode NFD query matches NFC normalized_name
    matched_unicode = await actions.search_user_character_candidates(user=222, query="CAFE\u0301")
    assert [c.name for c in matched_unicode] == ["Caf\u00e9 Mage"]


@pytest.mark.parametrize("flags", [{"bot": True, "system": False}, {"bot": False, "system": True}])
async def test_add_prepare_and_remove_reject_bot_or_system_targets(
    monkeypatch: pytest.MonkeyPatch,
    flags: dict[str, bool],
) -> None:
    create_mock = AsyncMock()
    delete_mock = AsyncMock()
    by_name_mock = AsyncMock()
    lookup_mock = AsyncMock()
    monkeypatch.setattr(actions, "create_user_character", create_mock)
    monkeypatch.setattr(actions, "delete_user_character", delete_mock)
    monkeypatch.setattr(actions, "get_user_character_by_name", by_name_mock)
    monkeypatch.setattr(actions, "lookup_classicrank_character", lookup_mock)
    bot_user = SimpleNamespace(id=777, **flags)

    for call in (actions.add_user_character, actions.prepare_add_user_character, actions.remove_user_character):
        with pytest.raises(UserCharactersError) as exc:
            await call(user=bot_user, raw_name="Hero")  # type: ignore[arg-type]
        assert exc.value.code is UserCharactersErrorCode.BOT_TARGET
        assert exc.value.context.user_id == "777"

    create_mock.assert_not_awaited()
    delete_mock.assert_not_awaited()
    by_name_mock.assert_not_awaited()
    lookup_mock.assert_not_awaited()


def _make_member(
    *,
    user_id: int,
    guild_id: int = 111,
    bot: bool = False,
    system: bool = False,
    is_admin: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = system
    member.guild = MagicMock(spec=discord.Guild)
    member.guild.id = guild_id
    member.roles = []
    member.guild_permissions = discord.Permissions(administrator=is_admin)
    return member


async def test_admin_actor_authorization_membership_metrics_and_audit_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    ctx = GuildContext(guild_id=111, guild=guild, curr_time=t0)
    admin_actor = _make_member(user_id=222, guild_id=111, is_admin=True)
    target = _make_member(user_id=555, guild_id=111)

    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    # Self path skips authorize_server_admin
    auth_mock = AsyncMock()
    monkeypatch.setattr(actions, "authorize_server_admin", auth_mock)
    monkeypatch.setattr(actions, "get_user_character_by_name", AsyncMock(return_value=None))
    monkeypatch.setattr(actions, "get_user_characters", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        actions,
        "lookup_classicrank_character",
        AsyncMock(side_effect=ClassicRankError.not_found(name="Hero", world="windia")),
    )
    await actions.prepare_add_user_character(user=admin_actor, actor=admin_actor, raw_name="Hero", ctx=ctx)
    auth_mock.assert_not_awaited()

    # Non-admin raises AdminPermissionError before non-member, bot, or name checks and without DB/REST calls
    monkeypatch.setattr(actions, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    create_mock = AsyncMock()
    delete_mock = AsyncMock()
    by_name_mock = AsyncMock()
    monkeypatch.setattr(actions, "create_user_character", create_mock)
    monkeypatch.setattr(actions, "delete_user_character", delete_mock)
    monkeypatch.setattr(actions, "get_user_character_by_name", by_name_mock)
    guild.fetch_member = AsyncMock()

    plain_user = MagicMock(spec=discord.User)
    plain_user.id = 777
    bot_target = _make_member(user_id=556, guild_id=111, bot=True)

    for bad_target in (plain_user, bot_target, target):
        with pytest.raises(AdminPermissionError):
            await actions.prepare_add_user_character(user=bad_target, actor=admin_actor, raw_name="   ", ctx=ctx)
        with pytest.raises(AdminPermissionError):
            await actions.add_user_character(
                user=bad_target,
                actor=admin_actor,
                raw_name="   ",
                ctx=ctx,
                verify_target_member=True,
            )
        with pytest.raises(AdminPermissionError):
            await actions.remove_user_character(user=bad_target, actor=admin_actor, raw_name="   ", ctx=ctx)
    create_mock.assert_not_awaited()
    delete_mock.assert_not_awaited()
    by_name_mock.assert_not_awaited()
    guild.fetch_member.assert_not_awaited()

    # Admin delegation without ctx raises GUILD_ONLY
    monkeypatch.setattr(actions, "authorize_server_admin", AsyncMock())
    with pytest.raises(UserCharactersError) as guild_exc:
        await actions.prepare_add_user_character(user=target, actor=admin_actor, raw_name="Hero", ctx=None)
    assert guild_exc.value.code is CommonErrorCode.GUILD_ONLY

    # Admin delegation rejects non-Member and wrong-guild Member with MEMBER_NOT_FOUND
    wrong_guild_target = _make_member(user_id=778, guild_id=999)
    for non_member, expected_id in ((plain_user, "777"), (wrong_guild_target, "778")):
        with pytest.raises(UserCharactersError) as mem_exc:
            await actions.prepare_add_user_character(user=non_member, actor=admin_actor, raw_name="Hero", ctx=ctx)
        assert mem_exc.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
        assert mem_exc.value.context.user_id == expected_id
        with pytest.raises(UserCharactersError) as rem_mem_exc:
            await actions.remove_user_character(user=non_member, actor=admin_actor, raw_name="Hero", ctx=ctx)
        assert rem_mem_exc.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
        assert rem_mem_exc.value.context.user_id == expected_id

    # verify_target_member=True checks REST guild.fetch_member, handles NotFound / None guild, and rejects fetched bots
    resp = SimpleNamespace(status=404, reason="Not Found")
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(response=resp, message="gone"))  # type: ignore[arg-type]
    with pytest.raises(UserCharactersError) as not_found_exc:
        await actions.add_user_character(
            user=target,
            actor=admin_actor,
            raw_name="Hero",
            ctx=ctx,
            verify_target_member=True,
        )
    assert not_found_exc.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
    assert not_found_exc.value.context.user_id == "555"

    with pytest.raises(UserCharactersError) as no_guild_exc:
        await actions.add_user_character(
            user=target,
            actor=admin_actor,
            raw_name="Hero",
            ctx=GuildContext(guild_id=111, guild=None, curr_time=t0),
            verify_target_member=True,
        )
    assert no_guild_exc.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND

    guild.fetch_member = AsyncMock(return_value=_make_member(user_id=555, guild_id=111, bot=True))
    with pytest.raises(UserCharactersError) as rest_bot_exc:
        await actions.add_user_character(
            user=target,
            actor=admin_actor,
            raw_name="Hero",
            ctx=ctx,
            verify_target_member=True,
        )
    assert rest_bot_exc.value.code is UserCharactersErrorCode.BOT_TARGET
    assert rest_bot_exc.value.context.action == "admin_add"

    # Successful admin add & remove emit audit INFO logs and attribute metrics to the admin actor
    fresh_target = _make_member(user_id=555, guild_id=111, is_admin=False)
    guild.fetch_member = AsyncMock(return_value=fresh_target)
    saved_char = UserCharacter(id=1, user_id=555, name="Hero", normalized_name="hero", created_at=t0)
    monkeypatch.setattr(actions, "create_user_character", AsyncMock(return_value=saved_char))
    monkeypatch.setattr(actions, "delete_user_character", AsyncMock(return_value=saved_char))

    with caplog.at_level("INFO", logger="services.user_characters.actions"):
        await actions.add_user_character(
            user=target,
            actor=admin_actor,
            raw_name="Hero",
            ctx=ctx,
            verify_target_member=True,
        )
        await actions.remove_user_character(
            user=target,
            actor=admin_actor,
            raw_name="Hero",
            ctx=ctx,
        )
    guild.fetch_member.assert_awaited_once_with(555)
    assert "Admin 222 added character 'Hero' to user 555 in server 111" in caplog.text
    assert "Admin 222 removed character 'Hero' from user 555 in server 111" in caplog.text

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(111, MetricName.USER_CHARACTER_ADDED)] == (1, MetricUserType.ADMIN)
    assert counter_map[(111, MetricName.USER_CHARACTER_REMOVED)] == (1, MetricUserType.ADMIN)

    # Chunked guild trusts get_member without calling fetch_member (both hit and miss).
    guild.chunked = True
    guild.get_member = MagicMock(return_value=fresh_target)
    guild.fetch_member = AsyncMock()
    await actions.add_user_character(
        user=target,
        actor=admin_actor,
        raw_name="Hero",
        ctx=ctx,
        verify_target_member=True,
    )
    guild.fetch_member.assert_not_awaited()

    guild.get_member = MagicMock(return_value=None)
    with pytest.raises(UserCharactersError) as chunked_not_found_exc:
        await actions.add_user_character(
            user=target,
            actor=admin_actor,
            raw_name="Hero",
            ctx=ctx,
            verify_target_member=True,
        )
    assert chunked_not_found_exc.value.code is UserCharactersErrorCode.MEMBER_NOT_FOUND
    guild.fetch_member.assert_not_awaited()
    guild.chunked = False


async def test_search_user_character_candidates_authorizes_admin_for_other_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    chars = [UserCharacter(id=1, user_id=555, name="Hero", normalized_name="hero", created_at=t0)]
    get_mock = AsyncMock(return_value=chars)
    monkeypatch.setattr(actions, "get_user_characters", get_mock)
    ctx = GuildContext(guild_id=111)
    actor = _make_member(user_id=222)

    # Self lookup skips authorize_server_admin
    auth_mock = AsyncMock()
    monkeypatch.setattr(actions, "authorize_server_admin", auth_mock)
    assert await actions.search_user_character_candidates(user=actor, actor=actor, ctx=ctx) == chars
    auth_mock.assert_not_awaited()

    # Other user without ctx raises GUILD_ONLY
    with pytest.raises(UserCharactersError) as guild_exc:
        await actions.search_user_character_candidates(user=555, actor=actor, ctx=None)
    assert guild_exc.value.code is CommonErrorCode.GUILD_ONLY

    # Other user checks authorize_server_admin
    res = await actions.search_user_character_candidates(user=555, actor=actor, ctx=ctx, query="he")
    assert res == chars
    auth_mock.assert_awaited_once_with(guild_id=111, user=actor)

    monkeypatch.setattr(actions, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    get_mock.reset_mock()
    with pytest.raises(AdminPermissionError):
        await actions.search_user_character_candidates(user=555, actor=actor, ctx=ctx, query="he")
    get_mock.assert_not_awaited()


async def test_add_user_character_day_one_seeding_cache_fallback_and_failure_suppression(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pst = timezone(timedelta(hours=-8))
    local_now = datetime(2026, 12, 14, 18, 0, 0, tzinfo=pst)
    utc_now = local_now.astimezone(UTC)  # 2026-12-15 02:00:00 UTC

    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: utc_now)
    set_metrics_collector(collector)

    saved = UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=utc_now)
    monkeypatch.setattr(actions, "create_user_character", AsyncMock(return_value=saved))
    seed_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(actions, "create_classicrank_daily_history", seed_mock)

    hero_snapshot = ClassicRankCharacter(
        world="windia",
        name="Hero",
        display_name="Hero",
        level=50,
        fame=10,
        overall_rank=120,
    )

    # 1. Explicit classicrank_snapshot seeds using the UTC calendar date of curr_time.
    res = await actions.add_user_character(
        user=222,
        raw_name="Hero",
        curr_time=local_now,
        classicrank_snapshot=hero_snapshot,
    )
    assert res.character is saved
    seed_mock.assert_awaited_once_with(
        snapshot=hero_snapshot,
        utc_day=date(2026, 12, 15),
        recorded_at=utc_now,
    )

    # 2. When snapshot is omitted, fresh L1 cache entry seeds; stale cache entry is skipped.
    seed_mock.reset_mock()
    fresh_record = ClassicRankCharacterRecord(
        world="windia",
        normalized_name="hero",
        name="Hero",
        display_name="Hero",
        level=50,
        fame=10,
        overall_rank=120,
        fetched_at=utc_now - timedelta(seconds=60),
    )
    put_cached_classicrank_character(record=fresh_record)
    await actions.add_user_character(user=222, raw_name="Hero", curr_time=utc_now)
    seed_mock.assert_awaited_once_with(
        snapshot=fresh_record.to_character(),
        utc_day=date(2026, 12, 15),
        recorded_at=utc_now,
    )

    seed_mock.reset_mock()
    stale_record = ClassicRankCharacterRecord(
        world="windia",
        normalized_name="hero",
        name="Hero",
        display_name="Hero",
        level=48,
        fame=9,
        overall_rank=150,
        fetched_at=utc_now - timedelta(seconds=CLASSICRANK_SNAPSHOT_TTL_SECONDS + 1),
    )
    put_cached_classicrank_character(record=stale_record)
    await actions.add_user_character(user=222, raw_name="Hero", curr_time=utc_now)
    seed_mock.assert_not_awaited()

    # 3. Mismatched snapshot name logs a warning and skips seeding without failing registration.
    seed_mock.reset_mock()
    other_snapshot = ClassicRankCharacter(world="windia", name="Bishop", display_name="Bishop", level=99, fame=50)
    with caplog.at_level(logging.WARNING, logger="services.user_characters.actions"):
        mismatch_res = await actions.add_user_character(
            user=222,
            raw_name="Hero",
            curr_time=utc_now,
            classicrank_snapshot=other_snapshot,
        )
    assert mismatch_res.character is saved
    seed_mock.assert_not_awaited()
    assert any("mismatch" in rec.message for rec in caplog.records)

    # 4. Seed DB failure is logged and suppressed so character registration still succeeds and records metrics.
    caplog.clear()
    monkeypatch.setattr(
        actions,
        "create_classicrank_daily_history",
        AsyncMock(side_effect=DatabaseUnavailableError("db down")),
    )
    with caplog.at_level(logging.WARNING, logger="services.user_characters.actions"):
        fail_res = await actions.add_user_character(
            user=222,
            raw_name="Hero",
            curr_time=utc_now,
            classicrank_snapshot=hero_snapshot,
        )
    assert fail_res.character is saved
    assert any("Failed to seed ClassicRank daily history" in rec.message for rec in caplog.records)

    # 5. Failed create_user_character never calls create_classicrank_daily_history.
    seed_not_called = AsyncMock()
    monkeypatch.setattr(actions, "create_classicrank_daily_history", seed_not_called)
    monkeypatch.setattr(actions, "create_user_character", AsyncMock(side_effect=DuplicateRecordError("dup")))
    with pytest.raises(UserCharactersError):
        await actions.add_user_character(
            user=222,
            raw_name="Hero",
            curr_time=utc_now,
            classicrank_snapshot=hero_snapshot,
        )
    seed_not_called.assert_not_awaited()

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): c.delta for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.USER_CHARACTER_ADDED)] == 5


async def test_registration_seeding_preserves_baseline_and_supports_same_day_levelup_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day_zero = date(2026, 12, 15)
    day_one = date(2026, 12, 16)
    reg_time = datetime(2026, 12, 15, 0, 5, 0, tzinfo=UTC)
    rereg_time = datetime(2026, 12, 15, 0, 15, 0, tzinfo=UTC)
    same_day_recapture_time = datetime(2026, 12, 15, 0, 25, 0, tzinfo=UTC)
    reset_time = datetime(2026, 12, 16, 0, 0, 5, tzinfo=UTC)

    fake_session = MagicMock()

    @asynccontextmanager
    async def _fake_session_ctx():
        yield fake_session

    monkeypatch.setattr(db_client, "get_session", _fake_session_ctx)
    monkeypatch.setattr(db_client, "get_transaction", _fake_session_ctx)

    history_store: dict[tuple[str, str, date], ClassicRankDailyHistoryRecord] = {}

    async def fake_insert_history_row(*, session, snapshot, utc_day: date, recorded_at: datetime):
        del session
        key = (snapshot.world, snapshot.normalized_name, utc_day)
        if key in history_store:
            return None
        row = ClassicRankDailyHistoryRecord(
            world=snapshot.world,
            normalized_name=snapshot.normalized_name,
            utc_day=utc_day,
            level=snapshot.level,
            fame=snapshot.fame,
            overall_rank=snapshot.overall_rank,
            recorded_at=recorded_at,
        )
        history_store[key] = row
        return row

    async def fake_insert_history_rows(*, session, snapshots, utc_day: date, recorded_at: datetime):
        del session
        saved_rows: list[ClassicRankDailyHistoryRecord] = []
        for snapshot in snapshots:
            key = (snapshot.world, snapshot.normalized_name, utc_day)
            if key in history_store:
                continue
            row = ClassicRankDailyHistoryRecord(
                world=snapshot.world,
                normalized_name=snapshot.normalized_name,
                utc_day=utc_day,
                level=snapshot.level,
                fame=snapshot.fame,
                overall_rank=snapshot.overall_rank,
                recorded_at=recorded_at,
            )
            history_store[key] = row
            saved_rows.append(row)
        return saved_rows

    async def fake_select_history_for_day(*, session, world: str, normalized_names, utc_day: date):
        del session
        return {
            name: history_store[(world, name, utc_day)]
            for name in normalized_names
            if (world, name, utc_day) in history_store
        }

    async def fake_select_latest_prior(*, session, world: str, normalized_names, before_day: date):
        del session
        latest: dict[str, ClassicRankDailyHistoryRecord] = {}
        for name in normalized_names:
            candidates = [
                row for (w, n, d), row in history_store.items() if w == world and n == name and d < before_day
            ]
            if candidates:
                latest[name] = max(candidates, key=lambda r: r.utc_day)
        return latest

    monkeypatch.setattr(cr_executors, "insert_classicrank_daily_history_row", fake_insert_history_row)
    monkeypatch.setattr(cr_executors, "insert_classicrank_daily_history_rows", fake_insert_history_rows)
    monkeypatch.setattr(cr_executors, "select_classicrank_daily_history_for_day", fake_select_history_for_day)
    monkeypatch.setattr(cr_executors, "select_latest_prior_classicrank_history", fake_select_latest_prior)

    registered_chars = [
        UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=reg_time),
        UserCharacter(id=2, user_id=333, name="Bishop", normalized_name="bishop", created_at=reg_time),
    ]
    monkeypatch.setattr(
        actions,
        "create_user_character",
        AsyncMock(side_effect=[registered_chars[0], registered_chars[1], registered_chars[0]]),
    )

    hero_day0 = ClassicRankCharacter(world="windia", name="Hero", display_name="Hero", level=50, fame=10)
    bishop_day0 = ClassicRankCharacter(world="windia", name="Bishop", display_name="Bishop", level=80, fame=30)
    await actions.add_user_character(user=222, raw_name="Hero", curr_time=reg_time, classicrank_snapshot=hero_day0)
    await actions.add_user_character(user=333, raw_name="Bishop", curr_time=reg_time, classicrank_snapshot=bishop_day0)

    # Re-registering Hero later on the same UTC day at level 51 preserves the initial level=50 baseline.
    hero_rereg = ClassicRankCharacter(world="windia", name="Hero", display_name="Hero", level=51, fame=10)
    await actions.add_user_character(user=222, raw_name="Hero", curr_time=rereg_time, classicrank_snapshot=hero_rereg)
    assert history_store[("windia", "hero", day_zero)].level == 50
    assert history_store[("windia", "bishop", day_zero)].level == 80

    # A second capture on the same UTC day (e.g., restart retry) preserves day-one seeds
    # while still inserting any missing character rows.
    unseeded_char = UserCharacter(
        id=3, user_id=444, name="Thief", normalized_name="thief", created_at=same_day_recapture_time
    )
    all_chars = [*registered_chars, unseeded_char]
    monkeypatch.setattr(daily_levelups, "get_all_user_characters", AsyncMock(return_value=all_chars))
    hero_day0_leveled = ClassicRankCharacter(world="windia", name="Hero", display_name="Hero", level=51, fame=11)
    thief_day0 = ClassicRankCharacter(world="windia", name="Thief", display_name="Thief", level=30, fame=5)
    monkeypatch.setattr(
        daily_levelups,
        "lookup_classicrank_characters",
        AsyncMock(
            return_value=ClassicRankBatchLookupResult(
                results=(
                    (
                        "Hero",
                        ClassicRankLookupResult(
                            character=hero_day0_leveled,
                            fetched_at=same_day_recapture_time,
                            source=ClassicRankLookupSource.API,
                        ),
                    ),
                    (
                        "Bishop",
                        ClassicRankLookupResult(
                            character=bishop_day0,
                            fetched_at=same_day_recapture_time,
                            source=ClassicRankLookupSource.API,
                        ),
                    ),
                    (
                        "Thief",
                        ClassicRankLookupResult(
                            character=thief_day0,
                            fetched_at=same_day_recapture_time,
                            source=ClassicRankLookupSource.API,
                        ),
                    ),
                )
            )
        ),
    )
    same_day_capture = await capture_daily_character_history(curr_time=same_day_recapture_time)
    assert same_day_capture.persisted_count == 1
    assert history_store[("windia", "hero", day_zero)].level == 50
    assert history_store[("windia", "thief", day_zero)].level == 30

    # At the next 00:00 UTC reset, Hero is still level 51 while Bishop stayed 80 and Thief stayed 30.
    hero_day1 = ClassicRankCharacter(world="windia", name="Hero", display_name="Hero", level=51, fame=12)
    bishop_day1 = ClassicRankCharacter(world="windia", name="Bishop", display_name="Bishop", level=80, fame=30)
    monkeypatch.setattr(
        daily_levelups,
        "lookup_classicrank_characters",
        AsyncMock(
            return_value=ClassicRankBatchLookupResult(
                results=(
                    (
                        "Hero",
                        ClassicRankLookupResult(
                            character=hero_day1,
                            fetched_at=reset_time,
                            source=ClassicRankLookupSource.API,
                        ),
                    ),
                    (
                        "Bishop",
                        ClassicRankLookupResult(
                            character=bishop_day1,
                            fetched_at=reset_time,
                            source=ClassicRankLookupSource.API,
                        ),
                    ),
                    (
                        "Thief",
                        ClassicRankLookupResult(
                            character=thief_day0,
                            fetched_at=reset_time,
                            source=ClassicRankLookupSource.API,
                        ),
                    ),
                )
            )
        ),
    )

    capture_res = await capture_daily_character_history(curr_time=reset_time)
    assert capture_res.persisted_count == 3

    today_rows = await get_classicrank_daily_history_for_day(
        normalized_names=["hero", "bishop", "thief"],
        utc_day=day_one,
    )
    prior_rows = await get_latest_prior_classicrank_history(
        normalized_names=["hero", "bishop", "thief"],
        before_day=day_one,
    )
    leveled_names = [
        name for name, row in today_rows.items() if name in prior_rows and row.level > prior_rows[name].level
    ]
    assert leveled_names == ["hero"]
    assert prior_rows["hero"].level == 50
    assert today_rows["hero"].level == 51
    assert today_rows["bishop"].level == prior_rows["bishop"].level == 80
    assert today_rows["thief"].level == prior_rows["thief"].level == 30


async def test_load_server_characters_filters_enriches_and_sorts(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    # Empty DB returns an empty snapshot without calling ClassicRank.
    monkeypatch.setattr(actions, "get_all_user_characters", AsyncMock(return_value=[]))
    load_cached_mock = AsyncMock(return_value={})
    monkeypatch.setattr(actions, "load_cached_classicrank_characters", load_cached_mock)

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild.get_member = MagicMock(return_value=None)
    ctx = GuildContext(guild_id=111, guild=guild)

    empty_snap = await actions.load_server_characters(ctx=ctx)
    assert empty_snap == ServerCharactersSnapshot(server_id=111, entries=())
    load_cached_mock.assert_not_awaited()

    # Unresolvable guild returns an empty snapshot and logs a warning.
    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(return_value=None)
    no_guild_ctx = GuildContext(guild_id=999, guild=None, bot=bot)
    with caplog.at_level("WARNING"):
        no_guild_snap = await actions.load_server_characters(ctx=no_guild_ctx)
    assert no_guild_snap == ServerCharactersSnapshot(server_id=999, entries=())
    assert "999" in caplog.text

    # Guild resolved via bot.get_guild filters out non-members and bots, includes all characters per member,
    # and sorts by level descending (including level 0 before None) with deterministic alphabetical tie-breakers.
    alice = MagicMock(spec=discord.Member)
    alice.id = 100
    alice.bot = False
    alice.system = False
    alice.display_name = "Alice"
    alice.name = "alice"

    bob = MagicMock(spec=discord.Member)
    bob.id = 200
    bob.bot = False
    bob.system = False
    bob.display_name = "bob"
    bob.name = "bob"

    bot_member = MagicMock(spec=discord.Member)
    bot_member.id = 300
    bot_member.bot = True
    bot_member.system = False
    bot_member.display_name = "HelperBot"

    members = {100: alice, 200: bob, 300: bot_member}
    resolved_guild = MagicMock(spec=discord.Guild)
    resolved_guild.id = 111
    resolved_guild.get_member = MagicMock(side_effect=lambda uid: members.get(uid))
    bot.get_guild = MagicMock(return_value=resolved_guild)

    rows = [
        UserCharacter(id=1, user_id=100, name="AliceLow", normalized_name="alicelow", created_at=t0),
        UserCharacter(id=2, user_id=100, name="AliceHigh", normalized_name="alicehigh", created_at=t0),
        UserCharacter(id=3, user_id=100, name="AliceUnscanned", normalized_name="aliceunscanned", created_at=t0),
        UserCharacter(id=4, user_id=200, name="BobZero", normalized_name="bobzero", created_at=t0),
        UserCharacter(id=5, user_id=200, name="BobTie", normalized_name="bobtie", created_at=t0),
        UserCharacter(id=6, user_id=300, name="BotChar", normalized_name="botchar", created_at=t0),
        UserCharacter(id=7, user_id=400, name="OutsiderChar", normalized_name="outsiderchar", created_at=t0),
    ]
    monkeypatch.setattr(actions, "get_all_user_characters", AsyncMock(return_value=rows))

    cr_records = {
        "alicehigh": ClassicRankCharacterRecord(
            world="windia",
            normalized_name="alicehigh",
            name="AliceHigh",
            display_name="AliceHigh",
            level=150,
            job="Hero",
            family="Warrior",
            fame=10,
            fetched_at=t0,
        ),
        "alicelow": ClassicRankCharacterRecord(
            world="windia",
            normalized_name="alicelow",
            name="AliceLow",
            display_name="AliceLow",
            level=80,
            job="Bishop",
            family="Magician",
            fame=5,
            fetched_at=t0,
        ),
        "bobtie": ClassicRankCharacterRecord(
            world="windia",
            normalized_name="bobtie",
            name="BobTie",
            display_name="BobTie",
            level=80,
            job="Night Lord",
            family="Thief",
            fame=2,
            fetched_at=t0,
        ),
        "bobzero": ClassicRankCharacterRecord(
            world="windia",
            normalized_name="bobzero",
            name="BobZero",
            display_name="BobZero",
            level=0,
            job=None,
            family="Beginner",
            fame=0,
            fetched_at=t0,
        ),
    }
    load_cached_mock = AsyncMock(return_value=cr_records)
    monkeypatch.setattr(actions, "load_cached_classicrank_characters", load_cached_mock)

    bot_ctx = GuildContext(guild_id=111, guild=None, bot=bot)
    snap = await actions.load_server_characters(ctx=bot_ctx)

    assert snap.server_id == 111
    assert [
        (
            entry.display_name,
            entry.character_name,
            entry.character_job,
            entry.character_job_family,
            entry.character_level,
        )
        for entry in snap.entries
    ] == [
        ("Alice", "AliceHigh", "Hero", "Warrior", 150),
        ("Alice", "AliceLow", "Bishop", "Magician", 80),
        ("bob", "BobTie", "Night Lord", "Thief", 80),
        ("bob", "BobZero", None, "Beginner", 0),
        ("Alice", "AliceUnscanned", None, None, None),
    ]
    assert isinstance(snap.entries[0], ServerCharacterEntry)
    # Only guild members' characters are passed to ClassicRank cache lookup (excludes bot and outsider).
    assert load_cached_mock.await_args is not None
    assert load_cached_mock.await_args.kwargs["character_names"] == [
        "AliceLow",
        "AliceHigh",
        "AliceUnscanned",
        "BobZero",
        "BobTie",
    ]
    # `get_member` is called once per unique user_id (cached across Alice's 3 and Bob's 2 characters).
    assert resolved_guild.get_member.call_count == 4


async def test_user_character_mutations_notify_rotation_hooks_on_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.rotation_hooks import register_rotation_hook_listeners

    t0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    events: list[tuple[int, int | None]] = []
    register_rotation_hook_listeners(on_user_updated=lambda uid, sid: events.append((uid, sid)))

    saved_char = UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero")
    target_char = UserCharacter(id=2, user_id=333, name="Bishop", normalized_name="bishop")
    monkeypatch.setattr(actions, "create_user_character", AsyncMock(return_value=saved_char))
    monkeypatch.setattr(
        actions,
        "delete_user_character",
        AsyncMock(side_effect=[saved_char, None]),
    )

    await actions.add_user_character(user=222, raw_name="Hero", curr_time=t0)
    await actions.remove_user_character(user=222, raw_name="Hero")
    with pytest.raises(UserCharactersError) as missing_exc:
        await actions.remove_user_character(user=222, raw_name="Hero")
    assert missing_exc.value.code is UserCharactersErrorCode.CHARACTER_NOT_FOUND

    # Admin-add notifies the target owner_user_id, and capacity/duplicate error skips notification.
    admin_ctx = GuildContext(guild_id=111, curr_time=t0)
    admin_actor = MagicMock(spec=discord.Member, id=999, bot=False, system=False)
    target_member = MagicMock(spec=discord.Member, id=333, bot=False, system=False)
    target_member.guild = SimpleNamespace(id=111)
    monkeypatch.setattr(actions, "authorize_server_admin", AsyncMock())
    monkeypatch.setattr(actions, "create_user_character", AsyncMock(return_value=target_char))
    await actions.add_user_character(user=target_member, raw_name="Bishop", ctx=admin_ctx, actor=admin_actor)

    monkeypatch.setattr(actions, "create_user_character", AsyncMock(side_effect=DuplicateRecordError("dup")))
    with pytest.raises(UserCharactersError) as dup_exc:
        await actions.add_user_character(user=222, raw_name="Hero", curr_time=t0)
    assert dup_exc.value.code is UserCharactersErrorCode.ALREADY_EXISTS

    assert events == [(222, None), (222, None), (333, None)]


def test_unregistered_server_member_dtos_are_frozen() -> None:
    entry = UnregisteredServerMemberEntry(user_id=101, display_name="Alice")
    snapshot = UnregisteredServerMembersSnapshot(
        server_id=111,
        entries=(entry,),
        role_id=222,
        eligible_member_count=5,
    )
    assert dataclasses.is_dataclass(entry)
    assert dataclasses.is_dataclass(snapshot)
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.display_name = "Bob"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.role_id = 333  # type: ignore[misc]


def _make_noreg_member(
    *,
    user_id: int,
    display_name: str,
    bot: bool = False,
    system: bool = False,
    role_ids: tuple[int, ...] = (),
    use_snowflake_list: bool = True,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.display_name = display_name
    member.name = display_name.lower()
    member.bot = bot
    member.system = system
    if use_snowflake_list:
        raw_roles = discord.utils.SnowflakeList(list(role_ids))
        member._roles = raw_roles
        member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    else:
        member._roles = None
        member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    return member


def _make_role(*, role_id: int, guild_id: int = 111, is_default: bool = False) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.guild = SimpleNamespace(id=guild_id)
    role.is_default = MagicMock(return_value=is_default)
    return role


async def test_load_unregistered_server_members_auth_guild_and_role_validation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    actor = MagicMock(spec=discord.Member, id=999)
    get_ids_mock = AsyncMock(return_value=set())
    monkeypatch.setattr(actions, "get_all_registered_character_user_ids", get_ids_mock)

    # Non-admin raises AdminPermissionError without touching guild members or DB.
    monkeypatch.setattr(actions, "authorize_server_admin", AsyncMock(side_effect=AdminPermissionError()))
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    ctx = GuildContext(guild_id=111, guild=guild)
    with pytest.raises(AdminPermissionError):
        await actions.load_unregistered_server_members(ctx=ctx, actor=actor)
    get_ids_mock.assert_not_awaited()

    # Cross-guild role raises ValueError.
    monkeypatch.setattr(actions, "authorize_server_admin", AsyncMock())
    wrong_guild_role = _make_role(role_id=500, guild_id=999)
    with pytest.raises(ValueError, match="does not match guild_id"):
        await actions.load_unregistered_server_members(ctx=ctx, actor=actor, role=wrong_guild_role)
    get_ids_mock.assert_not_awaited()

    # Unresolvable guild logs warning and returns empty snapshot with 0 DB calls.
    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(return_value=None)
    missing_guild_ctx = GuildContext(guild_id=999, guild=None, bot=bot)
    target_role = _make_role(role_id=555, guild_id=999)
    with caplog.at_level("WARNING", logger="services.user_characters.actions"):
        missing_snap = await actions.load_unregistered_server_members(
            ctx=missing_guild_ctx,
            actor=actor,
            role=target_role,
        )
    assert missing_snap == UnregisteredServerMembersSnapshot(
        server_id=999,
        entries=(),
        role_id=555,
        member_cache_incomplete=True,
    )
    assert "999" in caplog.text
    get_ids_mock.assert_not_awaited()


async def test_load_unregistered_server_members_filtering_chunking_and_sorting(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    actor = MagicMock(spec=discord.Member, id=999)
    monkeypatch.setattr(actions, "authorize_server_admin", AsyncMock())

    alice = _make_noreg_member(user_id=200, display_name="alice", role_ids=(500,))
    alice_dup = _make_noreg_member(user_id=200, display_name="alice", role_ids=(500,))
    bob = _make_noreg_member(user_id=100, display_name="Bob", role_ids=(500,), use_snowflake_list=False)
    cara = _make_noreg_member(user_id=300, display_name="Cara", role_ids=(500,))
    dan = _make_noreg_member(user_id=150, display_name="Alice", role_ids=(600,))
    bot_member = _make_noreg_member(user_id=400, display_name="HelperBot", bot=True, role_ids=(500,))
    sys_member = _make_noreg_member(user_id=401, display_name="Discord", system=True, role_ids=(500,))

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild.chunked = True
    guild.chunk = AsyncMock()
    guild.members = [cara, alice, alice_dup, bob, dan, bot_member, sys_member]
    ctx = GuildContext(guild_id=111, guild=guild)

    get_ids_mock = AsyncMock(return_value={300})
    monkeypatch.setattr(actions, "get_all_registered_character_user_ids", get_ids_mock)

    # Unfiltered: excludes bot/system/duplicates, keeps registered out, sorts case-insensitively with user_id tie-break.
    all_snap = await actions.load_unregistered_server_members(ctx=ctx, actor=actor)
    assert all_snap == UnregisteredServerMembersSnapshot(
        server_id=111,
        entries=(
            UnregisteredServerMemberEntry(user_id=150, display_name="Alice"),
            UnregisteredServerMemberEntry(user_id=200, display_name="alice"),
            UnregisteredServerMemberEntry(user_id=100, display_name="Bob"),
        ),
        role_id=None,
        eligible_member_count=4,
        member_cache_incomplete=False,
    )
    guild.chunk.assert_not_awaited()

    # @everyone (both is_default()=True and role.id == guild_id) normalizes to unfiltered (role_id=None).
    for everyone_role in (
        _make_role(role_id=777, guild_id=111, is_default=True),
        _make_role(role_id=111, guild_id=111, is_default=False),
    ):
        everyone_snap = await actions.load_unregistered_server_members(ctx=ctx, actor=actor, role=everyone_role)
        assert everyone_snap.role_id is None
        assert everyone_snap.eligible_member_count == 4

    # Role filter checks both SnowflakeList `_roles` (alice, cara) and fallback `.roles` (bob).
    role_500 = _make_role(role_id=500, guild_id=111)
    role_snap = await actions.load_unregistered_server_members(ctx=ctx, actor=actor, role=role_500)
    assert role_snap == UnregisteredServerMembersSnapshot(
        server_id=111,
        entries=(
            UnregisteredServerMemberEntry(user_id=200, display_name="alice"),
            UnregisteredServerMemberEntry(user_id=100, display_name="Bob"),
        ),
        role_id=500,
        eligible_member_count=3,
    )

    # All eligible members registered -> returns empty entries with positive eligible_member_count.
    get_ids_mock.return_value = {100, 150, 200, 300}
    registered_snap = await actions.load_unregistered_server_members(ctx=ctx, actor=actor, role=role_500)
    assert registered_snap == UnregisteredServerMembersSnapshot(
        server_id=111,
        entries=(),
        role_id=500,
        eligible_member_count=3,
    )

    # Zero eligible members short-circuits before querying the DB.
    get_ids_mock.reset_mock()
    empty_role = _make_role(role_id=999, guild_id=111)
    empty_snap = await actions.load_unregistered_server_members(ctx=ctx, actor=actor, role=empty_role)
    assert empty_snap == UnregisteredServerMembersSnapshot(
        server_id=111,
        entries=(),
        role_id=999,
        eligible_member_count=0,
    )
    get_ids_mock.assert_not_awaited()

    # Unchunked guild triggers chunk(cache=True) and falls back gracefully on timeout/failure.
    guild.chunked = False
    guild.chunk = AsyncMock(return_value=[])
    get_ids_mock.return_value = {100, 150, 300}
    chunked_snap = await actions.load_unregistered_server_members(ctx=ctx, actor=actor)
    guild.chunk.assert_awaited_once_with(cache=True)
    assert [e.user_id for e in chunked_snap.entries] == [200]
    assert chunked_snap.member_cache_incomplete is False

    for chunk_exc in (TimeoutError("chunk timed out"), RuntimeError("gateway error")):
        caplog.clear()
        guild.chunk = AsyncMock(side_effect=chunk_exc)
        with caplog.at_level("WARNING", logger="services.user_characters.actions"):
            fallback_snap = await actions.load_unregistered_server_members(ctx=ctx, actor=actor)
        assert [e.user_id for e in fallback_snap.entries] == [200]
        assert fallback_snap.member_cache_incomplete is True
        assert "Failed to chunk members for guild 111" in caplog.text

    # Empty cached members after a failed chunk also preserve member_cache_incomplete=True without DB calls.
    caplog.clear()
    get_ids_mock.reset_mock()
    guild.members = []
    guild.chunk = AsyncMock(side_effect=TimeoutError("chunk timed out"))
    with caplog.at_level("WARNING", logger="services.user_characters.actions"):
        empty_fallback_snap = await actions.load_unregistered_server_members(ctx=ctx, actor=actor)
    assert empty_fallback_snap == UnregisteredServerMembersSnapshot(
        server_id=111,
        entries=(),
        role_id=None,
        eligible_member_count=0,
        member_cache_incomplete=True,
    )
    get_ids_mock.assert_not_awaited()


async def test_lookup_server_character_owner_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    not_reg = UserCharactersError.character_not_registered()
    assert not_reg.code is UserCharactersErrorCode.CHARACTER_NOT_REGISTERED
    assert not_reg.context == UserCharactersErrorContext()

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    hero = UserCharacter(id=1, user_id=200, name="Hero", normalized_name="hero", created_at=t0)
    get_by_name_mock = AsyncMock(return_value=hero)
    monkeypatch.setattr(actions, "get_user_character_by_name", get_by_name_mock)

    member = MagicMock(spec=discord.Member)
    member.id = 200
    member.display_name = "Alice"
    member.name = "alice"
    member.bot = False
    member.system = False

    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild.chunked = True
    guild.get_member = MagicMock(return_value=member)
    guild.fetch_member = AsyncMock()
    ctx = GuildContext(guild_id=111, guild=guild)

    # Happy path: case-insensitive lookup returns canonical stored character name and resolved display name.
    result = await actions.lookup_server_character_owner(ctx=ctx, raw_name="  hero  ")
    assert result == CharacterOwnerLookupResult(character=hero, user_id=200, display_name="Alice")
    get_by_name_mock.assert_awaited_once_with(name="hero")
    guild.fetch_member.assert_not_awaited()

    # Missing/whitespace and overlong names raise validation errors without querying DB.
    get_by_name_mock.reset_mock()
    for empty_name in (None, "", "   "):
        with pytest.raises(UserCharactersError) as missing_exc:
            await actions.lookup_server_character_owner(ctx=ctx, raw_name=empty_name)
        assert missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
        assert missing_exc.value.context.action == "who"
    with pytest.raises(UserCharactersError) as long_exc:
        await actions.lookup_server_character_owner(ctx=ctx, raw_name="a" * (USER_CHARACTER_NAME_MAX_LENGTH + 1))
    assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
    get_by_name_mock.assert_not_awaited()

    # Unresolvable guild fails closed without querying DB.
    bot = MagicMock(spec=discord.Client)
    bot.get_guild = MagicMock(return_value=None)
    missing_guild_ctx = GuildContext(guild_id=999, guild=None, bot=bot)
    with pytest.raises(UserCharactersError) as no_guild_exc:
        await actions.lookup_server_character_owner(ctx=missing_guild_ctx, raw_name="hero")
    assert no_guild_exc.value.code is UserCharactersErrorCode.CHARACTER_NOT_REGISTERED
    get_by_name_mock.assert_not_awaited()

    # Character not in DB raises CHARACTER_NOT_REGISTERED.
    get_by_name_mock.return_value = None
    with pytest.raises(UserCharactersError) as absent_exc:
        await actions.lookup_server_character_owner(ctx=ctx, raw_name="Ghost")
    assert absent_exc.value.code is UserCharactersErrorCode.CHARACTER_NOT_REGISTERED

    # Chunked guild cache miss raises CHARACTER_NOT_REGISTERED with no REST call.
    get_by_name_mock.return_value = hero
    guild.get_member = MagicMock(return_value=None)
    with pytest.raises(UserCharactersError) as non_member_exc:
        await actions.lookup_server_character_owner(ctx=ctx, raw_name="hero")
    assert non_member_exc.value.code is UserCharactersErrorCode.CHARACTER_NOT_REGISTERED
    guild.fetch_member.assert_not_awaited()

    # Bot or system member raises CHARACTER_NOT_REGISTERED.
    for flags in ({"bot": True, "system": False}, {"bot": False, "system": True}):
        bot_member = MagicMock(spec=discord.Member)
        bot_member.id = 200
        bot_member.bot = flags["bot"]
        bot_member.system = flags["system"]
        guild.get_member = MagicMock(return_value=bot_member)
        with pytest.raises(UserCharactersError) as bot_exc:
            await actions.lookup_server_character_owner(ctx=ctx, raw_name="hero")
        assert bot_exc.value.code is UserCharactersErrorCode.CHARACTER_NOT_REGISTERED

    # Unchunked guild: REST fetch succeeds for a regular member and rejects a bot member.
    guild.chunked = False
    guild.get_member = MagicMock(return_value=None)
    guild.fetch_member = AsyncMock(return_value=member)
    fetched_result = await actions.lookup_server_character_owner(ctx=ctx, raw_name="hero")
    assert fetched_result == CharacterOwnerLookupResult(character=hero, user_id=200, display_name="Alice")
    guild.fetch_member.assert_awaited_once_with(200)

    fetched_bot = MagicMock(spec=discord.Member)
    fetched_bot.id = 200
    fetched_bot.bot = True
    fetched_bot.system = False
    guild.fetch_member = AsyncMock(return_value=fetched_bot)
    with pytest.raises(UserCharactersError) as unchunked_bot_exc:
        await actions.lookup_server_character_owner(ctx=ctx, raw_name="hero")
    assert unchunked_bot_exc.value.code is UserCharactersErrorCode.CHARACTER_NOT_REGISTERED

    # Unchunked guild: NotFound raises CHARACTER_NOT_REGISTERED; transient HTTPException propagates.
    guild.chunked = False
    guild.get_member = MagicMock(return_value=None)
    not_found_resp = MagicMock(status=404, reason="Not Found")
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(not_found_resp, "Unknown Member"))
    with pytest.raises(UserCharactersError) as unchunked_missing_exc:
        await actions.lookup_server_character_owner(ctx=ctx, raw_name="hero")
    assert unchunked_missing_exc.value.code is UserCharactersErrorCode.CHARACTER_NOT_REGISTERED

    transient_resp = MagicMock(status=503, reason="Service Unavailable")
    guild.fetch_member = AsyncMock(side_effect=discord.HTTPException(transient_resp, "Unavailable"))
    with pytest.raises(discord.HTTPException):
        await actions.lookup_server_character_owner(ctx=ctx, raw_name="hero")
