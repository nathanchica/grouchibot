import dataclasses
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.common.errors import DuplicateRecordError, UserCharacterAlreadyRegisteredError, UserCharacterCapacityError
from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from data.metrics.types import FlushUsageMetricsResult
from data.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH, USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter
from services.classicrank.errors import ClassicRankError
from services.classicrank.types import (
    ClassicRankBatchLookupResult,
    ClassicRankCharacter,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from services.context import GuildContext
from services.errors import EMPTY_ERROR_CONTEXT, CommonErrorCode
from services.user_characters import actions
from services.user_characters.errors import (
    UserCharactersError,
    UserCharactersErrorCode,
    UserCharactersErrorContext,
)
from services.user_characters.types import (
    AddUserCharacterResult,
    CharacterAddLookupStatus,
    PrepareAddUserCharacterResult,
    RemoveUserCharacterResult,
    UserCharactersSnapshot,
)
from utils.metrics import MetricsCollector, set_metrics_collector


def test_user_characters_error_constructors_and_frozen_dtos() -> None:
    guild_err = UserCharactersError.guild_only()
    assert guild_err.code is CommonErrorCode.GUILD_ONLY
    assert guild_err.context is EMPTY_ERROR_CONTEXT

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
    prepare_found = PrepareAddUserCharacterResult(
        character_name="Hero",
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=lookup_res,
    )
    prepare_missing = PrepareAddUserCharacterResult(
        character_name="Ghost",
        lookup_status=CharacterAddLookupStatus.NOT_FOUND,
    )
    for obj, field_name, new_value in (
        (snapshot, "max_characters", 20),
        (add_res, "character", char),
        (remove_res, "character", char),
        (prepare_found, "character_name", "Other"),
        (prepare_missing, "lookup_status", CharacterAddLookupStatus.UNAVAILABLE),
    ):
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)

    with pytest.raises(ValueError, match="lookup_result is required"):
        PrepareAddUserCharacterResult(
            character_name="Hero",
            lookup_status=CharacterAddLookupStatus.FOUND,
            lookup_result=None,
        )
    for non_found_status in (CharacterAddLookupStatus.NOT_FOUND, CharacterAddLookupStatus.UNAVAILABLE):
        with pytest.raises(ValueError, match="lookup_result must be None"):
            PrepareAddUserCharacterResult(
                character_name="Hero",
                lookup_status=non_found_status,
                lookup_result=lookup_res,
            )


def test_validate_character_name_normalizes_and_rejects_invalid() -> None:
    assert actions.validate_character_name(raw_name="Hero", action="add") == "Hero"
    assert actions.validate_character_name(raw_name="  Dark\n\t Knight  ", action="add") == "Dark Knight"
    assert actions.validate_character_name(raw_name="Cafe\u0301", action="add") == "Caf\u00e9"
    assert actions.validate_character_name(raw_name="x" * USER_CHARACTER_NAME_MAX_LENGTH) == (
        "x" * USER_CHARACTER_NAME_MAX_LENGTH
    )

    for bad_missing in (None, 123, "", "   ", "\u200b", "\x00"):
        with pytest.raises(UserCharactersError) as exc_info:
            actions.validate_character_name(raw_name=bad_missing, action="add")
        assert exc_info.value.code is UserCharactersErrorCode.NAME_MISSING
        assert exc_info.value.context.action == "add"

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
    ctx = GuildContext(guild_id=111, now=t0)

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

    # Populated characters with include_classicrank=True pass ctx.now (or explicit now override)
    get_mock.return_value = chars
    snap_ctx = await actions.load_user_characters(user=222, use_cache=False, include_classicrank=True, ctx=ctx)
    assert snap_ctx.classicrank_lookup is batch_res
    lookup_batch_mock.assert_awaited_once_with(names=["grouchi", "Unscanned"], now=t0)

    lookup_batch_mock.reset_mock()
    snap_now = await actions.load_user_characters(
        user=222,
        use_cache=False,
        include_classicrank=True,
        ctx=ctx,
        now=t1,
    )
    assert snap_now.classicrank_lookup is batch_res
    lookup_batch_mock.assert_awaited_once_with(names=["grouchi", "Unscanned"], now=t1)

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

    ctx = GuildContext(guild_id=111, now=t0)
    user_obj = SimpleNamespace(id=222)
    res_ctx = await actions.add_user_character(
        user=user_obj,  # type: ignore[arg-type]
        raw_name="  Dark\t Knight  ",
        ctx=ctx,
    )
    assert res_ctx.character is saved
    create_mock.assert_awaited_once_with(user_id=222, name="Dark Knight", curr_time=t0)

    # Explicit `now` overrides `ctx.now`, and omitting `ctx` records against GLOBAL_METRIC_SERVER_ID
    create_mock.reset_mock()
    res_global = await actions.add_user_character(user=222, raw_name="Bishop", now=t1)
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
    ctx = GuildContext(guild_id=111, now=t0)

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

    # ClassicRank FOUND adopts canonical capitalization when normalized key matches and passes ctx.now / explicit now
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
    assert prep_found.lookup_status is CharacterAddLookupStatus.FOUND
    assert prep_found.lookup_result is found_result
    assert prep_found.character_name == "Asianeu"
    lookup_mock.assert_awaited_once_with(name="asianeu", now=t0)

    # Mismatched ClassicRank name preserves requested name, and explicit `now` overrides `ctx.now`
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
    prep_mismatched = await actions.prepare_add_user_character(user=222, raw_name="asianeu", ctx=ctx, now=t1)
    assert prep_mismatched.lookup_status is CharacterAddLookupStatus.FOUND
    assert prep_mismatched.lookup_result is mismatched_result
    assert prep_mismatched.character_name == "asianeu"
    lookup_mock.assert_awaited_once_with(name="asianeu", now=t1)

    # NOT_FOUND and INVALID_NAME map to NOT_FOUND with lookup_result=None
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
        assert prep_not_found.lookup_status is CharacterAddLookupStatus.NOT_FOUND
        assert prep_not_found.lookup_result is None
        assert prep_not_found.character_name == expected_name

    # RATE_LIMITED, UPSTREAM_UNAVAILABLE, INVALID_RESPONSE map to UNAVAILABLE and emit a warning log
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
        assert prep_unavail.lookup_status is CharacterAddLookupStatus.UNAVAILABLE
        assert prep_unavail.lookup_result is None
        assert prep_unavail.character_name == "Hero"
        assert any(avail_err.code.value in rec.message for rec in caplog.records)

    # AUTH_FAILED maps to UNAVAILABLE without emitting duplicate warning log from user_characters.actions
    caplog.clear()
    lookup_mock.reset_mock()
    lookup_mock.side_effect = ClassicRankError.auth_failed(status_code=401, reason="bad_key")
    with caplog.at_level("WARNING", logger="services.user_characters.actions"):
        prep_auth = await actions.prepare_add_user_character(user=222, raw_name="Hero", ctx=ctx)
    assert prep_auth.lookup_status is CharacterAddLookupStatus.UNAVAILABLE
    assert prep_auth.lookup_result is None
    assert prep_auth.character_name == "Hero"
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

    ctx = GuildContext(guild_id=111, now=t0)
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
async def test_add_and_prepare_reject_bot_or_system_targets(
    monkeypatch: pytest.MonkeyPatch,
    flags: dict[str, bool],
) -> None:
    create_mock = AsyncMock()
    by_name_mock = AsyncMock()
    lookup_mock = AsyncMock()
    monkeypatch.setattr(actions, "create_user_character", create_mock)
    monkeypatch.setattr(actions, "get_user_character_by_name", by_name_mock)
    monkeypatch.setattr(actions, "lookup_classicrank_character", lookup_mock)
    bot_user = SimpleNamespace(id=777, **flags)

    for call in (actions.add_user_character, actions.prepare_add_user_character):
        with pytest.raises(UserCharactersError) as exc:
            await call(user=bot_user, raw_name="Hero")  # type: ignore[arg-type]
        assert exc.value.code is UserCharactersErrorCode.TARGET_BOT
        assert exc.value.context.user_id == "777"

    create_mock.assert_not_awaited()
    by_name_mock.assert_not_awaited()
    lookup_mock.assert_not_awaited()
