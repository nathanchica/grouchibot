import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from typing import Final, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from babel import Locale
from babel.core import get_global
from babel.dates import get_timezone_name
from rapidfuzz import fuzz, process

from domain.user_settings.constants import (
    EXCLUDED_IANA_TIMEZONES,
    USER_TIMEZONE_MAX_LENGTH,
    USER_TIMEZONE_PATTERN,
)
from utils.validation import ensure_utc_datetime

MAX_TIMEZONE_INPUT_LENGTH: Final[int] = 100
MAX_TIMEZONE_SUGGESTIONS: Final[int] = 5
MAX_TIMEZONE_AUTOCOMPLETE_RESULTS: Final[int] = 25

_MIN_UTC_OFFSET_MINUTES: Final[int] = -12 * 60
_MAX_UTC_OFFSET_MINUTES: Final[int] = 14 * 60
_FUZZY_RESOLVE_SCORE_CUTOFF: Final[float] = 75.0
_FUZZY_SEARCH_SCORE_CUTOFF: Final[float] = 75.0
_MIN_FUZZY_QUERY_LENGTH: Final[int] = 4
_MIN_FUZZY_TARGET_LENGTH: Final[int] = 4
_FUZZY_CANDIDATE_MULTIPLIER: Final[int] = 6
_MAX_ERROR_PREVIEW_LENGTH: Final[int] = 64

_ALLOWED_REGION_PREFIXES: Final[tuple[str, ...]] = (
    "Africa/",
    "America/",
    "Antarctica/",
    "Arctic/",
    "Asia/",
    "Atlantic/",
    "Australia/",
    "Europe/",
    "Indian/",
    "Pacific/",
)
_UTC_EQUIVALENT_ZONES: Final[frozenset[str]] = frozenset({"UTC", "Etc/UTC", "Etc/GMT", "Etc/UCT", "GMT"})
_TIMEZONE_PATTERN_RE: Final[re.Pattern[str]] = re.compile(USER_TIMEZONE_PATTERN)
_UTC_OFFSET_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?:utc|gmt)\s*)?([+-])(\d{1,2})(?::?(\d{2}))?$",
    re.IGNORECASE,
)

POPULAR_TIMEZONES: Final[tuple[str, ...]] = (
    "UTC",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Anchorage",
    "Pacific/Honolulu",
    "America/Toronto",
    "America/Vancouver",
    "America/Sao_Paulo",
    "Europe/London",
    "Europe/Paris",
    "Europe/Berlin",
    "Europe/Warsaw",
    "Asia/Dubai",
    "Asia/Kolkata",
    "Asia/Bangkok",
    "Asia/Singapore",
    "Asia/Shanghai",
    "Asia/Hong_Kong",
    "Asia/Tokyo",
    "Asia/Seoul",
    "Australia/Sydney",
    "Australia/Perth",
    "Pacific/Auckland",
)
_POPULAR_RANK: Final[dict[str, int]] = {tz: idx for idx, tz in enumerate(POPULAR_TIMEZONES)}

_AMBIGUOUS_ABBREVIATIONS: Final[dict[str, tuple[str, ...]]] = {
    "cst": ("America/Chicago", "Asia/Shanghai", "America/Havana"),
    "ist": ("Asia/Kolkata", "Europe/Dublin", "Asia/Jerusalem"),
    "bst": ("Europe/London", "Asia/Dhaka"),
    "ast": ("America/Halifax", "Asia/Riyadh"),
}

_POSIX_IANA_OVERRIDES: Final[dict[str, str]] = {
    "pst8pdt": "America/Los_Angeles",
    "mst7mdt": "America/Denver",
    "cst6cdt": "America/Chicago",
    "est5edt": "America/New_York",
    "universal": "UTC",
    "zulu": "UTC",
}

_CUSTOM_TIMEZONE_ALIASES: Final[dict[str, str]] = {
    # UTC / GMT shorthands
    "utc": "UTC",
    "gmt": "UTC",
    "z": "UTC",
    "coordinated universal time": "UTC",
    # Non-US / non-CLDR short abbreviations and explicit regional overrides
    "cet": "Europe/Berlin",
    "cest": "Europe/Berlin",
    "eet": "Europe/Athens",
    "eest": "Europe/Athens",
    "eastern european": "Europe/Athens",
    "eastern european time": "Europe/Athens",
    "eastern european summer time": "Europe/Athens",
    "wet": "Europe/Lisbon",
    "west": "Europe/Lisbon",
    "western european": "Europe/Lisbon",
    "western european time": "Europe/Lisbon",
    "at": "America/Halifax",
    "adt": "America/Halifax",
    "atlantic": "America/Halifax",
    "atlantic time": "America/Halifax",
    "nst": "America/St_Johns",
    "ndt": "America/St_Johns",
    "newfoundland": "America/St_Johns",
    "msk": "Europe/Moscow",
    "jst": "Asia/Tokyo",
    "kst": "Asia/Seoul",
    "sgt": "Asia/Singapore",
    "hkt": "Asia/Hong_Kong",
    "pht": "Asia/Manila",
    "wib": "Asia/Jakarta",
    "ict": "Asia/Bangkok",
    "gst": "Asia/Dubai",
    "aest": "Australia/Sydney",
    "aedt": "Australia/Sydney",
    "acst": "Australia/Adelaide",
    "acdt": "Australia/Adelaide",
    "awst": "Australia/Perth",
    "nzst": "Pacific/Auckland",
    "nzdt": "Pacific/Auckland",
    "nzt": "Pacific/Auckland",
    "brt": "America/Sao_Paulo",
    "brasilia": "America/Sao_Paulo",
    "art": "America/Argentina/Buenos_Aires",
    "sast": "Africa/Johannesburg",
    # Short regional names without "time"
    "pacific": "America/Los_Angeles",
    "mountain": "America/Denver",
    "eastern": "America/New_York",
    "us central": "America/Chicago",
    "alaska": "America/Anchorage",
    "hawaii": "Pacific/Honolulu",
    "hawaii time": "Pacific/Honolulu",
    "ht": "Pacific/Honolulu",
    "arizona": "America/Phoenix",
    "az": "America/Phoenix",
    "central european": "Europe/Berlin",
    # Multi-zone country shortcuts
    "uk": "Europe/London",
    "britain": "Europe/London",
    "china": "Asia/Shanghai",
    "germany": "Europe/Berlin",
    "korea": "Asia/Seoul",
    "new zealand": "Pacific/Auckland",
    # Major non-IANA city nicknames
    "nyc": "America/New_York",
    "boston": "America/New_York",
    "miami": "America/New_York",
    "atlanta": "America/New_York",
    "philadelphia": "America/New_York",
    "washington": "America/New_York",
    "dc": "America/New_York",
    "washington dc": "America/New_York",
    "montreal": "America/Toronto",
    "ottawa": "America/Toronto",
    "la": "America/Los_Angeles",
    "sf": "America/Los_Angeles",
    "san francisco": "America/Los_Angeles",
    "seattle": "America/Los_Angeles",
    "san diego": "America/Los_Angeles",
    "portland": "America/Los_Angeles",
    "las vegas": "America/Los_Angeles",
    "salt lake city": "America/Denver",
    "dallas": "America/Chicago",
    "houston": "America/Chicago",
    "austin": "America/Chicago",
    "minneapolis": "America/Chicago",
    "mumbai": "Asia/Kolkata",
    "delhi": "Asia/Kolkata",
    "new delhi": "Asia/Kolkata",
    "bangalore": "Asia/Kolkata",
    "bengaluru": "Asia/Kolkata",
    "beijing": "Asia/Shanghai",
    "osaka": "Asia/Tokyo",
}


class TimezoneErrorCode(StrEnum):
    """Reason codes for timezone resolution and validation failures."""

    MISSING = "missing"
    TOO_LONG = "too_long"
    NOT_FOUND = "not_found"
    AMBIGUOUS = "ambiguous"
    OFFSET_NOT_SUPPORTED = "offset_not_supported"


@dataclass(frozen=True, slots=True)
class TimezoneErrorContext:
    """Structured metadata attached to timezone resolution errors."""

    raw_value: str | None = None
    suggestions: tuple[str, ...] = ()
    max_length: int | None = None


class InvalidTimezoneError(ValueError):
    """Raised when a timezone input is missing, invalid, ambiguous, or an unsupported offset."""

    code: TimezoneErrorCode
    context: TimezoneErrorContext

    def __init__(
        self,
        *,
        code: TimezoneErrorCode,
        raw_value: str | None = None,
        suggestions: tuple[str, ...] = (),
        max_length: int | None = None,
    ) -> None:
        self.code = code
        self.context = TimezoneErrorContext(
            raw_value=raw_value,
            suggestions=tuple(suggestions),
            max_length=max_length,
        )
        super().__init__(str(code))


@dataclass(frozen=True, slots=True)
class TimezoneInfo:
    """Resolved display metadata and current local time for a canonical IANA timezone."""

    iana: str
    display_name: str
    generic_name: str
    abbreviation: str
    utc_offset: str
    offset_minutes: int
    local_time: datetime


@dataclass(frozen=True, slots=True)
class _CatalogEntry:
    iana: str
    iana_norm: str
    city_norm: str
    generic_name: str
    generic_norm: str
    search_blob: str


@dataclass(frozen=True, slots=True)
class _TimezoneCatalog:
    entries: tuple[_CatalogEntry, ...]
    by_iana_lower: dict[str, str]
    city_index: dict[str, tuple[str, ...]]
    aliases: dict[str, str]
    legacy_aliases: dict[str, str]
    fuzzy_target_strings: tuple[str, ...]
    fuzzy_target_ianas: tuple[str, ...]


def _fold_accents(*, text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _normalize_lookup_key(*, text: str) -> str:
    folded = _fold_accents(text=text).lower()
    cleaned = re.sub(r"[_\-.'\u2019/,]+", " ", folded)
    return " ".join(cleaned.split())


def _normalize_iana_key(*, text: str) -> str:
    folded = _fold_accents(text=text).lower()
    segments = ["_".join(part.strip().split()) for part in folded.split("/")]
    return "/".join(seg for seg in segments if seg)


@lru_cache(maxsize=1)
def _get_en_locale() -> Locale:
    return Locale.parse("en_US")


def _resolve_generic_name(*, iana: str, tz: ZoneInfo, locale: Locale) -> str:
    if iana == "UTC":
        return "Coordinated Universal Time"
    try:
        name = get_timezone_name(tz, width="long", locale=locale)
    except Exception:
        return iana
    if not name or "Unknown Region" in name:
        return iana
    return name


def _is_catalog_zone(*, iana: str) -> bool:
    if iana in EXCLUDED_IANA_TIMEZONES:
        return False
    if len(iana) > USER_TIMEZONE_MAX_LENGTH or _TIMEZONE_PATTERN_RE.fullmatch(iana) is None:
        return False
    return iana == "UTC" or iana.startswith(_ALLOWED_REGION_PREFIXES)


def _popularity_sort_key(*, iana: str) -> tuple[int, str]:
    return (_POPULAR_RANK.get(iana, len(POPULAR_TIMEZONES)), iana)


def _canonicalize_cldr_zone(*, zone: str, zone_aliases: Mapping[str, str]) -> str:
    current = zone
    seen: set[str] = set()
    while current in zone_aliases and current not in seen:
        seen.add(current)
        current = zone_aliases[current]
    if current in _UTC_EQUIVALENT_ZONES:
        return "UTC"
    return current


@lru_cache(maxsize=1)
def _get_catalog() -> _TimezoneCatalog:
    locale = _get_en_locale()
    cldr_zone_aliases: Mapping[str, str] = get_global("zone_aliases")
    cldr_windows_mapping: Mapping[str, str] = get_global("windows_zone_mapping")
    cldr_meta_zones: Mapping[str, str] = get_global("meta_zones")
    cldr_territory_zones: Mapping[str, list[str]] = get_global("territory_zones")

    raw_catalog_zones = {tz for tz in available_timezones() if _is_catalog_zone(iana=tz)}
    deprecated_zones: set[str] = set()
    legacy_aliases: dict[str, str] = dict(_POSIX_IANA_OVERRIDES)
    for utc_alias in _UTC_EQUIVALENT_ZONES:
        if utc_alias != "UTC":
            legacy_aliases.setdefault(utc_alias.lower(), "UTC")

    for alias_name in cldr_zone_aliases:
        target = _canonicalize_cldr_zone(zone=alias_name, zone_aliases=cldr_zone_aliases)
        if target == alias_name:
            continue
        if target in raw_catalog_zones:
            deprecated_zones.add(alias_name)
            legacy_aliases.setdefault(_normalize_iana_key(text=alias_name), target)
        elif alias_name in raw_catalog_zones:
            legacy_aliases.setdefault(_normalize_iana_key(text=target), alias_name)

    zones = sorted(
        (tz for tz in raw_catalog_zones if tz not in deprecated_zones),
        key=lambda tz: _popularity_sort_key(iana=tz),
    )
    catalog_zones_set = set(zones)

    aliases: dict[str, str] = {}

    def _register_alias(*, key: str, target: str) -> None:
        if not key or key in _AMBIGUOUS_ABBREVIATIONS or target not in catalog_zones_set:
            return
        aliases.setdefault(key, target)

    # 1. Explicit custom overrides and informal shorthands
    for key, target in _CUSTOM_TIMEZONE_ALIASES.items():
        _register_alias(key=key, target=target)

    # 2. Windows timezone display names from Babel CLDR (skipping fixed UTC±offset entries)
    for win_name, raw_target in cldr_windows_mapping.items():
        if win_name.startswith("UTC"):
            continue
        target = _canonicalize_cldr_zone(zone=raw_target, zone_aliases=cldr_zone_aliases)
        _register_alias(key=_normalize_lookup_key(text=win_name), target=target)

    locale_meta_zones = cast(Mapping[str, Mapping[str, Mapping[str, object]]], locale.meta_zones)
    locale_territories = cast(Mapping[str, object], locale.territories)
    locale_time_zones = cast(Mapping[str, Mapping[str, object]], locale.time_zones)

    # 3. CLDR meta-zone long & short labels mapped to the highest-popularity zone in each meta-zone
    zones_by_meta: dict[str, list[str]] = {}
    for iana in zones:
        meta_id = cldr_meta_zones.get(iana)
        if meta_id:
            zones_by_meta.setdefault(meta_id, []).append(iana)
    for meta_id, meta_zones in zones_by_meta.items():
        rep = meta_zones[0]
        meta_labels = locale_meta_zones.get(meta_id, {})
        for style in ("long", "short"):
            for label in meta_labels.get(style, {}).values():
                if isinstance(label, str):
                    _register_alias(key=_normalize_lookup_key(text=label), target=rep)

    # 4. Single-timezone countries from Babel CLDR territory_zones + Locale.territories
    for territory_code, territory_zones in cldr_territory_zones.items():
        if len(territory_zones) != 1:
            continue
        country_name = locale_territories.get(territory_code)
        if not isinstance(country_name, str):
            continue
        target = _canonicalize_cldr_zone(zone=territory_zones[0], zone_aliases=cldr_zone_aliases)
        _register_alias(key=_normalize_lookup_key(text=country_name), target=target)

    aliases_by_iana_map: dict[str, list[str]] = {}
    for alias, target in aliases.items():
        aliases_by_iana_map.setdefault(target, []).append(alias)
    for alias, candidates in _AMBIGUOUS_ABBREVIATIONS.items():
        for candidate in candidates:
            aliases_by_iana_map.setdefault(candidate, []).append(alias)

    entries: list[_CatalogEntry] = []
    by_iana_lower: dict[str, str] = {}
    city_index_raw: dict[str, list[str]] = {}
    fuzzy_target_strings: list[str] = []
    fuzzy_target_ianas: list[str] = []

    def _add_fuzzy_target(*, key: str, iana: str) -> None:
        fuzzy_target_strings.append(key)
        fuzzy_target_ianas.append(iana)

    for iana in zones:
        tz = ZoneInfo(iana)
        by_iana_lower[iana.lower()] = iana
        generic_name = _resolve_generic_name(iana=iana, tz=tz, locale=locale)
        leaf = iana.rsplit("/", maxsplit=1)[-1]
        leaf_norm = _normalize_lookup_key(text=leaf)
        cldr_city = locale_time_zones.get(iana, {}).get("city")
        cldr_city_norm = _normalize_lookup_key(text=cldr_city) if isinstance(cldr_city, str) else ""

        city_keys: list[str] = []
        if leaf_norm:
            city_keys.append(leaf_norm)
            city_index_raw.setdefault(leaf_norm, []).append(iana)
        if cldr_city_norm and cldr_city_norm not in city_keys:
            city_keys.append(cldr_city_norm)
            city_index_raw.setdefault(cldr_city_norm, []).append(iana)

        iana_norm = _normalize_lookup_key(text=iana)
        generic_norm = _normalize_lookup_key(text=generic_name)
        zone_aliases = aliases_by_iana_map.get(iana, [])
        blob_parts = [iana_norm, *city_keys, generic_norm, *zone_aliases]
        search_blob = " ".join(part for part in blob_parts if part)

        entries.append(
            _CatalogEntry(
                iana=iana,
                iana_norm=iana_norm,
                city_norm=leaf_norm,
                generic_name=generic_name,
                generic_norm=generic_norm,
                search_blob=search_blob,
            )
        )

        _add_fuzzy_target(key=iana_norm, iana=iana)
        if leaf_norm and len(leaf_norm) >= _MIN_FUZZY_TARGET_LENGTH:
            _add_fuzzy_target(key=leaf_norm, iana=iana)
        if cldr_city_norm and cldr_city_norm != leaf_norm and len(cldr_city_norm) >= _MIN_FUZZY_TARGET_LENGTH:
            _add_fuzzy_target(key=cldr_city_norm, iana=iana)
        if generic_norm and generic_norm != iana_norm and len(generic_norm) >= _MIN_FUZZY_TARGET_LENGTH:
            _add_fuzzy_target(key=generic_norm, iana=iana)

    for alias, target in aliases.items():
        if len(alias) >= _MIN_FUZZY_TARGET_LENGTH:
            _add_fuzzy_target(key=alias, iana=target)

    city_index = {key: tuple(dict.fromkeys(vals)) for key, vals in city_index_raw.items()}
    return _TimezoneCatalog(
        entries=tuple(entries),
        by_iana_lower=by_iana_lower,
        city_index=city_index,
        aliases=aliases,
        legacy_aliases=legacy_aliases,
        fuzzy_target_strings=tuple(fuzzy_target_strings),
        fuzzy_target_ianas=tuple(fuzzy_target_ianas),
    )


def format_utc_offset(*, offset: timedelta | None) -> str:
    """Formats a UTC offset `timedelta` as `UTC±HH:MM`."""
    if offset is None:
        return "UTC+00:00"
    total_minutes = round(offset.total_seconds() / 60)
    sign = "+" if total_minutes >= 0 else "-"
    abs_minutes = abs(total_minutes)
    hours, minutes = divmod(abs_minutes, 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def get_timezone_info(*, iana: str, curr_time: datetime | None = None) -> TimezoneInfo:
    """Returns localized display metadata and current local time for a canonical IANA timezone."""
    if not iana.strip() or iana in EXCLUDED_IANA_TIMEZONES:
        raise InvalidTimezoneError(code=TimezoneErrorCode.NOT_FOUND, raw_value=iana)

    stripped = iana.strip()
    catalog = _get_catalog()
    iana_key = _normalize_iana_key(text=stripped)
    canonical = catalog.legacy_aliases.get(iana_key) or catalog.by_iana_lower.get(iana_key) or stripped
    if canonical in EXCLUDED_IANA_TIMEZONES:
        raise InvalidTimezoneError(code=TimezoneErrorCode.NOT_FOUND, raw_value=iana)

    try:
        tz = ZoneInfo(canonical)
    except ZoneInfoNotFoundError as err:
        raise InvalidTimezoneError(code=TimezoneErrorCode.NOT_FOUND, raw_value=iana) from err

    ref_utc = datetime.now(UTC) if curr_time is None else ensure_utc_datetime(curr_time)
    local_dt = ref_utc.astimezone(tz)
    offset = local_dt.utcoffset() or timedelta(0)
    offset_minutes = round(offset.total_seconds() / 60)
    utc_offset = format_utc_offset(offset=offset)
    locale = _get_en_locale()

    generic_name = _resolve_generic_name(iana=canonical, tz=tz, locale=locale)
    if canonical == "UTC":
        display_name = "Coordinated Universal Time"
    else:
        try:
            localized = get_timezone_name(local_dt, width="long", locale=locale)
            display_name = localized if localized and "Unknown Region" not in localized else generic_name
        except Exception:
            display_name = generic_name

    abbreviation = local_dt.tzname() or utc_offset
    return TimezoneInfo(
        iana=canonical,
        display_name=display_name,
        generic_name=generic_name,
        abbreviation=abbreviation,
        utc_offset=utc_offset,
        offset_minutes=offset_minutes,
        local_time=local_dt,
    )


def _parse_utc_offset_minutes(*, raw: str) -> int | None:
    match = _UTC_OFFSET_RE.fullmatch(raw.strip())
    if match is None:
        return None
    sign_str, hours_str, minutes_str = match.groups()
    hours = int(hours_str)
    minutes = int(minutes_str) if minutes_str is not None else 0
    if minutes >= 60:
        return None
    total_minutes = (hours * 60 + minutes) * (-1 if sign_str == "-" else 1)
    if total_minutes < _MIN_UTC_OFFSET_MINUTES or total_minutes > _MAX_UTC_OFFSET_MINUTES:
        return None
    return total_minutes


def _zones_for_offset(*, offset_minutes: int, ref_utc: datetime, limit: int) -> tuple[str, ...]:
    catalog = _get_catalog()
    matches: list[str] = []
    for entry in catalog.entries:
        local_dt = ref_utc.astimezone(ZoneInfo(entry.iana))
        tz_offset = local_dt.utcoffset() or timedelta(0)
        if round(tz_offset.total_seconds() / 60) == offset_minutes:
            matches.append(entry.iana)
            if len(matches) >= limit:
                break
    return tuple(matches)


def _fuzzy_suggest(*, norm_query: str, limit: int, score_cutoff: float) -> tuple[str, ...]:
    if not norm_query or len(norm_query) < _MIN_FUZZY_QUERY_LENGTH:
        return ()
    catalog = _get_catalog()
    extracted = process.extract(
        norm_query,
        catalog.fuzzy_target_strings,
        scorer=fuzz.WRatio,
        limit=limit * _FUZZY_CANDIDATE_MULTIPLIER,
        score_cutoff=score_cutoff,
    )
    suggestions: list[str] = []
    seen: set[str] = set()
    for _, _, idx in extracted:
        iana = catalog.fuzzy_target_ianas[idx]
        if iana not in seen:
            seen.add(iana)
            suggestions.append(iana)
            if len(suggestions) >= limit:
                break
    return tuple(suggestions)


def resolve_timezone(*, raw_timezone: str | None, curr_time: datetime | None = None) -> str:
    """Resolves user timezone text (IANA, abbreviation, city, or region) into a canonical IANA key."""
    if raw_timezone is None or not raw_timezone.strip():
        raise InvalidTimezoneError(code=TimezoneErrorCode.MISSING)

    cleaned = " ".join(raw_timezone.strip().split())
    if len(cleaned) > MAX_TIMEZONE_INPUT_LENGTH:
        raise InvalidTimezoneError(
            code=TimezoneErrorCode.TOO_LONG,
            raw_value=cleaned[:_MAX_ERROR_PREVIEW_LENGTH],
            max_length=MAX_TIMEZONE_INPUT_LENGTH,
        )

    ref_utc = datetime.now(UTC) if curr_time is None else ensure_utc_datetime(curr_time)
    norm_key = _normalize_lookup_key(text=cleaned)
    catalog = _get_catalog()

    # 1. Ambiguous abbreviations (e.g. CST, IST, BST, AST)
    ambiguous = _AMBIGUOUS_ABBREVIATIONS.get(norm_key)
    if ambiguous is not None:
        raise InvalidTimezoneError(
            code=TimezoneErrorCode.AMBIGUOUS,
            raw_value=cleaned,
            suggestions=ambiguous[:MAX_TIMEZONE_SUGGESTIONS],
        )

    # 2. Custom overrides + CLDR meta-zone/Windows names + single-zone countries
    alias_match = catalog.aliases.get(norm_key)
    if alias_match is not None:
        return alias_match

    # 3. Legacy IANA / POSIX links (e.g. US/Pacific, Etc/UTC, Asia/Calcutta, Europe/Kiev)
    iana_key = _normalize_iana_key(text=cleaned)
    legacy_match = catalog.legacy_aliases.get(iana_key)
    if legacy_match is not None:
        return legacy_match

    # 4. Canonical IANA catalog (case-insensitive, spaces normalized to '_')
    exact_iana = catalog.by_iana_lower.get(iana_key)
    if exact_iana is not None:
        return exact_iana

    # 5. Fixed UTC/GMT offsets
    offset_minutes = _parse_utc_offset_minutes(raw=cleaned)
    if offset_minutes is not None:
        if offset_minutes == 0:
            return "UTC"
        suggestions = _zones_for_offset(
            offset_minutes=offset_minutes,
            ref_utc=ref_utc,
            limit=MAX_TIMEZONE_SUGGESTIONS,
        )
        raise InvalidTimezoneError(
            code=TimezoneErrorCode.OFFSET_NOT_SUPPORTED,
            raw_value=cleaned,
            suggestions=suggestions,
        )

    # 6. Exact normalized city or CLDR city index
    city_matches = catalog.city_index.get(norm_key)
    if city_matches is not None:
        if len(city_matches) == 1:
            return city_matches[0]
        raise InvalidTimezoneError(
            code=TimezoneErrorCode.AMBIGUOUS,
            raw_value=cleaned,
            suggestions=city_matches[:MAX_TIMEZONE_SUGGESTIONS],
        )

    # 7. Fuzzy fallback suggestions
    fuzzy_suggestions = _fuzzy_suggest(
        norm_query=norm_key,
        limit=MAX_TIMEZONE_SUGGESTIONS,
        score_cutoff=_FUZZY_RESOLVE_SCORE_CUTOFF,
    )
    raise InvalidTimezoneError(
        code=TimezoneErrorCode.NOT_FOUND,
        raw_value=cleaned,
        suggestions=fuzzy_suggestions,
    )


def search_timezones(
    *,
    query: str = "",
    limit: int = MAX_TIMEZONE_AUTOCOMPLETE_RESULTS,
    curr_time: datetime | None = None,
) -> list[TimezoneInfo]:
    """Searches canonical IANA timezones for slash command autocomplete."""
    resolved_limit = max(1, min(limit, MAX_TIMEZONE_AUTOCOMPLETE_RESULTS))
    ref_utc = datetime.now(UTC) if curr_time is None else ensure_utc_datetime(curr_time)

    cleaned = " ".join(query.strip().split())
    if not cleaned:
        return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in POPULAR_TIMEZONES[:resolved_limit]]

    catalog = _get_catalog()
    norm_query = _normalize_lookup_key(text=cleaned)
    iana_query = _normalize_iana_key(text=cleaned)

    matched: list[str] = []
    seen: set[str] = set()

    def _add(iana: str) -> bool:
        if iana not in seen:
            seen.add(iana)
            matched.append(iana)
        return len(matched) >= resolved_limit

    # Tier 1: Exact matches on ambiguous abbreviations, aliases, legacy links, exact IANA, exact city
    for candidate in _AMBIGUOUS_ABBREVIATIONS.get(norm_query, ()):
        if _add(candidate):
            return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in matched]

    if (alias_match := catalog.aliases.get(norm_query)) is not None and _add(alias_match):
        return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in matched]

    if (legacy := catalog.legacy_aliases.get(iana_query)) is not None and _add(legacy):
        return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in matched]

    if (exact := catalog.by_iana_lower.get(iana_query)) is not None and _add(exact):
        return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in matched]

    for candidate in catalog.city_index.get(norm_query, ()):
        if _add(candidate):
            return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in matched]

    # Tier 2: UTC offset match
    offset_minutes = _parse_utc_offset_minutes(raw=cleaned)
    if offset_minutes is not None:
        for candidate in _zones_for_offset(offset_minutes=offset_minutes, ref_utc=ref_utc, limit=resolved_limit):
            if _add(candidate):
                return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in matched]

    # Tier 3: Substring / prefix matches across aliases, IANA, city, generic name
    if norm_query:
        prefix_matches: list[str] = []
        word_matches: list[str] = []
        substring_matches: list[str] = []
        word_boundary_re = re.compile(rf"(?:^|\s){re.escape(norm_query)}")

        for alias, target in catalog.aliases.items():
            if alias.startswith(norm_query) and target not in seen:
                prefix_matches.append(target)

        for entry in catalog.entries:
            if entry.iana in seen:
                continue
            fields = (entry.city_norm, entry.iana_norm, entry.generic_norm)
            if any(field.startswith(norm_query) for field in fields if field):
                prefix_matches.append(entry.iana)
            elif word_boundary_re.search(entry.search_blob) is not None:
                word_matches.append(entry.iana)
            elif norm_query in entry.search_blob:
                substring_matches.append(entry.iana)

        for bucket in (prefix_matches, word_matches, substring_matches):
            bucket.sort(key=lambda tz: _popularity_sort_key(iana=tz))
            for candidate in bucket:
                if _add(candidate):
                    return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in matched]

        # Tier 4: RapidFuzz WRatio backfill
        for candidate in _fuzzy_suggest(
            norm_query=norm_query,
            limit=resolved_limit,
            score_cutoff=_FUZZY_SEARCH_SCORE_CUTOFF,
        ):
            if _add(candidate):
                break

    return [get_timezone_info(iana=tz, curr_time=ref_utc) for tz in matched[:resolved_limit]]


def try_parse_zoneinfo(*, timezone: str | None) -> ZoneInfo | None:
    """Parses a non-empty IANA timezone string into `ZoneInfo`, returning `None` if unset or invalid."""
    if timezone is None or not timezone.strip():
        return None
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return None
