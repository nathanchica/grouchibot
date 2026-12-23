import asyncio
import json
import logging
import math
import os
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Final
from urllib.parse import quote

import aiohttp

from data.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
    CLASSICRANK_TEXT_FIELD_MAX_LENGTH,
    CLASSICRANK_URL_MAX_LENGTH,
)
from data.classicrank.types import (
    ClassicRankGuild,
    ClassicRankGuildPower,
    ClassicRankGuildRosterMember,
)
from data.classicrank.validators import (
    ClassicRankGuildPathNameError,
    normalize_bounded_classicrank_guild_name,
    normalize_bounded_classicrank_name,
    normalize_classicrank_character_name_key,
    normalize_classicrank_guild_name_key,
    normalize_classicrank_guild_path_name,
    normalize_classicrank_text,
    normalize_classicrank_world,
)
from data.common.validators import (
    normalize_http_url,
    validate_non_negative_float,
    validate_positive_float,
)
from services.classicrank.constants import (
    CLASSICRANK_API_KEY_ENV_VAR,
    CLASSICRANK_BASE_URL,
    CLASSICRANK_BATCH_CHUNK_DELAY_SECONDS,
    CLASSICRANK_BATCH_FIELDS,
    CLASSICRANK_BATCH_QUERY_MAX_BYTES,
    CLASSICRANK_DEFAULT_TIMEOUT_SECONDS,
    CLASSICRANK_DEFAULT_WORLD,
    CLASSICRANK_FREE_BATCH_LIMIT,
    CLASSICRANK_GUILD_CLOSE_MATCHES_MAX,
    CLASSICRANK_KEYED_BATCH_FIELDS,
    CLASSICRANK_MAX_ERROR_BODY_BYTES,
    CLASSICRANK_MAX_RESPONSE_BYTES,
    CLASSICRANK_PARTNER_BATCH_LIMIT,
    CLASSICRANK_RESPONSE_CHUNK_SIZE,
    CLASSICRANK_USER_AGENT_ENV_VAR,
    DEFAULT_CLASSICRANK_USER_AGENT,
)
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.types import (
    ClassicRankApiBatch,
    ClassicRankCharacter,
    ClassicRankGuildSearchMatch,
    ClassicRankGuildSearchResult,
)
from utils.constants import MAX_BIGINT, MIN_BIGINT
from utils.validation import is_strict_int

_UNSAFE_UNICODE_CATEGORIES: Final[frozenset[str]] = frozenset({"Cc", "Cf", "Cs"})
_FORBIDDEN_NAME_CHARS: Final[frozenset[str]] = frozenset({"/", "\\", "?", "#", ",", "%"})

logger = logging.getLogger(__name__)

_default_classicrank_client: "ClassicRankClient | None" = None


def get_classicrank_api_key(api_key: str | None = None) -> str | None:
    """Returns the configured ClassicRank API key or `None` for unauthenticated free-tier access."""
    raw = api_key if api_key is not None else os.getenv(CLASSICRANK_API_KEY_ENV_VAR)
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def get_classicrank_user_agent(user_agent: str | None = None) -> str:
    """Returns the descriptive User-Agent header sent to the ClassicRank API."""
    raw = user_agent if user_agent is not None else os.getenv(CLASSICRANK_USER_AGENT_ENV_VAR)
    if raw is None:
        return DEFAULT_CLASSICRANK_USER_AGENT
    stripped = raw.strip()
    return stripped or DEFAULT_CLASSICRANK_USER_AGENT


def normalize_classicrank_lookup_name(*, raw_name: object) -> str:
    """Validates and NFC-normalizes a character name for ClassicRank lookups."""
    if not isinstance(raw_name, str):
        raise ClassicRankError.invalid_name(reason="not_a_string")

    stripped = raw_name.strip()
    if not stripped:
        raise ClassicRankError.invalid_name(reason="empty")

    if any(unicodedata.category(ch) in _UNSAFE_UNICODE_CATEGORIES for ch in stripped):
        raise ClassicRankError.invalid_name(reason="unsafe_chars")

    if any(ch.isspace() for ch in stripped):
        raise ClassicRankError.invalid_name(name=stripped, reason="whitespace")

    if any(ch in _FORBIDDEN_NAME_CHARS for ch in stripped) or stripped in {".", ".."}:
        raise ClassicRankError.invalid_name(name=stripped, reason="invalid_chars")

    normalized = unicodedata.normalize("NFC", stripped)
    if len(normalized) > CLASSICRANK_CHARACTER_NAME_MAX_LENGTH:
        raise ClassicRankError.invalid_name(name=normalized, reason="too_long")

    return normalized


def normalize_classicrank_guild_lookup_name(*, raw_name: object) -> str:
    """Validates and NFC-normalizes a guild name for ClassicRank path and search lookups."""
    try:
        return normalize_classicrank_guild_path_name(raw_name=raw_name)
    except ClassicRankGuildPathNameError as err:
        raise ClassicRankError.invalid_name(name=err.name, reason=err.reason) from err


def _parse_retry_after_seconds(*, value: str | None, curr_time: datetime | None = None) -> float | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        seconds = None

    if seconds is not None:
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)

    try:
        target = parsedate_to_datetime(stripped)
    except (TypeError, ValueError, IndexError):
        return None
    target = target.replace(tzinfo=UTC) if target.tzinfo is None else target.astimezone(UTC)
    reference = curr_time.astimezone(UTC) if curr_time is not None else datetime.now(UTC)
    return max(0.0, (target - reference).total_seconds())


def _parse_iso_utc_datetime(*, value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    candidate = f"{stripped[:-1]}+00:00" if stripped.endswith("Z") else stripped
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_http_url(*, value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return normalize_http_url(url=value, max_length=CLASSICRANK_URL_MAX_LENGTH)


def _parse_optional_str(*, value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _parse_optional_text(*, value: object, max_length: int = CLASSICRANK_TEXT_FIELD_MAX_LENGTH) -> str | None:
    if not isinstance(value, str):
        return None
    return normalize_classicrank_text(text=value, max_length=max_length)


def _parse_valid_character_name(*, value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return normalize_bounded_classicrank_name(name=value)


def _parse_optional_int(
    *,
    value: object,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if min_value is not None and value < min_value:
        return None
    if max_value is not None and value > max_value:
        return None
    return value


def _parse_required_int(
    *,
    value: object,
    field_name: str,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ClassicRankError.invalid_response(reason=f"invalid_{field_name}", status_code=200)
    if min_value is not None and value < min_value:
        raise ClassicRankError.invalid_response(reason=f"invalid_{field_name}", status_code=200)
    if max_value is not None and value > max_value:
        raise ClassicRankError.invalid_response(reason=f"invalid_{field_name}", status_code=200)
    return value


def _parse_guild_name(*, value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    return _parse_optional_text(value=value.get("name"))


def _parse_optional_non_negative_float(*, value: object) -> float | None:
    try:
        return validate_non_negative_float(value=value, name="value")
    except ValueError:
        return None


def _resolve_payload_world(*, payload: dict[str, object], default_world: str) -> str:
    expected_world = normalize_classicrank_world(world=default_world)
    raw_world = _parse_optional_str(value=payload.get("world"))
    if raw_world is None:
        return expected_world
    try:
        world = normalize_classicrank_world(world=raw_world)
    except ValueError:
        return expected_world
    if world != expected_world:
        raise ClassicRankError.invalid_response(reason="world_mismatch", status_code=200)
    return world


def _parse_guild_power(*, value: object) -> ClassicRankGuildPower | None:
    if not isinstance(value, dict):
        return None
    score = _parse_optional_non_negative_float(value=value.get("score"))
    rank = _parse_optional_int(value=value.get("rank"), min_value=1, max_value=MAX_BIGINT)
    world_rank = _parse_optional_int(value=value.get("world_rank"), min_value=1, max_value=MAX_BIGINT)
    rank_yesterday = _parse_optional_int(value=value.get("rank_yesterday"), min_value=1, max_value=MAX_BIGINT)
    if score is None and rank is None and world_rank is None and rank_yesterday is None:
        return None
    return ClassicRankGuildPower(
        score=score,
        rank=rank,
        world_rank=world_rank,
        rank_yesterday=rank_yesterday,
    )


def _parse_guild_roster_member_payload(*, payload: object, default_world: str) -> ClassicRankGuildRosterMember:
    if not isinstance(payload, dict):
        raise ClassicRankError.invalid_response(reason="invalid_roster_member_payload", status_code=200)

    raw_name = _parse_optional_str(value=payload.get("name"))
    if raw_name is None:
        raise ClassicRankError.invalid_response(reason="missing_roster_member_name", status_code=200)
    name = _parse_valid_character_name(value=raw_name)
    if name is None:
        raise ClassicRankError.invalid_response(reason="invalid_roster_member_name", status_code=200)

    world = _resolve_payload_world(payload=payload, default_world=default_world)
    raw_guild_master = payload.get("guild_master")
    raw_seen_in_game = payload.get("seen_in_game")
    raw_probably_left = payload.get("probably_left")

    return ClassicRankGuildRosterMember(
        name=name,
        world=world,
        level=_parse_optional_int(value=payload.get("level"), min_value=0, max_value=MAX_BIGINT),
        job=_parse_optional_text(value=payload.get("job")),
        role=_parse_optional_text(value=payload.get("role")),
        guild_master=raw_guild_master if isinstance(raw_guild_master, bool) else False,
        joined_at=_parse_iso_utc_datetime(value=payload.get("joined_at")),
        seen_in_game=raw_seen_in_game if isinstance(raw_seen_in_game, bool) else None,
        last_seen=_parse_iso_utc_datetime(value=payload.get("last_seen")),
        levels_7d=_parse_optional_int(value=payload.get("levels_7d"), min_value=0, max_value=MAX_BIGINT),
        probably_left=raw_probably_left if isinstance(raw_probably_left, bool) else False,
    )


def _parse_canonical_guild_name(*, value: object) -> str:
    raw_name = _parse_optional_str(value=value)
    if raw_name is None:
        raise ClassicRankError.invalid_response(reason="missing_name", status_code=200)
    # Apply the same lookup validation so stored canonical names remain valid for future URL-path fetches.
    try:
        return normalize_classicrank_guild_lookup_name(raw_name=raw_name)
    except ClassicRankError as err:
        raise ClassicRankError.invalid_response(reason="invalid_name", status_code=200) from err


def _parse_guild_payload(*, payload: object, default_world: str) -> ClassicRankGuild:
    if not isinstance(payload, dict):
        raise ClassicRankError.invalid_response(reason="invalid_guild_payload", status_code=200)

    name = _parse_canonical_guild_name(value=payload.get("name"))

    world = _resolve_payload_world(payload=payload, default_world=default_world)

    raw_roster = payload.get("roster")
    if not isinstance(raw_roster, list):
        raise ClassicRankError.invalid_response(reason="invalid_roster_list", status_code=200)

    # Deduplicate roster entries case-insensitively (NFC), keeping the first entry per character.
    roster: list[ClassicRankGuildRosterMember] = []
    seen_roster_keys: set[str] = set()
    for item in raw_roster:
        member = _parse_guild_roster_member_payload(payload=item, default_world=world)
        if member.normalized_name in seen_roster_keys:
            continue
        seen_roster_keys.add(member.normalized_name)
        roster.append(member)

    raw_members = payload.get("members")
    if raw_members is None:
        members = len(roster)
    else:
        members = _parse_required_int(
            value=raw_members,
            field_name="members",
            min_value=0,
            max_value=MAX_BIGINT,
        )

    raw_display_name = _parse_optional_str(value=payload.get("display_name"))
    display_name = (
        normalize_bounded_classicrank_guild_name(name=raw_display_name) if raw_display_name is not None else None
    )

    emblem_obj = payload.get("emblem")
    emblem_image_url = _parse_http_url(value=emblem_obj.get("image")) if isinstance(emblem_obj, dict) else None

    guild_masters: list[str] = []
    seen_gm_keys: set[str] = set()
    raw_gms = payload.get("guild_masters")
    if isinstance(raw_gms, list):
        for gm_item in raw_gms:
            gm_name = _parse_valid_character_name(value=gm_item)
            if gm_name is None:
                continue
            gm_key = normalize_classicrank_character_name_key(name=gm_name)
            if gm_key in seen_gm_keys:
                continue
            seen_gm_keys.add(gm_key)
            guild_masters.append(gm_name)

    raw_claimed = payload.get("claimed")
    raw_verified = payload.get("verified")

    return ClassicRankGuild(
        world=world,
        name=name,
        members=members,
        display_name=display_name,
        classicrank_id=_parse_optional_int(value=payload.get("id"), min_value=1, max_value=MAX_BIGINT),
        game_guild_id=_parse_optional_int(value=payload.get("game_guild_id"), min_value=1, max_value=MAX_BIGINT),
        emblem_image_url=emblem_image_url,
        guild_masters=tuple(guild_masters),
        guild_type=_parse_optional_text(value=payload.get("guild_type")),
        claimed=raw_claimed if isinstance(raw_claimed, bool) else None,
        verified=raw_verified if isinstance(raw_verified, bool) else None,
        capacity=_parse_optional_int(value=payload.get("capacity"), min_value=0, max_value=MAX_BIGINT),
        active_7d=_parse_optional_int(value=payload.get("active_7d"), min_value=0, max_value=MAX_BIGINT),
        total_level=_parse_optional_int(value=payload.get("total_level"), min_value=0, max_value=MAX_BIGINT),
        average_level=_parse_optional_non_negative_float(value=payload.get("average_level")),
        top15_average_level=_parse_optional_non_negative_float(value=payload.get("top15_average_level")),
        levels_7d=_parse_optional_int(value=payload.get("levels_7d"), min_value=0, max_value=MAX_BIGINT),
        guild_power=_parse_guild_power(value=payload.get("guild_power")),
        url=_parse_http_url(value=payload.get("url")),
        updated_at=_parse_iso_utc_datetime(value=payload.get("updated_at")),
        roster=tuple(roster),
    )


def _parse_guild_search_match_payload(*, payload: object, default_world: str) -> ClassicRankGuildSearchMatch:
    if not isinstance(payload, dict):
        raise ClassicRankError.invalid_response(reason="invalid_guild_search_match", status_code=200)

    name = _parse_canonical_guild_name(value=payload.get("name"))

    world = _resolve_payload_world(payload=payload, default_world=default_world)
    return ClassicRankGuildSearchMatch(
        world=world,
        name=name,
        classicrank_id=_parse_optional_int(value=payload.get("id"), min_value=1, max_value=MAX_BIGINT),
        members=_parse_optional_int(value=payload.get("members"), min_value=0, max_value=MAX_BIGINT),
        url=_parse_http_url(value=payload.get("url")),
    )


def _parse_close_matches(*, meta: object) -> tuple[str, ...]:
    if not isinstance(meta, dict):
        return ()
    raw_close = meta.get("close_matches")
    if not isinstance(raw_close, list):
        return ()

    suggestions: list[str] = []
    seen_keys: set[str] = set()
    for item in raw_close:
        # Support both plain string entries and dict entries containing a "name" field.
        candidate = item.get("name") if isinstance(item, dict) else item
        if not isinstance(candidate, str):
            continue
        try:
            cleaned = normalize_classicrank_guild_lookup_name(raw_name=candidate)
        except ClassicRankError:
            continue
        key = normalize_classicrank_guild_name_key(name=cleaned)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        suggestions.append(cleaned)
        if len(suggestions) >= CLASSICRANK_GUILD_CLOSE_MATCHES_MAX:
            break
    return tuple(suggestions)


def _parse_character_payload(*, payload: object, default_world: str) -> ClassicRankCharacter:
    if not isinstance(payload, dict):
        raise ClassicRankError.invalid_response(reason="invalid_character_payload", status_code=200)

    raw_name = _parse_optional_str(value=payload.get("name"))
    if raw_name is None:
        raise ClassicRankError.invalid_response(reason="missing_name", status_code=200)
    name = _parse_valid_character_name(value=raw_name)
    if name is None:
        raise ClassicRankError.invalid_response(reason="invalid_name", status_code=200)

    world = _resolve_payload_world(payload=payload, default_world=default_world)

    display_name = _parse_valid_character_name(value=payload.get("display_name")) or name
    level = _parse_required_int(
        value=payload.get("level"),
        field_name="level",
        min_value=0,
        max_value=MAX_BIGINT,
    )
    fame = _parse_required_int(
        value=payload.get("fame"),
        field_name="fame",
        min_value=MIN_BIGINT,
        max_value=MAX_BIGINT,
    )
    raw_verified = payload.get("verified")
    verified = raw_verified if isinstance(raw_verified, bool) else None

    return ClassicRankCharacter(
        world=world,
        name=name,
        display_name=display_name,
        level=level,
        job=_parse_optional_text(value=payload.get("job")),
        job_tier=_parse_optional_int(value=payload.get("job_tier"), min_value=0, max_value=MAX_BIGINT),
        job_tier_label=_parse_optional_text(value=payload.get("job_tier_label")),
        family=_parse_optional_text(value=payload.get("family")),
        fame=fame,
        overall_rank=_parse_optional_int(value=payload.get("overall_rank"), min_value=1, max_value=MAX_BIGINT),
        job_rank=_parse_optional_int(value=payload.get("job_rank"), min_value=1, max_value=MAX_BIGINT),
        fame_rank=_parse_optional_int(value=payload.get("fame_rank"), min_value=1, max_value=MAX_BIGINT),
        photo_url=_parse_http_url(value=payload.get("photo")),
        verified=verified,
        last_checked=_parse_iso_utc_datetime(value=payload.get("last_checked")),
        level_updated=_parse_iso_utc_datetime(value=payload.get("level_updated")),
        profile_url=_parse_http_url(value=payload.get("profile_url")),
        guild_name=_parse_guild_name(value=payload.get("guild")),
    )


def split_classicrank_batch_chunks(
    *,
    names: Sequence[str],
    batch_limit: int,
    max_query_bytes: int = CLASSICRANK_BATCH_QUERY_MAX_BYTES,
) -> list[list[str]]:
    """Splits character names into chunks bounded by both name count and percent-encoded query byte length."""
    if isinstance(names, str | bytes):
        raise ValueError("names must be a sequence of character names")
    if not is_strict_int(batch_limit) or batch_limit <= 0:
        raise ValueError("batch_limit must be a positive integer")
    if not is_strict_int(max_query_bytes) or max_query_bytes <= 0:
        raise ValueError("max_query_bytes must be a positive integer")

    chunks: list[list[str]] = []
    current_chunk: list[str] = []
    current_bytes = 0
    separator_bytes = 3  # UTF-8 length of URL-encoded comma ("%2C").

    for name in names:
        encoded_len = len(quote(name, safe="").encode("ascii"))
        projected_bytes = encoded_len if not current_chunk else current_bytes + separator_bytes + encoded_len
        if current_chunk and (len(current_chunk) >= batch_limit or projected_bytes > max_query_bytes):
            chunks.append(current_chunk)
            current_chunk = [name]
            current_bytes = encoded_len
            continue
        current_chunk.append(name)
        current_bytes = projected_bytes

    if current_chunk:
        chunks.append(current_chunk)
    return chunks


class ClassicRankClient:
    """Async HTTP client for fetching character and guild information from ClassicRank API v1."""

    def __init__(
        self,
        *,
        base_url: str = CLASSICRANK_BASE_URL,
        world: str = CLASSICRANK_DEFAULT_WORLD,
        api_key: str | None = None,
        user_agent: str | None = None,
        timeout_seconds: float = CLASSICRANK_DEFAULT_TIMEOUT_SECONDS,
        batch_limit: int | None = None,
        batch_chunk_delay_seconds: float = CLASSICRANK_BATCH_CHUNK_DELAY_SECONDS,
        max_query_bytes: int = CLASSICRANK_BATCH_QUERY_MAX_BYTES,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        normalized_base_url = base_url.strip().rstrip("/")
        if not normalized_base_url:
            raise ValueError("base_url must be non-empty")

        normalized_world = normalize_classicrank_world(world=world)
        validated_timeout = validate_positive_float(value=timeout_seconds, name="timeout_seconds")
        validated_chunk_delay = validate_non_negative_float(
            value=batch_chunk_delay_seconds,
            name="batch_chunk_delay_seconds",
        )
        if not is_strict_int(max_query_bytes) or max_query_bytes <= 0:
            raise ValueError("max_query_bytes must be a positive integer")

        resolved_api_key = get_classicrank_api_key(api_key)
        if batch_limit is None:
            resolved_batch_limit = (
                CLASSICRANK_PARTNER_BATCH_LIMIT if resolved_api_key is not None else CLASSICRANK_FREE_BATCH_LIMIT
            )
        elif not is_strict_int(batch_limit) or batch_limit <= 0:
            raise ValueError("batch_limit must be a positive integer")
        else:
            resolved_batch_limit = batch_limit

        self._base_url = normalized_base_url
        self._world = normalized_world
        self._api_key = resolved_api_key
        self._user_agent = get_classicrank_user_agent(user_agent)
        self._timeout_seconds = validated_timeout
        self._batch_limit = resolved_batch_limit
        self._batch_chunk_delay_seconds = validated_chunk_delay
        self._max_query_bytes = max_query_bytes
        self._session: aiohttp.ClientSession | None = session
        self._owns_session: bool = session is None

    @property
    def world(self) -> str:
        """Default game world queried by this client."""
        return self._world

    @property
    def batch_limit(self) -> int:
        """Maximum character names sent per ClassicRank batch API request."""
        return self._batch_limit

    @property
    def batch_chunk_delay_seconds(self) -> float:
        """Delay in seconds inserted between consecutive ClassicRank batch API chunks."""
        return self._batch_chunk_delay_seconds

    @property
    def max_query_bytes(self) -> int:
        """Maximum percent-encoded byte length allowed for the `names=` query parameter per chunk."""
        return self._max_query_bytes

    @property
    def has_api_key(self) -> bool:
        """Returns True when an optional ClassicRank API key is configured."""
        return self._api_key is not None

    @property
    def is_closed(self) -> bool:
        """Returns True when the client has no open owned/attached HTTP session."""
        return self._session is None or self._session.closed

    async def __aenter__(self) -> "ClassicRankClient":
        return self

    async def __aexit__(  # noqa: PLR0917
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            if not self._owns_session and self._session is not None and self._session.closed:
                raise RuntimeError("External aiohttp ClientSession is closed")
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout_seconds),
            )
            self._owns_session = True
        return self._session

    async def aclose(self) -> None:
        """Closes the owned HTTP session if open; leaves externally provided sessions open."""
        session = self._session
        if session is None:
            return
        if self._owns_session:
            if not session.closed:
                await session.close()
            self._session = None

    def _build_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": self._user_agent,
        }
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _resolve_world(self, *, world: str | None) -> str:
        if world is None:
            return self._world
        return normalize_classicrank_world(world=world)

    @staticmethod
    async def _read_response_bytes(*, response: aiohttp.ClientResponse) -> bytes:
        content_length = getattr(response, "content_length", None)
        if isinstance(content_length, int) and content_length > CLASSICRANK_MAX_RESPONSE_BYTES:
            raise ClassicRankError.invalid_response(reason="response_too_large", status_code=response.status)

        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in response.content.iter_chunked(CLASSICRANK_RESPONSE_CHUNK_SIZE):
            total_bytes += len(chunk)
            if total_bytes > CLASSICRANK_MAX_RESPONSE_BYTES:
                raise ClassicRankError.invalid_response(reason="response_too_large", status_code=response.status)
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    async def _read_error_preview_bytes(*, response: aiohttp.ClientResponse) -> bytes:
        content_length = getattr(response, "content_length", None)
        if isinstance(content_length, int) and content_length > CLASSICRANK_MAX_ERROR_BODY_BYTES:
            return b""

        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in response.content.iter_chunked(CLASSICRANK_RESPONSE_CHUNK_SIZE):
            total_bytes += len(chunk)
            if total_bytes > CLASSICRANK_MAX_ERROR_BODY_BYTES:
                return b""
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _extract_error_message(*, body_bytes: bytes) -> str | None:
        if not body_bytes:
            return None
        try:
            decoded = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(decoded, dict):
            return None
        error_obj = decoded.get("error")
        if not isinstance(error_obj, dict):
            return None
        return _parse_optional_str(value=error_obj.get("message"))

    async def _request_json(
        self,
        *,
        path: str,
        params: dict[str, str],
        name: str | None = None,
        world: str | None = None,
    ) -> dict[str, object]:
        session = self._ensure_session()
        url = f"{self._base_url}{path}"
        headers = self._build_headers()

        try:
            async with session.get(url, params=params, headers=headers) as response:
                status = response.status
                response_headers = response.headers
                if status == 200:
                    raw_bytes = await self._read_response_bytes(response=response)
                else:
                    raw_bytes = await self._read_error_preview_bytes(response=response)
        except ClassicRankError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise ClassicRankError.upstream_unavailable(reason=type(err).__qualname__) from err

        # Detect silently ignored API keys; skip direct logging when raising AUTH_FAILED so callers alert once.
        raw_read_key = response_headers.get("X-Read-Key")
        ignored_read_key_header: str | None = None
        if self._api_key is not None and isinstance(raw_read_key, str):
            stripped_read_key = raw_read_key.strip()
            if stripped_read_key.lower().startswith("ignored"):
                ignored_read_key_header = stripped_read_key

        api_message = None if status == 200 else self._extract_error_message(body_bytes=raw_bytes)
        will_raise_auth_failed = False
        # ClassicRank pauses keyless access with 503 ("keys still work"), so an ignored key + 503 is an auth failure.
        if (status in (400, 503) and ignored_read_key_header is not None) or status == 401:
            will_raise_auth_failed = True
        elif status == 403:
            cf_mitigated = response_headers.get("cf-mitigated")
            content_type = (response_headers.get("Content-Type") or "").lower()
            will_raise_auth_failed = not (cf_mitigated or "text/html" in content_type)

        if ignored_read_key_header is not None and not will_raise_auth_failed:
            logger.error(
                "ClassicRank API key was ignored by upstream (X-Read-Key=%s, status=%s, path=%s); "
                "requests are being served at public-tier limits",
                ignored_read_key_header,
                status,
                path,
            )

        if status == 200:
            try:
                decoded = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as err:
                raise ClassicRankError.invalid_response(reason="invalid_json", status_code=200) from err
            if not isinstance(decoded, dict):
                raise ClassicRankError.invalid_response(reason="invalid_root_type", status_code=200)
            return decoded

        def _auth_failed_reason(*, fallback: str) -> str:
            detail = api_message or fallback
            if ignored_read_key_header is not None:
                return f"read_key_ignored:{ignored_read_key_header}:{detail}"
            return detail

        if status == 400:
            if ignored_read_key_header is not None:
                raise ClassicRankError.auth_failed(
                    status_code=400,
                    reason=_auth_failed_reason(fallback="bad_request"),
                )
            raise ClassicRankError.invalid_name(name=name, reason=api_message or "bad_request")
        if status == 404:
            raise ClassicRankError.not_found(name=name or "", world=world or self._world)
        if status == 429:
            retry_after = _parse_retry_after_seconds(value=response_headers.get("Retry-After"))
            raise ClassicRankError.rate_limited(
                retry_after_seconds=retry_after,
                name=name,
                world=world or self._world,
            )
        if status == 401:
            raise ClassicRankError.auth_failed(
                status_code=401,
                reason=_auth_failed_reason(fallback="unauthorized"),
            )
        if status == 403:
            if not will_raise_auth_failed:
                raise ClassicRankError.upstream_unavailable(status_code=403, reason="cloudflare_challenge")
            raise ClassicRankError.auth_failed(
                status_code=403,
                reason=_auth_failed_reason(fallback="forbidden"),
            )
        if status == 503 and ignored_read_key_header is not None:
            raise ClassicRankError.auth_failed(
                status_code=503,
                reason=_auth_failed_reason(fallback="service_unavailable"),
            )

        raise ClassicRankError.upstream_unavailable(status_code=status, reason=api_message or f"http_{status}")

    async def fetch_character(self, *, name: str, world: str | None = None) -> ClassicRankCharacter:
        """Fetches a single character's ClassicRank profile by name."""
        normalized_name = normalize_classicrank_lookup_name(raw_name=name)
        target_world = self._resolve_world(world=world)
        encoded_name = quote(normalized_name, safe="")
        payload = await self._request_json(
            path=f"/characters/{encoded_name}",
            params={"world": target_world},
            name=normalized_name,
            world=target_world,
        )
        return _parse_character_payload(payload=payload.get("data"), default_world=target_world)

    async def fetch_characters(
        self,
        *,
        names: Sequence[str],
        world: str | None = None,
    ) -> ClassicRankApiBatch:
        """Fetches multiple characters in bounded ClassicRank batch requests."""
        if isinstance(names, str | bytes):
            raise ValueError("names must be a sequence of character names")

        target_world = self._resolve_world(world=world)
        deduped_names: list[str] = []
        seen_keys: set[str] = set()
        for raw_name in names:
            normalized = normalize_classicrank_lookup_name(raw_name=raw_name)
            key = normalize_classicrank_character_name_key(name=normalized)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            deduped_names.append(normalized)

        if not deduped_names:
            return ClassicRankApiBatch(characters=(), source_as_of=None)

        fields_param = ",".join(
            CLASSICRANK_KEYED_BATCH_FIELDS if self._api_key is not None else CLASSICRANK_BATCH_FIELDS
        )
        chunks = split_classicrank_batch_chunks(
            names=deduped_names,
            batch_limit=self._batch_limit,
            max_query_bytes=self._max_query_bytes,
        )
        results: list[ClassicRankCharacter] = []
        seen_records: set[tuple[str, str]] = set()
        source_as_of: datetime | None = None

        for chunk_idx, chunk in enumerate(chunks):
            # Pace multi-chunk fetches to stay within ClassicRank's read rate guidelines.
            if chunk_idx > 0:
                await self.sleep_read_pace()
            try:
                payload = await self._request_json(
                    path="/characters",
                    params={
                        "names": ",".join(chunk),
                        "world": target_world,
                        "fields": fields_param,
                        "limit": str(len(chunk)),
                    },
                    world=target_world,
                )
            except ClassicRankError as err:
                if err.code is ClassicRankErrorCode.NOT_FOUND:
                    continue
                raise

            raw_data = payload.get("data")
            if not isinstance(raw_data, list):
                raise ClassicRankError.invalid_response(reason="invalid_data_list", status_code=200)

            for item in raw_data:
                character = _parse_character_payload(payload=item, default_world=target_world)
                record_key = (character.world, character.normalized_name)
                if record_key not in seen_records:
                    seen_records.add(record_key)
                    results.append(character)

            raw_meta = payload.get("meta")
            if isinstance(raw_meta, dict):
                chunk_as_of = _parse_iso_utc_datetime(value=raw_meta.get("as_of"))
                if chunk_as_of is not None and (source_as_of is None or chunk_as_of > source_as_of):
                    source_as_of = chunk_as_of

        return ClassicRankApiBatch(characters=tuple(results), source_as_of=source_as_of)

    async def sleep_read_pace(self) -> None:
        """Sleeps for the configured read-pace delay between consecutive ClassicRank API calls."""
        if self._batch_chunk_delay_seconds > 0:
            await asyncio.sleep(self._batch_chunk_delay_seconds)

    async def fetch_guild(self, *, name: str, world: str | None = None) -> ClassicRankGuild:
        """Fetches a single guild's metadata and full roster from ClassicRank."""
        normalized_name = normalize_classicrank_guild_lookup_name(raw_name=name)
        target_world = self._resolve_world(world=world)
        encoded_name = quote(normalized_name, safe="")
        payload = await self._request_json(
            path=f"/guilds/{target_world}/{encoded_name}",
            params={},
            name=normalized_name,
            world=target_world,
        )
        return _parse_guild_payload(payload=payload.get("data"), default_world=target_world)

    async def search_guild_matches(self, *, name: str, world: str | None = None) -> ClassicRankGuildSearchResult:
        """Searches ClassicRank guilds by exact name and returns matches plus close-match suggestions."""
        normalized_name = normalize_classicrank_guild_lookup_name(raw_name=name)
        target_world = self._resolve_world(world=world)
        payload = await self._request_json(
            path="/guilds",
            params={"name": normalized_name, "world": target_world},
            name=normalized_name,
            world=target_world,
        )
        raw_data = payload.get("data")
        if not isinstance(raw_data, list):
            raise ClassicRankError.invalid_response(reason="invalid_data_list", status_code=200)

        matches: list[ClassicRankGuildSearchMatch] = []
        seen_keys: set[tuple[str, str]] = set()
        for item in raw_data:
            match = _parse_guild_search_match_payload(payload=item, default_world=target_world)
            key = (match.world, match.normalized_name)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            matches.append(match)

        close_matches = _parse_close_matches(meta=payload.get("meta"))
        return ClassicRankGuildSearchResult(
            world=target_world,
            query=normalized_name,
            matches=tuple(matches),
            close_matches=close_matches,
        )


def get_classicrank_client() -> ClassicRankClient:
    """Returns the shared `ClassicRankClient` singleton, creating it lazily if needed."""
    global _default_classicrank_client
    if _default_classicrank_client is None:
        _default_classicrank_client = ClassicRankClient()
    return _default_classicrank_client


async def set_classicrank_client(client: ClassicRankClient | None) -> None:
    """Replaces or clears the module-level `ClassicRankClient` singleton, closing any previous client."""
    global _default_classicrank_client
    previous = _default_classicrank_client
    _default_classicrank_client = client
    if previous is not None and previous is not client:
        await previous.aclose()


async def close_classicrank_client() -> None:
    """Closes and clears the shared `ClassicRankClient` singleton if initialized."""
    await set_classicrank_client(None)
