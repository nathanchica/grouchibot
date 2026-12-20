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
    CLASSICRANK_MAX_ERROR_BODY_BYTES,
    CLASSICRANK_MAX_RESPONSE_BYTES,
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
    assert default_client.is_closed is True

    keyed_client = ClassicRankClient(api_key="  secret-key  ")
    assert keyed_client.has_api_key is True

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
    client = ClassicRankClient(batch_limit=2, session=session)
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
    partial_client = ClassicRankClient(batch_limit=1, session=partial_session)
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
