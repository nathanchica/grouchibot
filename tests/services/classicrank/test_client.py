import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy

from services.classicrank.client import (
    ClassicRankClient,
    _parse_retry_after_seconds,
    close_classicrank_client,
    get_classicrank_api_key,
    get_classicrank_client,
    get_classicrank_user_agent,
    normalize_classicrank_lookup_name,
    set_classicrank_client,
)
from services.classicrank.constants import (
    CLASSICRANK_BASE_URL,
    CLASSICRANK_BATCH_FIELDS,
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_FREE_BATCH_LIMIT,
    CLASSICRANK_KEYED_BATCH_FIELDS,
    CLASSICRANK_MAX_ERROR_BODY_BYTES,
    CLASSICRANK_MAX_RESPONSE_BYTES,
    CLASSICRANK_PARTNER_BATCH_LIMIT,
    DEFAULT_CLASSICRANK_USER_AGENT,
)
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode


def _make_mock_response(
    *,
    status: int = 200,
    payload: object | None = None,
    raw_body: bytes | None = None,
    chunks: list[bytes] | None = None,
    headers: dict[str, str] | None = None,
    content_length: int | None = None,
) -> MagicMock:
    if chunks is not None:
        body_chunks = chunks
    elif raw_body is not None:
        body_chunks = [raw_body] if raw_body else []
    elif payload is not None:
        body_chunks = [json.dumps(payload).encode("utf-8")]
    else:
        body_chunks = []

    async def iter_chunked(_size: int) -> AsyncIterator[bytes]:
        for chunk in body_chunks:
            yield chunk

    response = MagicMock(spec=aiohttp.ClientResponse)
    response.status = status
    response.headers = CIMultiDictProxy(CIMultiDict(headers or {}))
    response.content_length = content_length
    response.content = MagicMock()
    response.content.iter_chunked = iter_chunked
    return response


def _make_mock_session(*responses: object) -> MagicMock:
    queue = list(responses)
    calls: list[tuple[str, dict[str, str], dict[str, str]]] = []

    def get(url: str, *, params: dict[str, str], headers: dict[str, str]):
        calls.append((url, params, headers))
        next_item = queue.pop(0)
        cm = MagicMock()
        if isinstance(next_item, BaseException):
            cm.__aenter__ = AsyncMock(side_effect=next_item)
        else:
            cm.__aenter__ = AsyncMock(return_value=next_item)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    session = MagicMock(spec=aiohttp.ClientSession)
    session.closed = False
    session.get = MagicMock(side_effect=get)
    session.close = AsyncMock()
    session.recorded_calls = calls
    return session


def _sample_character_dict(
    *,
    name: str = "Asianeu",
    world: str = "windia",
    fame: int = 220,
    level: int = 94,
) -> dict[str, object]:
    return {
        "world": world,
        "name": name,
        "display_name": name,
        "name_cut_off": False,
        "level": level,
        "job": "Hunter",
        "job_tier": 2,
        "job_tier_label": "2nd Job",
        "family": "Bowman",
        "beginner_type": None,
        "fame": fame,
        "overall_rank": 1,
        "job_rank": 1,
        "fame_rank": 295,
        "photo": f"https://classicrank.com/api/avatar/{world}/{name}?v=2026-12-06%2009%3A40%3A03",
        "verified": True,
        "claimed": True,
        "supporter": False,
        "botting": False,
        "first_seen": "2026-10-19T02:05:25Z",
        "last_checked": "2026-12-06T09:39:03Z",
        "level_updated": "2026-12-06T09:09:05Z",
        "profile_url": f"https://classicrank.com/user/{world}/{name}",
    }


def test_normalize_classicrank_lookup_name_valid_and_invalid():
    assert normalize_classicrank_lookup_name(raw_name="  Asianeu  ") == "Asianeu"
    assert normalize_classicrank_lookup_name(raw_name="Cafe\u0301") == "Caf\u00e9"
    assert normalize_classicrank_lookup_name(raw_name="a" * CLASSICRANK_CHARACTER_NAME_MAX_LENGTH) == (
        "a" * CLASSICRANK_CHARACTER_NAME_MAX_LENGTH
    )

    for bad in (
        None,
        123,
        "",
        "   ",
        "two words",
        "line\nbreak",
        "tab\tchar",
        "bad/slash",
        "bad\\slash",
        "bad?query",
        "bad#frag",
        "bad,comma",
        "bad%pct",
        ".",
        "..",
        "ctrl\x00char",
        "zw\u200bchar",
        "a" * (CLASSICRANK_CHARACTER_NAME_MAX_LENGTH + 1),
    ):
        with pytest.raises(ClassicRankError) as exc_info:
            normalize_classicrank_lookup_name(raw_name=bad)
        assert exc_info.value.code is ClassicRankErrorCode.INVALID_NAME


def test_env_config_and_client_constructor_validation(monkeypatch: pytest.MonkeyPatch):
    assert get_classicrank_api_key() is None
    assert get_classicrank_user_agent() == DEFAULT_CLASSICRANK_USER_AGENT

    monkeypatch.setenv("CLASSICRANK_API_KEY", "  cr_test_key  ")
    monkeypatch.setenv("CLASSICRANK_USER_AGENT", "  custom-bot/2.0  ")
    assert get_classicrank_api_key() == "cr_test_key"
    assert get_classicrank_user_agent() == "custom-bot/2.0"

    monkeypatch.setenv("CLASSICRANK_API_KEY", "   ")
    monkeypatch.setenv("CLASSICRANK_USER_AGENT", "   ")
    assert get_classicrank_api_key() is None
    assert get_classicrank_user_agent() == DEFAULT_CLASSICRANK_USER_AGENT

    default_client = ClassicRankClient()
    assert default_client.world == CLASSICRANK_DEFAULT_WORLD
    assert default_client.has_api_key is False
    assert default_client.batch_limit == CLASSICRANK_FREE_BATCH_LIMIT
    assert default_client.is_closed is True

    keyed_client = ClassicRankClient(api_key="  secret-key  ")
    assert keyed_client.has_api_key is True
    assert keyed_client.batch_limit == CLASSICRANK_PARTNER_BATCH_LIMIT

    explicit_override_client = ClassicRankClient(api_key="secret-key", batch_limit=50)
    assert explicit_override_client.batch_limit == 50

    monkeypatch.setenv("CLASSICRANK_API_KEY", "env-key")
    env_keyed_client = ClassicRankClient()
    assert env_keyed_client.has_api_key is True
    assert env_keyed_client.batch_limit == CLASSICRANK_PARTNER_BATCH_LIMIT
    monkeypatch.delenv("CLASSICRANK_API_KEY")

    invalid_kwargs_cases: tuple[dict[str, Any], ...] = (
        {"base_url": "  "},
        {"world": "  "},
        {"timeout_seconds": 0},
        {"timeout_seconds": -1.5},
        {"timeout_seconds": True},
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": float("inf")},
        {"timeout_seconds": "10"},
        {"batch_limit": 0},
        {"batch_limit": -5},
        {"batch_limit": False},
        {"batch_limit": 1.5},
        {"batch_limit": "20"},
        {"batch_chunk_delay_seconds": -0.1},
        {"batch_chunk_delay_seconds": True},
        {"batch_chunk_delay_seconds": float("nan")},
        {"batch_chunk_delay_seconds": float("inf")},
        {"batch_chunk_delay_seconds": "1"},
        {"max_query_bytes": 0},
        {"max_query_bytes": -10},
        {"max_query_bytes": False},
        {"max_query_bytes": 100.5},
    )
    for kwargs in invalid_kwargs_cases:
        with pytest.raises(ValueError):
            ClassicRankClient(**kwargs)


async def test_fetch_character_parses_windia_payload_and_headers():
    payload = {"data": _sample_character_dict(name="Asianeu", fame=-15, level=94)}
    payload["data"]["display_name"] = None
    response = _make_mock_response(status=200, payload=payload)
    session = _make_mock_session(response)
    client = ClassicRankClient(api_key="cr_live_abc", user_agent="grouchibot-test/1.0", session=session)

    char = await client.fetch_character(name="  Caf\u00e9  ")

    assert char.world == "windia"
    assert char.name == "Asianeu"
    assert char.display_name == "Asianeu"
    assert char.level == 94
    assert char.job == "Hunter"
    assert char.job_tier == 2
    assert char.job_tier_label == "2nd Job"
    assert char.family == "Bowman"
    assert char.fame == -15
    assert char.overall_rank == 1
    assert char.job_rank == 1
    assert char.fame_rank == 295
    assert char.photo_url == "https://classicrank.com/api/avatar/windia/Asianeu?v=2026-12-06%2009%3A40%3A03"
    assert char.verified is True
    assert char.last_checked == datetime(2026, 12, 6, 9, 39, 3, tzinfo=UTC)
    assert char.level_updated == datetime(2026, 12, 6, 9, 9, 5, tzinfo=UTC)
    assert char.profile_url == "https://classicrank.com/user/windia/Asianeu"

    assert len(session.recorded_calls) == 1
    url, params, headers = session.recorded_calls[0]
    assert url == f"{CLASSICRANK_BASE_URL}/characters/Caf%C3%A9"
    assert params == {"world": "windia"}
    assert headers == {
        "Accept": "application/json",
        "User-Agent": "grouchibot-test/1.0",
        "Authorization": "Bearer cr_live_abc",
    }

    # Optional fields missing/invalid fall back safely without failing
    minimal_response = _make_mock_response(
        status=200,
        payload={
            "data": {
                "name": "Nooblet",
                "level": 1,
                "fame": 0,
                "job": None,
                "job_tier": True,
                "photo": "javascript:alert(1)",
                "profile_url": "not a url",
                "verified": "yes",
                "last_checked": "not-a-date",
            }
        },
    )
    minimal_session = _make_mock_session(minimal_response)
    free_client = ClassicRankClient(session=minimal_session)
    minimal_char = await free_client.fetch_character(name="Nooblet")
    assert minimal_char.world == "windia"
    assert minimal_char.display_name == "Nooblet"
    assert minimal_char.job is None
    assert minimal_char.job_tier is None
    assert minimal_char.photo_url is None
    assert minimal_char.profile_url is None
    assert minimal_char.verified is None
    assert minimal_char.last_checked is None
    assert "Authorization" not in minimal_session.recorded_calls[0][2]


async def test_fetch_character_maps_http_and_network_errors_without_leaking_key():
    secret = "cr_live_never_leak_this_secret"
    responses = [
        _make_mock_response(status=400, payload={"error": {"status": 400, "message": "Invalid name."}}),
        _make_mock_response(status=404, payload={"error": {"status": 404, "message": "Character not found."}}),
        _make_mock_response(status=429, headers={"Retry-After": "12.5"}),
        _make_mock_response(status=429, headers={"Retry-After": "not-a-number"}),
        _make_mock_response(status=401, payload={"error": {"status": 401, "message": "Bad key"}}),
        _make_mock_response(
            status=403,
            headers={"Content-Type": "application/json"},
            payload={"error": {"status": 403, "message": "Forbidden"}},
        ),
        _make_mock_response(
            status=403,
            headers={"Content-Type": "text/html; charset=UTF-8", "cf-mitigated": "challenge"},
            raw_body=b"<html>Cloudflare</html>",
        ),
        _make_mock_response(status=503, raw_body=b"service unavailable"),
        aiohttp.ClientConnectionError(f"failed with {secret}"),
        TimeoutError("timed out"),
        OSError("socket reset"),
    ]
    session = _make_mock_session(*responses)
    client = ClassicRankClient(api_key=secret, session=session)

    expected = [
        (ClassicRankErrorCode.INVALID_NAME, lambda ctx: ctx.name == "Asianeu"),
        (ClassicRankErrorCode.NOT_FOUND, lambda ctx: ctx.name == "Asianeu" and ctx.world == "windia"),
        (ClassicRankErrorCode.RATE_LIMITED, lambda ctx: ctx.retry_after_seconds == 12.5 and ctx.status_code == 429),
        (ClassicRankErrorCode.RATE_LIMITED, lambda ctx: ctx.retry_after_seconds is None and ctx.status_code == 429),
        (ClassicRankErrorCode.AUTH_FAILED, lambda ctx: ctx.status_code == 401),
        (ClassicRankErrorCode.AUTH_FAILED, lambda ctx: ctx.status_code == 403),
        (
            ClassicRankErrorCode.UPSTREAM_UNAVAILABLE,
            lambda ctx: ctx.status_code == 403 and ctx.reason == "cloudflare_challenge",
        ),
        (ClassicRankErrorCode.UPSTREAM_UNAVAILABLE, lambda ctx: ctx.status_code == 503),
        (ClassicRankErrorCode.UPSTREAM_UNAVAILABLE, lambda ctx: ctx.reason == "ClientConnectionError"),
        (ClassicRankErrorCode.UPSTREAM_UNAVAILABLE, lambda ctx: ctx.reason == "TimeoutError"),
        (ClassicRankErrorCode.UPSTREAM_UNAVAILABLE, lambda ctx: ctx.reason == "OSError"),
    ]

    for expected_code, check_ctx in expected:
        with pytest.raises(ClassicRankError) as exc_info:
            await client.fetch_character(name="Asianeu")
        assert exc_info.value.code is expected_code
        assert check_ctx(exc_info.value.context)
        assert secret not in str(exc_info.value)


def test_parse_retry_after_seconds_supports_http_date():
    curr_time = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    assert _parse_retry_after_seconds(value="Wed, 09 Dec 2026 12:00:45 GMT", curr_time=curr_time) == 45.0
    assert _parse_retry_after_seconds(value="Wed, 09 Dec 2026 11:59:00 GMT", curr_time=curr_time) == 0.0
    assert _parse_retry_after_seconds(value="-5") == 0.0
    assert _parse_retry_after_seconds(value="nan") is None


async def test_fetch_character_rejects_malformed_and_oversized_responses():
    bad_responses = [
        _make_mock_response(status=200, raw_body=b"not json"),
        _make_mock_response(status=200, payload=["unexpected", "list"]),
        _make_mock_response(status=200, payload={"data": "not-a-dict"}),
        _make_mock_response(status=200, payload={"data": {"level": 10, "fame": 0}}),
        _make_mock_response(status=200, payload={"data": {"name": "A", "level": True, "fame": 0}}),
        _make_mock_response(status=200, payload={"data": {"name": "A", "level": -1, "fame": 0}}),
        _make_mock_response(status=200, payload={"data": {"name": "A", "level": 10, "fame": False}}),
        _make_mock_response(status=200, content_length=CLASSICRANK_MAX_RESPONSE_BYTES + 1, raw_body=b"{}"),
        _make_mock_response(
            status=200,
            chunks=[b"x" * (CLASSICRANK_MAX_RESPONSE_BYTES // 2 + 1), b"x" * (CLASSICRANK_MAX_RESPONSE_BYTES // 2 + 1)],
        ),
    ]
    session = _make_mock_session(*bad_responses)
    client = ClassicRankClient(session=session)

    for _ in bad_responses:
        with pytest.raises(ClassicRankError) as exc_info:
            await client.fetch_character(name="Asianeu")
        assert exc_info.value.code is ClassicRankErrorCode.INVALID_RESPONSE


async def test_fetch_characters_deduplicates_chunks_handles_empty_and_chunk_404():
    session = _make_mock_session(
        _make_mock_response(
            status=200,
            payload={
                "data": [_sample_character_dict(name="Alpha", level=50, fame=10)],
                "meta": {"as_of": "2026-12-09T23:40:00Z"},
            },
        ),
        _make_mock_response(
            status=200,
            payload={
                "data": [_sample_character_dict(name="Gamma", level=80, fame=-3)],
                "meta": {"as_of": "2026-12-09T23:49:32Z"},
            },
        ),
    )
    client = ClassicRankClient(batch_limit=2, batch_chunk_delay_seconds=0, session=session)
    assert client.batch_limit == 2

    empty_res = await client.fetch_characters(names=[])
    assert empty_res.characters == ()
    assert empty_res.source_as_of is None
    assert len(session.recorded_calls) == 0

    with pytest.raises(ClassicRankError) as bad_exc:
        await client.fetch_characters(names=["ValidName", "bad name"])
    assert bad_exc.value.code is ClassicRankErrorCode.INVALID_NAME
    assert len(session.recorded_calls) == 0

    batch_res = await client.fetch_characters(
        names=["Alpha", "alpha", "  Beta ", "Gamma"],
    )
    assert [c.name for c in batch_res.characters] == ["Alpha", "Gamma"]
    assert batch_res.characters[1].fame == -3
    assert batch_res.source_as_of == datetime(2026, 12, 9, 23, 49, 32, tzinfo=UTC)

    assert len(session.recorded_calls) == 2
    url0, params0, _ = session.recorded_calls[0]
    url1, params1, _ = session.recorded_calls[1]
    assert url0 == f"{CLASSICRANK_BASE_URL}/characters"
    assert params0 == {
        "names": "Alpha,Beta",
        "world": "windia",
        "fields": ",".join(CLASSICRANK_BATCH_FIELDS),
        "limit": "2",
    }
    assert url1 == f"{CLASSICRANK_BASE_URL}/characters"
    assert params1 == {
        "names": "Gamma",
        "world": "windia",
        "fields": ",".join(CLASSICRANK_BATCH_FIELDS),
        "limit": "1",
    }

    # Chunk 1 succeeds while chunk 2 returns 404 -> chunk 1 results are preserved
    partial_session = _make_mock_session(
        _make_mock_response(
            status=200,
            payload={"data": [_sample_character_dict(name="Alpha", level=50)]},
        ),
        _make_mock_response(status=404, payload={"error": {"status": 404, "message": "Not found"}}),
    )
    partial_client = ClassicRankClient(batch_limit=1, batch_chunk_delay_seconds=0, session=partial_session)
    partial_res = await partial_client.fetch_characters(names=["Alpha", "Ghost"])
    assert [c.name for c in partial_res.characters] == ["Alpha"]


async def test_session_and_singleton_lifecycle():
    ext_session = _make_mock_session()
    ext_client = ClassicRankClient(session=ext_session)
    assert ext_client.is_closed is False
    await ext_client.aclose()
    ext_session.close.assert_not_awaited()

    async with ClassicRankClient() as owned_client:
        owned_client._ensure_session()
        assert owned_client.is_closed is False
    assert owned_client.is_closed is True
    await owned_client.aclose()

    singleton = get_classicrank_client()
    assert get_classicrank_client() is singleton
    singleton._ensure_session()
    assert singleton.is_closed is False
    await close_classicrank_client()
    assert singleton.is_closed is True
    await close_classicrank_client()

    custom = ClassicRankClient(session=ext_session)
    await set_classicrank_client(custom)
    assert get_classicrank_client() is custom
    await close_classicrank_client()
    ext_session.close.assert_not_awaited()

    first_owned = get_classicrank_client()
    first_owned._ensure_session()
    assert first_owned.is_closed is False

    second_owned = ClassicRankClient()
    second_owned._ensure_session()
    await set_classicrank_client(second_owned)
    assert first_owned.is_closed is True
    assert get_classicrank_client() is second_owned
    assert second_owned.is_closed is False

    # Re-setting the same instance must not close its active session.
    await set_classicrank_client(second_owned)
    assert second_owned.is_closed is False

    # Clearing via set_classicrank_client(None) closes the previous owned session.
    await set_classicrank_client(None)
    assert second_owned.is_closed is True


async def test_client_world_batch_type_and_payload_bounds_validation():
    from data.classicrank.constants import CLASSICRANK_TEXT_FIELD_MAX_LENGTH, CLASSICRANK_URL_MAX_LENGTH

    with pytest.raises(ValueError):
        ClassicRankClient(world="bad world!")

    client = ClassicRankClient(session=_make_mock_session())
    with pytest.raises(ValueError):
        await client.fetch_characters(names="Asianeu")

    # Invalid optional fields (non-positive ranks, negative job_tier, overlong text/URLs, invalid world)
    # fall back safely to None / default_world; overlong display_name falls back to name.
    bounded_response = _make_mock_response(
        status=200,
        payload={
            "data": {
                "world": "Bad World!",
                "name": "Hero",
                "display_name": "X" * (CLASSICRANK_CHARACTER_NAME_MAX_LENGTH + 5),
                "level": 50,
                "fame": 10,
                "job": "J" * (CLASSICRANK_TEXT_FIELD_MAX_LENGTH + 1),
                "job_tier": -1,
                "job_tier_label": "L" * (CLASSICRANK_TEXT_FIELD_MAX_LENGTH + 1),
                "family": "F" * (CLASSICRANK_TEXT_FIELD_MAX_LENGTH + 1),
                "overall_rank": 0,
                "job_rank": -5,
                "fame_rank": 0,
                "photo": "https://classicrank.com/" + ("a" * CLASSICRANK_URL_MAX_LENGTH),
                "profile_url": "https://classicrank.com/" + ("b" * CLASSICRANK_URL_MAX_LENGTH),
            }
        },
    )
    bad_name_responses = [
        _make_mock_response(
            status=200,
            payload={"data": {"name": "A" * (CLASSICRANK_CHARACTER_NAME_MAX_LENGTH + 1), "level": 1, "fame": 0}},
        ),
        _make_mock_response(status=200, payload={"data": {"name": "\u200b\u200c", "level": 1, "fame": 0}}),
    ]
    session = _make_mock_session(bounded_response, *bad_name_responses)
    client = ClassicRankClient(session=session)

    parsed = await client.fetch_character(name="Hero")
    assert parsed.world == "windia"
    assert parsed.name == "Hero"
    assert parsed.display_name == "Hero"
    assert parsed.job is None
    assert parsed.job_tier is None
    assert parsed.job_tier_label is None
    assert parsed.family is None
    assert parsed.overall_rank is None
    assert parsed.job_rank is None
    assert parsed.fame_rank is None
    assert parsed.photo_url is None
    assert parsed.profile_url is None

    for _ in bad_name_responses:
        with pytest.raises(ClassicRankError) as exc_info:
            await client.fetch_character(name="Hero")
        assert exc_info.value.code is ClassicRankErrorCode.INVALID_RESPONSE


async def test_fetch_character_and_batch_reject_mismatched_valid_world():
    session = _make_mock_session(
        _make_mock_response(
            status=200,
            payload={"data": _sample_character_dict(name="Asianeu", world="scania")},
        ),
        _make_mock_response(
            status=200,
            payload={"data": _sample_character_dict(name="Asianeu", world="Windia")},
        ),
        _make_mock_response(
            status=200,
            payload={"data": [_sample_character_dict(name="Asianeu", world="scania")]},
        ),
    )
    client = ClassicRankClient(world="windia", session=session)

    with pytest.raises(ClassicRankError) as single_exc:
        await client.fetch_character(name="Asianeu", world="windia")
    assert single_exc.value.code is ClassicRankErrorCode.INVALID_RESPONSE
    assert single_exc.value.context.reason == "world_mismatch"
    assert single_exc.value.context.status_code == 200

    matched = await client.fetch_character(name="Asianeu", world="windia")
    assert matched.world == "windia"

    with pytest.raises(ClassicRankError) as batch_exc:
        await client.fetch_characters(names=["Asianeu"], world="windia")
    assert batch_exc.value.code is ClassicRankErrorCode.INVALID_RESPONSE
    assert batch_exc.value.context.reason == "world_mismatch"
    assert batch_exc.value.context.status_code == 200


async def test_oversized_non_200_error_bodies_do_not_mask_http_status():
    oversized_body = b"x" * (CLASSICRANK_MAX_RESPONSE_BYTES + 100)
    oversized_preview = b"y" * (CLASSICRANK_MAX_ERROR_BODY_BYTES + 100)
    session = _make_mock_session(
        _make_mock_response(
            status=429,
            headers={"Retry-After": "42"},
            content_length=CLASSICRANK_MAX_RESPONSE_BYTES + 100,
            raw_body=oversized_body,
        ),
        _make_mock_response(
            status=401,
            chunks=[oversized_preview],
        ),
        _make_mock_response(
            status=403,
            headers={"Content-Type": "text/html; charset=UTF-8", "cf-mitigated": "challenge"},
            content_length=CLASSICRANK_MAX_RESPONSE_BYTES + 100,
            raw_body=oversized_body,
        ),
        _make_mock_response(
            status=503,
            content_length=CLASSICRANK_MAX_ERROR_BODY_BYTES + 1,
            raw_body=oversized_preview,
        ),
    )
    client = ClassicRankClient(session=session)

    with pytest.raises(ClassicRankError) as err_429:
        await client.fetch_character(name="Asianeu")
    assert err_429.value.code is ClassicRankErrorCode.RATE_LIMITED
    assert err_429.value.context.retry_after_seconds == 42.0

    with pytest.raises(ClassicRankError) as err_401:
        await client.fetch_character(name="Asianeu")
    assert err_401.value.code is ClassicRankErrorCode.AUTH_FAILED
    assert err_401.value.context.status_code == 401

    with pytest.raises(ClassicRankError) as err_403:
        await client.fetch_character(name="Asianeu")
    assert err_403.value.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE
    assert err_403.value.context.reason == "cloudflare_challenge"

    with pytest.raises(ClassicRankError) as err_503:
        await client.fetch_character(name="Asianeu")
    assert err_503.value.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE
    assert err_503.value.context.status_code == 503


async def test_fetch_characters_keyed_guild_parsing_query_cap_and_pacing(monkeypatch: pytest.MonkeyPatch):
    import services.classicrank.client as cr_client_module

    sleep_calls: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(cr_client_module.asyncio, "sleep", _fake_sleep)

    hive = _sample_character_dict(name="Alice", level=90)
    hive["guild"] = {"name": "  Hive  ", "id": 12, "emblem": "https://classicrank.com/emblem.png"}
    no_guild = _sample_character_dict(name="Bob", level=80)
    no_guild["guild"] = None
    blank_guild = _sample_character_dict(name="Cara", level=70)
    blank_guild["guild"] = {"name": "   "}
    bad_guild = _sample_character_dict(name="Dave", level=60)
    bad_guild["guild"] = "not-a-dict"

    session = _make_mock_session(
        _make_mock_response(status=200, payload={"data": [hive, no_guild]}),
        _make_mock_response(status=200, payload={"data": [blank_guild, bad_guild]}),
    )
    # "Alice,Bob" percent-encoded is 11 bytes (5 + 3 + 3), so max_query_bytes=12 forces 2 chunks.
    client = ClassicRankClient(
        api_key="crk_partner_secret",
        batch_limit=300,
        batch_chunk_delay_seconds=1.5,
        max_query_bytes=12,
        session=session,
    )
    res = await client.fetch_characters(names=["Alice", "Bob", "Cara", "Dave"])
    assert [(c.name, c.guild_name) for c in res.characters] == [
        ("Alice", "Hive"),
        ("Bob", None),
        ("Cara", None),
        ("Dave", None),
    ]
    assert len(session.recorded_calls) == 2
    assert session.recorded_calls[0][1]["fields"] == ",".join(CLASSICRANK_KEYED_BATCH_FIELDS)
    assert session.recorded_calls[0][1]["names"] == "Alice,Bob"
    assert session.recorded_calls[1][1]["names"] == "Cara,Dave"
    assert sleep_calls == [1.5]

    # Single name longer than max_query_bytes still forms a single-item chunk safely.
    long_session = _make_mock_session(
        _make_mock_response(status=200, payload={"data": [_sample_character_dict(name="VeryLongCharacterName")]})
    )
    long_client = ClassicRankClient(api_key="crk_partner_secret", max_query_bytes=5, session=long_session)
    long_res = await long_client.fetch_characters(names=["VeryLongCharacterName"])
    assert [c.name for c in long_res.characters] == ["VeryLongCharacterName"]
    assert len(long_session.recorded_calls) == 1


async def test_request_json_alerts_when_read_key_is_ignored(caplog: pytest.LogCaptureFixture):
    import logging

    from utils.alerting import should_alert_log_record

    secret_key = "crk_super_secret_value"
    session = _make_mock_session(
        _make_mock_response(
            status=200,
            headers={"X-Read-Key": "ignored (unknown key)"},
            payload={"data": _sample_character_dict(name="Asianeu")},
        ),
        _make_mock_response(
            status=400,
            headers={"X-Read-Key": "ignored (revoked)"},
            payload={"error": {"status": 400, "message": "names limit is 20"}},
        ),
    )
    client = ClassicRankClient(api_key=secret_key, session=session)

    with caplog.at_level(logging.ERROR, logger="services.classicrank.client"):
        # On 200, still return parsed data while logging an alertable ERROR without leaking the key.
        char = await client.fetch_character(name="Asianeu")
        assert char.name == "Asianeu"

        # On 400 with ignored key, raise AUTH_FAILED carrying the header so callers log once without duplicating.
        with pytest.raises(ClassicRankError) as exc_info:
            await client.fetch_characters(names=["Asianeu"])
        assert exc_info.value.code is ClassicRankErrorCode.AUTH_FAILED
        assert exc_info.value.context.status_code == 400
        assert exc_info.value.context.reason == "read_key_ignored:ignored (revoked):names limit is 20"

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert should_alert_log_record(record=record) is True
    assert secret_key not in record.getMessage()
    assert "X-Read-Key=ignored" in record.getMessage()


def test_split_classicrank_batch_chunks_validation():
    from services.classicrank.client import split_classicrank_batch_chunks

    with pytest.raises(ValueError, match="names"):
        split_classicrank_batch_chunks(names="Alice", batch_limit=2)
    with pytest.raises(ValueError, match="names"):
        split_classicrank_batch_chunks(names=b"Alice", batch_limit=2)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="batch_limit"):
        split_classicrank_batch_chunks(names=["Alice"], batch_limit=0)
    with pytest.raises(ValueError, match="batch_limit"):
        split_classicrank_batch_chunks(names=["Alice"], batch_limit=True)
    with pytest.raises(ValueError, match="max_query_bytes"):
        split_classicrank_batch_chunks(names=["Alice"], batch_limit=2, max_query_bytes=0)
    with pytest.raises(ValueError, match="max_query_bytes"):
        split_classicrank_batch_chunks(names=["Alice"], batch_limit=2, max_query_bytes=False)
    assert split_classicrank_batch_chunks(names=[], batch_limit=2, max_query_bytes=10) == []


def _sample_guild_dict(
    *,
    name: str = "ChaneI",
    world: str = "windia",
    display_name: str | None = "Chanel",
    roster: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "id": 40,
        "world": world,
        "name": name,
        "display_name": display_name,
        "game_guild_id": 1163,
        "emblem": {
            "bg": 1012,
            "bg_color": 7,
            "mark": 4010,
            "mark_color": 7,
            "image": "https://classicrank.com/assets/guildmarks/cache/40.png",
        },
        "guild_masters": ["Leader", "leader", "Second"],
        "claimed": True,
        "verified": True,
        "guild_type": "Casual",
        "capacity": 200,
        "members": 29,
        "active_7d": 21,
        "total_level": 1802,
        "average_level": 62.14,
        "top15_average_level": 78.4,
        "levels_7d": 37,
        "guild_power": {
            "score": 41.27,
            "rank": 415,
            "world_rank": 301,
            "rank_yesterday": 420,
            "parts": {"core": 812.4411, "weekly": 3021.9, "depth": 9.1},
        },
        "url": f"https://classicrank.com/guild/{world}/{name}",
        "updated_at": "2026-12-21T18:04:00Z",
        "roster": roster
        if roster is not None
        else [
            {
                "name": "Lumi",
                "world": world,
                "level": 54,
                "job": "Cleric",
                "role": "Member",
                "guild_master": False,
                "joined_at": "2026-12-01T10:00:00Z",
                "seen_in_game": True,
                "last_seen": "2026-12-21T17:55:10Z",
                "levels_7d": 2,
                "probably_left": True,
            },
            {
                "name": "lumi",
                "world": world,
                "level": 99,
            },
            {
                "name": "Leader",
                "world": world,
                "level": 90,
                "job": "Priest",
                "role": "Master",
                "guild_master": True,
                "probably_left": False,
            },
        ],
    }


def test_normalize_classicrank_guild_lookup_name_valid_and_invalid():
    from data.classicrank.constants import CLASSICRANK_GUILD_NAME_MAX_LENGTH
    from services.classicrank.client import normalize_classicrank_guild_lookup_name

    assert normalize_classicrank_guild_lookup_name(raw_name="  ChaneI  ") == "ChaneI"
    assert normalize_classicrank_guild_lookup_name(raw_name="Dark Knights") == "Dark Knights"
    assert normalize_classicrank_guild_lookup_name(raw_name="Dark  Knights") == "Dark Knights"
    assert normalize_classicrank_guild_lookup_name(raw_name="Cafe\u0301 Guild") == "Caf\u00e9 Guild"
    assert normalize_classicrank_guild_lookup_name(raw_name="G" * CLASSICRANK_GUILD_NAME_MAX_LENGTH) == (
        "G" * CLASSICRANK_GUILD_NAME_MAX_LENGTH
    )

    for bad in (
        None,
        123,
        "",
        "   ",
        "tab\tname",
        "line\nname",
        "nbsp\u00a0name",
        "bad/slash",
        "bad\\slash",
        "bad?query",
        "bad#frag",
        "bad%pct",
        ".",
        "..",
        "ctrl\x00char",
        "zw\u200bchar",
        "zwj\u200dchar",
        "\u0301",
        "G" * (CLASSICRANK_GUILD_NAME_MAX_LENGTH + 1),
    ):
        with pytest.raises(ClassicRankError) as exc_info:
            normalize_classicrank_guild_lookup_name(raw_name=bad)
        assert exc_info.value.code is ClassicRankErrorCode.INVALID_NAME


async def test_fetch_guild_parses_full_payload_dedupes_and_url_encodes():
    payload = {"data": _sample_guild_dict(name="Dark Knights", display_name="DK Banner")}
    session = _make_mock_session(_make_mock_response(status=200, payload=payload))
    client = ClassicRankClient(api_key="crk_guild_secret", user_agent="grouchibot-test/1.0", session=session)

    guild = await client.fetch_guild(name="  Dark Knights  ")
    assert guild.world == "windia"
    assert guild.name == "Dark Knights"
    assert guild.display_name == "DK Banner"
    assert guild.classicrank_id == 40
    assert guild.game_guild_id == 1163
    assert guild.emblem_image_url == "https://classicrank.com/assets/guildmarks/cache/40.png"
    assert guild.guild_masters == ("Leader", "Second")
    assert guild.guild_type == "Casual"
    assert guild.claimed is True
    assert guild.verified is True
    assert guild.capacity == 200
    assert guild.members == 29
    assert guild.active_7d == 21
    assert guild.total_level == 1802
    assert guild.average_level == 62.14
    assert guild.top15_average_level == 78.4
    assert guild.levels_7d == 37
    assert guild.guild_power is not None
    assert guild.guild_power.score == 41.27
    assert guild.guild_power.rank == 415
    assert guild.guild_power.world_rank == 301
    assert guild.guild_power.rank_yesterday == 420
    assert guild.updated_at == datetime(2026, 12, 21, 18, 4, 0, tzinfo=UTC)
    assert [m.name for m in guild.roster] == ["Lumi", "Leader"]
    assert guild.roster[0].probably_left is True
    assert guild.roster[0].level == 54
    assert guild.roster[0].seen_in_game is True
    assert guild.roster[0].joined_at == datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    assert guild.roster[1].guild_master is True

    url, params, headers = session.recorded_calls[0]
    assert url == f"{CLASSICRANK_BASE_URL}/guilds/windia/Dark%20Knights"
    assert params == {}
    assert headers["Authorization"] == "Bearer crk_guild_secret"

    # Missing members field defaults to len(roster), empty rosters and overflowing numeric ints degrade cleanly.
    minimal_data = _sample_guild_dict(name="Solo")
    minimal_data.pop("members")
    minimal_data["guild_power"] = {"score": -1, "rank": 0}
    minimal_data["display_name"] = None
    empty_data = _sample_guild_dict(name="EmptyGuild", roster=[])
    empty_data["average_level"] = 10**400
    empty_data["guild_power"] = {"score": 10**400}
    minimal_session = _make_mock_session(
        _make_mock_response(status=200, payload={"data": minimal_data}),
        _make_mock_response(status=200, payload={"data": empty_data}),
    )
    minimal_client = ClassicRankClient(api_key="crk_guild_secret", session=minimal_session)
    minimal_guild = await minimal_client.fetch_guild(name="Solo")
    assert minimal_guild.members == 2
    assert minimal_guild.guild_power is None
    assert minimal_guild.display_name is None

    empty_guild = await minimal_client.fetch_guild(name="EmptyGuild")
    assert empty_guild.roster == ()
    assert empty_guild.average_level is None
    assert empty_guild.guild_power is None


async def test_fetch_guild_errors_and_malformed_payloads():
    secret = "crk_secret_do_not_leak"
    responses = [
        _make_mock_response(status=404, payload={"error": {"status": 404, "message": "Guild not found."}}),
        _make_mock_response(status=400, headers={"X-Read-Key": "ignored (revoked)"}),
        _make_mock_response(status=401, payload={"error": {"status": 401, "message": "Unauthorized"}}),
        _make_mock_response(status=403, headers={"Content-Type": "application/json"}),
        _make_mock_response(
            status=403,
            headers={"Content-Type": "text/html", "cf-mitigated": "challenge"},
            raw_body=b"<html>challenge</html>",
        ),
        _make_mock_response(status=429, headers={"Retry-After": "9"}),
        _make_mock_response(status=502, raw_body=b"bad gateway"),
        _make_mock_response(status=200, payload={"data": "not-a-dict"}),
        _make_mock_response(status=200, payload={"data": {"name": "NoRoster"}}),
        _make_mock_response(status=200, payload={"data": _sample_guild_dict(name="Bad/Name")}),
        _make_mock_response(status=200, payload={"data": _sample_guild_dict(world="zenith")}),
        _make_mock_response(
            status=200,
            payload={"data": _sample_guild_dict(roster=[{"name": "BadWorld", "world": "zenith"}])},
        ),
        _make_mock_response(
            status=200,
            payload={"data": _sample_guild_dict(roster=[{}])},
        ),
        _make_mock_response(
            status=200,
            payload={"data": _sample_guild_dict(roster=[{"name": "A" * 26, "world": "windia"}])},
        ),
        _make_mock_response(
            status=200,
            payload={"data": {**_sample_guild_dict(), "members": True}},
        ),
        _make_mock_response(
            status=200,
            payload={"data": _sample_guild_dict(roster=["not-a-dict"])},  # type: ignore[list-item]
        ),
    ]
    session = _make_mock_session(*responses)
    client = ClassicRankClient(api_key=secret, session=session)

    expected_codes = [
        ClassicRankErrorCode.NOT_FOUND,
        ClassicRankErrorCode.AUTH_FAILED,
        ClassicRankErrorCode.AUTH_FAILED,
        ClassicRankErrorCode.AUTH_FAILED,
        ClassicRankErrorCode.UPSTREAM_UNAVAILABLE,
        ClassicRankErrorCode.RATE_LIMITED,
        ClassicRankErrorCode.UPSTREAM_UNAVAILABLE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
    ]
    for expected_code in expected_codes:
        with pytest.raises(ClassicRankError) as exc_info:
            await client.fetch_guild(name="ChaneI", world="windia")
        assert exc_info.value.code is expected_code
        assert secret not in str(exc_info.value)


async def test_fetch_guild_preserves_ignored_read_key_and_validates_pre_request(
    caplog: pytest.LogCaptureFixture,
):
    import logging

    from data.classicrank.constants import CLASSICRANK_GUILD_NAME_MAX_LENGTH

    secret = "crk_secret_ignored_key"
    session = _make_mock_session(
        _make_mock_response(
            status=401,
            headers={"X-Read-Key": "ignored (revoked)"},
            payload={"error": {"status": 401, "message": "Read key required."}},
        ),
        _make_mock_response(
            status=403,
            headers={"Content-Type": "application/json", "X-Read-Key": "ignored (disabled)"},
            payload={"error": {"status": 403, "message": "Forbidden"}},
        ),
        _make_mock_response(
            status=503,
            headers={"X-Read-Key": "ignored (unknown key)"},
            payload={"error": {"status": 503, "message": "Keyless paused"}},
        ),
        _make_mock_response(
            status=503,
            payload={"error": {"status": 503, "message": "Transient outage"}},
        ),
    )
    client = ClassicRankClient(api_key=secret, session=session)

    # Pre-request invalid guild name and world fail without issuing any HTTP call.
    with pytest.raises(ClassicRankError) as bad_name_exc:
        await client.fetch_guild(name="Bad/Guild")
    assert bad_name_exc.value.code is ClassicRankErrorCode.INVALID_NAME
    with pytest.raises(ClassicRankError) as bad_search_exc:
        await client.search_guild_matches(name="Bad/Guild")
    assert bad_search_exc.value.code is ClassicRankErrorCode.INVALID_NAME
    with pytest.raises(ValueError):
        await client.fetch_guild(name="ChaneI", world="Bad World!")
    with pytest.raises(ValueError):
        await client.search_guild_matches(name="ChaneI", world="Bad World!")
    assert session.recorded_calls == []

    # 401, 403, and 503 with X-Read-Key: ignored all raise AUTH_FAILED with the header intact and no duplicate logs.
    with caplog.at_level(logging.ERROR, logger="services.classicrank.client"):
        for expected_status, expected_reason in (
            (401, "read_key_ignored:ignored (revoked):Read key required."),
            (403, "read_key_ignored:ignored (disabled):Forbidden"),
            (503, "read_key_ignored:ignored (unknown key):Keyless paused"),
        ):
            with pytest.raises(ClassicRankError) as exc_info:
                await client.fetch_guild(name="ChaneI", world="windia")
            assert exc_info.value.code is ClassicRankErrorCode.AUTH_FAILED
            assert exc_info.value.context.status_code == expected_status
            assert exc_info.value.context.reason == expected_reason
            assert secret not in str(exc_info.value)

        # Plain 503 without ignored key remains a transient UPSTREAM_UNAVAILABLE error.
        with pytest.raises(ClassicRankError) as transient_exc:
            await client.fetch_guild(name="ChaneI", world="windia")
        assert transient_exc.value.code is ClassicRankErrorCode.UPSTREAM_UNAVAILABLE
        assert transient_exc.value.is_transient is True
    assert caplog.records == []

    # Optional null or malformed guild metadata degrades cleanly to None / empty tuple.
    degraded_session = _make_mock_session(
        _make_mock_response(
            status=200,
            payload={
                "data": {
                    "world": "windia",
                    "name": "Degraded",
                    "display_name": "D" * (CLASSICRANK_GUILD_NAME_MAX_LENGTH + 1),
                    "emblem": {"image": "javascript:alert(1)"},
                    "guild_masters": None,
                    "guild_power": None,
                    "url": "not a url",
                    "members": 0,
                    "roster": [],
                }
            },
        ),
        _make_mock_response(
            status=200,
            payload={
                "data": {
                    "world": "windia",
                    "name": "NoEmblem",
                    "emblem": None,
                    "guild_masters": ["Good", "bad\x00gm", "\u200b", "X" * 26, "good", 123],
                    "members": 0,
                    "roster": [],
                }
            },
        ),
    )
    degraded_client = ClassicRankClient(api_key=secret, session=degraded_session)
    degraded = await degraded_client.fetch_guild(name="Degraded")
    assert degraded.display_name is None
    assert degraded.emblem_image_url is None
    assert degraded.guild_masters == ()
    assert degraded.guild_power is None
    assert degraded.url is None

    no_emblem = await degraded_client.fetch_guild(name="NoEmblem")
    assert no_emblem.emblem_image_url is None
    assert no_emblem.guild_masters == ("Good", "badgm")


async def test_search_guild_matches_close_matches_cap_and_errors(monkeypatch: pytest.MonkeyPatch):
    import services.classicrank.client as cr_client_module

    sleep_calls: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(cr_client_module.asyncio, "sleep", _fake_sleep)

    session = _make_mock_session(
        _make_mock_response(
            status=200,
            payload={
                "data": [
                    {
                        "id": 40,
                        "world": "windia",
                        "name": "ChaneI",
                        "members": 29,
                        "url": "https://classicrank.com/guild/windia/ChaneI",
                    },
                    {
                        "id": 40,
                        "world": "windia",
                        "name": "chanei",
                        "members": 29,
                    },
                ],
                "meta": {
                    "close_matches": [
                        "Chanel",
                        "Bad/Match",
                        {"name": "Chane1"},
                        "chanel",
                        "Channel",
                        "ChaneII",
                        "ChaneIII",
                        "IgnoredSeventh",
                    ]
                },
            },
        ),
        _make_mock_response(status=200, payload={"data": [], "meta": {"close_matches": ["ChaneI"]}}),
        _make_mock_response(status=200, payload={"data": [{"world": "windia", "name": "Bad/Name"}]}),
        _make_mock_response(status=200, payload={"data": "bad"}),
        _make_mock_response(status=404, payload={"error": {"status": 404, "message": "Not found"}}),
        _make_mock_response(status=429, headers={"Retry-After": "3"}),
    )
    client = ClassicRankClient(api_key="crk_key", batch_chunk_delay_seconds=1.25, session=session)

    res = await client.search_guild_matches(name="  Chanel  ")
    assert res.world == "windia"
    assert res.query == "Chanel"
    assert [m.name for m in res.matches] == ["ChaneI"]
    assert res.close_matches == ("Chanel", "Chane1", "Channel", "ChaneII", "ChaneIII")

    url, params, _ = session.recorded_calls[0]
    assert url == f"{CLASSICRANK_BASE_URL}/guilds"
    assert params == {"name": "Chanel", "world": "windia"}

    empty_res = await client.search_guild_matches(name="Missing")
    assert empty_res.matches == ()
    assert empty_res.close_matches == ("ChaneI",)

    for expected_code in (
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.INVALID_RESPONSE,
        ClassicRankErrorCode.NOT_FOUND,
        ClassicRankErrorCode.RATE_LIMITED,
    ):
        with pytest.raises(ClassicRankError) as exc_info:
            await client.search_guild_matches(name="Missing")
        assert exc_info.value.code is expected_code

    await client.sleep_read_pace()
    assert sleep_calls == [1.25]
