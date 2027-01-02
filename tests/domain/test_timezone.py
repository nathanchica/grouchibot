from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from domain.timezone import (
    _AMBIGUOUS_ABBREVIATIONS,
    _CUSTOM_TIMEZONE_ALIASES,
    _POSIX_IANA_OVERRIDES,
    MAX_TIMEZONE_AUTOCOMPLETE_RESULTS,
    MAX_TIMEZONE_INPUT_LENGTH,
    POPULAR_TIMEZONES,
    InvalidTimezoneError,
    TimezoneErrorCode,
    _get_catalog,
    format_utc_offset,
    get_timezone_info,
    resolve_timezone,
    search_timezones,
)
from domain.user_settings.constants import EXCLUDED_IANA_TIMEZONES


def test_format_utc_offset_handles_positive_negative_fractional_zero_and_none() -> None:
    assert format_utc_offset(offset=None) == "UTC+00:00"
    assert format_utc_offset(offset=timedelta(0)) == "UTC+00:00"
    assert format_utc_offset(offset=timedelta(hours=-8)) == "UTC-08:00"
    assert format_utc_offset(offset=timedelta(hours=9)) == "UTC+09:00"
    assert format_utc_offset(offset=timedelta(hours=5, minutes=30)) == "UTC+05:30"
    assert format_utc_offset(offset=-timedelta(hours=3, minutes=30)) == "UTC-03:30"
    assert format_utc_offset(offset=timedelta(hours=12, minutes=45)) == "UTC+12:45"


def test_get_timezone_info_reflects_dst_and_standard_time() -> None:
    winter = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    summer = datetime(2026, 7, 15, 18, 0, tzinfo=UTC)

    la_winter = get_timezone_info(iana="America/Los_Angeles", curr_time=winter)
    assert la_winter.iana == "America/Los_Angeles"
    assert la_winter.display_name == "Pacific Standard Time"
    assert la_winter.generic_name == "Pacific Time"
    assert la_winter.abbreviation == "PST"
    assert la_winter.utc_offset == "UTC-08:00"
    assert la_winter.offset_minutes == -480
    assert la_winter.local_time == datetime(2026, 1, 15, 10, 0, tzinfo=ZoneInfo("America/Los_Angeles"))

    la_summer = get_timezone_info(iana="America/Los_Angeles", curr_time=summer)
    assert la_summer.display_name == "Pacific Daylight Time"
    assert la_summer.generic_name == "Pacific Time"
    assert la_summer.abbreviation == "PDT"
    assert la_summer.utc_offset == "UTC-07:00"
    assert la_summer.offset_minutes == -420

    london_winter = get_timezone_info(iana="Europe/London", curr_time=winter)
    assert london_winter.display_name == "Greenwich Mean Time"
    assert london_winter.utc_offset == "UTC+00:00"
    assert london_winter.offset_minutes == 0

    london_summer = get_timezone_info(iana="Europe/London", curr_time=summer)
    assert london_summer.display_name == "British Summer Time"
    assert london_summer.utc_offset == "UTC+01:00"
    assert london_summer.offset_minutes == 60

    india = get_timezone_info(iana="Asia/Kolkata", curr_time=winter)
    assert india.display_name == "India Standard Time"
    assert india.utc_offset == "UTC+05:30"
    assert india.offset_minutes == 330

    utc_info = get_timezone_info(iana="UTC", curr_time=winter)
    assert utc_info.iana == "UTC"
    assert utc_info.display_name == "Coordinated Universal Time"
    assert utc_info.generic_name == "Coordinated Universal Time"
    assert utc_info.abbreviation == "UTC"
    assert utc_info.utc_offset == "UTC+00:00"
    assert utc_info.offset_minutes == 0


def test_get_timezone_info_canonicalizes_legacy_aliases_and_case() -> None:
    winter = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)

    us_pacific = get_timezone_info(iana="US/Pacific", curr_time=winter)
    assert us_pacific.iana == "America/Los_Angeles"
    assert us_pacific.display_name == "Pacific Standard Time"

    calcutta = get_timezone_info(iana="Asia/Calcutta", curr_time=winter)
    assert calcutta.iana == "Asia/Kolkata"
    assert calcutta.utc_offset == "UTC+05:30"

    etc_utc = get_timezone_info(iana="Etc/UTC", curr_time=winter)
    assert etc_utc.iana == "UTC"
    assert etc_utc.display_name == "Coordinated Universal Time"

    lower_ny = get_timezone_info(iana="america/new_york", curr_time=winter)
    assert lower_ny.iana == "America/New_York"


def test_get_timezone_info_rejects_invalid_and_excluded_zones() -> None:
    for bad in ("", "   ", "Mars/Olympus", "Factory", "localtime"):
        with pytest.raises(InvalidTimezoneError) as exc_info:
            get_timezone_info(iana=bad)
        assert exc_info.value.code is TimezoneErrorCode.NOT_FOUND


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("America/Los_Angeles", "America/Los_Angeles"),
        ("america/new york", "America/New_York"),
        ("America/Argentina/Buenos_Aires", "America/Argentina/Buenos_Aires"),
        ("utc", "UTC"),
        ("US/Pacific", "America/Los_Angeles"),
        ("Etc/UTC", "UTC"),
        ("Asia/Calcutta", "Asia/Kolkata"),
        ("America/Buenos_Aires", "America/Argentina/Buenos_Aires"),
        ("Canada/Eastern", "America/Toronto"),
        ("Europe/Kiev", "Europe/Kyiv"),
        ("Australia/Canberra", "Australia/Sydney"),
        ("EST5EDT", "America/New_York"),
        ("PST", "America/Los_Angeles"),
        ("pdt", "America/Los_Angeles"),
        ("PT", "America/Los_Angeles"),
        ("EST", "America/New_York"),
        ("edt", "America/New_York"),
        ("et", "America/New_York"),
        ("MST", "America/Denver"),
        ("HST", "Pacific/Honolulu"),
        ("AKST", "America/Anchorage"),
        ("JST", "Asia/Tokyo"),
        ("KST", "Asia/Seoul"),
        ("CET", "Europe/Berlin"),
        ("AEST", "Australia/Sydney"),
        ("NYC", "America/New_York"),
        ("Montreal", "America/Toronto"),
        ("Ottawa", "America/Toronto"),
        ("Seattle", "America/Los_Angeles"),
        ("Tokyo", "Asia/Tokyo"),
        ("London", "Europe/London"),
        ("India", "Asia/Kolkata"),
        ("France", "Europe/Paris"),
        ("South Korea", "Asia/Seoul"),
        ("United Kingdom", "Europe/London"),
        ("Singapore", "Asia/Singapore"),
        ("Vietnam", "Asia/Ho_Chi_Minh"),
        ("Thailand", "Asia/Bangkok"),
        ("Pacific Time", "America/Los_Angeles"),
        ("Pacific Daylight Time", "America/Los_Angeles"),
        ("Tokyo Standard Time", "Asia/Tokyo"),
        ("AUS Eastern Standard Time", "Australia/Sydney"),
        ("British Summer Time", "Europe/London"),
        ("São Paulo", "America/Sao_Paulo"),
        ("UTC+0", "UTC"),
        ("GMT-0", "UTC"),
        ("+00:00", "UTC"),
    ],
)
def test_resolve_timezone_accepts_iana_aliases_cities_and_zero_offsets(raw: str, expected: str) -> None:
    assert resolve_timezone(raw_timezone=raw) == expected


@pytest.mark.parametrize("abbr", ["CST", "IST", "BST", "AST", "cst", "ist"])
def test_resolve_timezone_rejects_ambiguous_abbreviations_with_suggestions(abbr: str) -> None:
    with pytest.raises(InvalidTimezoneError) as exc_info:
        resolve_timezone(raw_timezone=abbr)
    err = exc_info.value
    assert err.code is TimezoneErrorCode.AMBIGUOUS
    assert err.context.raw_value == abbr
    assert len(err.context.suggestions) >= 2


@pytest.mark.parametrize(
    ("raw_offset", "expected_candidate"),
    [
        ("UTC-8", "America/Los_Angeles"),
        ("GMT+9", "Asia/Tokyo"),
        ("+05:30", "Asia/Kolkata"),
        ("-05:00", "America/New_York"),
    ],
)
def test_resolve_timezone_rejects_nonzero_offsets_with_matching_zone_suggestions(
    raw_offset: str,
    expected_candidate: str,
) -> None:
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    with pytest.raises(InvalidTimezoneError) as exc_info:
        resolve_timezone(raw_timezone=raw_offset, curr_time=winter)
    err = exc_info.value
    assert err.code is TimezoneErrorCode.OFFSET_NOT_SUPPORTED
    assert err.context.raw_value == raw_offset
    assert expected_candidate in err.context.suggestions


@pytest.mark.parametrize(
    ("typo", "expected_suggestion"),
    [
        ("America/Los_Angele", "America/Los_Angeles"),
        ("Tokoy", "Asia/Tokyo"),
        ("Londn", "Europe/London"),
        ("New Yrok", "America/New_York"),
    ],
)
def test_resolve_timezone_suggests_fuzzy_matches_for_typos(typo: str, expected_suggestion: str) -> None:
    with pytest.raises(InvalidTimezoneError) as exc_info:
        resolve_timezone(raw_timezone=typo)
    err = exc_info.value
    assert err.code is TimezoneErrorCode.NOT_FOUND
    assert expected_suggestion in err.context.suggestions


def test_resolve_timezone_error_cases() -> None:
    for missing in (None, "", "   "):
        with pytest.raises(InvalidTimezoneError) as exc_info:
            resolve_timezone(raw_timezone=missing)
        assert exc_info.value.code is TimezoneErrorCode.MISSING

    too_long = "a" * (MAX_TIMEZONE_INPUT_LENGTH + 1)
    with pytest.raises(InvalidTimezoneError) as exc_info:
        resolve_timezone(raw_timezone=too_long)
    assert exc_info.value.code is TimezoneErrorCode.TOO_LONG
    assert exc_info.value.context.max_length == MAX_TIMEZONE_INPUT_LENGTH

    for bad in ("Factory", "localtime", "zzzzzznotazone"):
        with pytest.raises(InvalidTimezoneError) as exc_info:
            resolve_timezone(raw_timezone=bad)
        assert exc_info.value.code is TimezoneErrorCode.NOT_FOUND
    assert exc_info.value.context.suggestions == ()


def test_search_timezones_ranks_popular_aliases_cities_offsets_and_typos() -> None:
    winter = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

    popular = search_timezones(query="", curr_time=winter)
    assert len(popular) == MAX_TIMEZONE_AUTOCOMPLETE_RESULTS
    assert [item.iana for item in popular] == list(POPULAR_TIMEZONES)

    clamped = search_timezones(query="", limit=5, curr_time=winter)
    assert len(clamped) == 5

    pst_results = [item.iana for item in search_timezones(query="PST", limit=5, curr_time=winter)]
    assert pst_results[0] == "America/Los_Angeles"

    cst_results = [item.iana for item in search_timezones(query="CST", limit=5, curr_time=winter)]
    assert cst_results[:3] == ["America/Chicago", "Asia/Shanghai", "America/Havana"]

    ist_results = [item.iana for item in search_timezones(query="IST", limit=5, curr_time=winter)]
    assert ist_results[:3] == ["Asia/Kolkata", "Europe/Dublin", "Asia/Jerusalem"]

    tokyo_results = [item.iana for item in search_timezones(query="Tokyo", limit=5, curr_time=winter)]
    assert "Asia/Tokyo" in tokyo_results

    seattle_results = [item.iana for item in search_timezones(query="Seattle", limit=5, curr_time=winter)]
    assert seattle_results[0] == "America/Los_Angeles"

    pacific_results = [item.iana for item in search_timezones(query="Pacific", limit=10, curr_time=winter)]
    assert "America/Los_Angeles" in pacific_results
    assert len(pacific_results) == len(set(pacific_results))

    offset_results = [item.iana for item in search_timezones(query="UTC-8", limit=5, curr_time=winter)]
    assert offset_results[0] == "America/Los_Angeles"

    typo_results = [item.iana for item in search_timezones(query="los angele", limit=5, curr_time=winter)]
    assert typo_results[0] == "America/Los_Angeles"

    assert search_timezones(query="zzzzzznotazone", limit=5, curr_time=winter) == []


def test_deprecated_iana_links_excluded_from_catalog_and_offset_suggestions() -> None:
    catalog = _get_catalog()
    for canonical_key in (
        "europe/kyiv",
        "asia/kolkata",
        "america/argentina/buenos_aires",
        "asia/ho_chi_minh",
        "america/nuuk",
        "asia/yangon",
    ):
        assert canonical_key in catalog.by_iana_lower

    for deprecated, expected_target in (
        ("america/ensenada", "America/Tijuana"),
        ("america/santa_isabel", "America/Tijuana"),
        ("europe/kiev", "Europe/Kyiv"),
        ("asia/calcutta", "Asia/Kolkata"),
        ("america/buenos_aires", "America/Argentina/Buenos_Aires"),
        ("asia/saigon", "Asia/Ho_Chi_Minh"),
        ("america/godthab", "America/Nuuk"),
        ("asia/rangoon", "Asia/Yangon"),
    ):
        assert deprecated not in catalog.by_iana_lower
        assert catalog.legacy_aliases[deprecated] == expected_target

    winter = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    with pytest.raises(InvalidTimezoneError) as exc_info:
        resolve_timezone(raw_timezone="UTC-8", curr_time=winter)
    suggestions = exc_info.value.context.suggestions
    assert "America/Los_Angeles" in suggestions
    assert "America/Vancouver" in suggestions
    assert "America/Ensenada" not in suggestions
    assert "America/Santa_Isabel" not in suggestions


def test_catalog_keeps_available_side_canonical_when_alias_target_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    import domain.timezone as tz_mod

    def _fake_get_global(name: str) -> dict[str, object]:
        if name == "zone_aliases":
            return {"Europe/Kyiv": "Europe/Kiev"}
        return {}

    tz_mod._get_catalog.cache_clear()
    try:
        monkeypatch.setattr(tz_mod, "available_timezones", lambda: {"Europe/Kyiv", "UTC"})
        monkeypatch.setattr(tz_mod, "get_global", _fake_get_global)

        catalog = tz_mod._get_catalog()
        assert catalog.by_iana_lower["europe/kyiv"] == "Europe/Kyiv"
        assert catalog.legacy_aliases["europe/kiev"] == "Europe/Kyiv"
        assert tz_mod.resolve_timezone(raw_timezone="Europe/Kiev") == "Europe/Kyiv"
    finally:
        tz_mod._get_catalog.cache_clear()


def test_curated_and_babel_aliases_and_popular_zones_are_valid_non_excluded_zoneinfo() -> None:
    catalog = _get_catalog()
    targets: set[str] = set(POPULAR_TIMEZONES)
    targets.update(_CUSTOM_TIMEZONE_ALIASES.values())
    targets.update(_POSIX_IANA_OVERRIDES.values())
    targets.update(catalog.aliases.values())
    targets.update(catalog.legacy_aliases.values())
    for group in _AMBIGUOUS_ABBREVIATIONS.values():
        targets.update(group)

    for iana in targets:
        assert iana not in EXCLUDED_IANA_TIMEZONES
        ZoneInfo(iana)
