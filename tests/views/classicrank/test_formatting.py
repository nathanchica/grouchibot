from datetime import UTC, datetime, timedelta, timezone

from services.classicrank.constants import CLASSICRANK_SITE_URL
from views.classicrank.formatting import format_classicrank_source_footer


def test_format_classicrank_source_footer_default_includes_time() -> None:
    timestamp = datetime(2026, 12, 31, 1, 5, 0, tzinfo=UTC)
    assert format_classicrank_source_footer(timestamp=timestamp) == (
        f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-31 01:05 UTC)"
    )


def test_format_classicrank_source_footer_date_only_converts_to_utc() -> None:
    # 2026-12-30 20:00 EST (UTC-5) corresponds to 2026-12-31 01:00 UTC.
    est_timestamp = datetime(2026, 12, 30, 20, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert format_classicrank_source_footer(timestamp=est_timestamp, include_time=False) == (
        f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-31)"
    )
    assert format_classicrank_source_footer(timestamp=est_timestamp, include_time=True) == (
        f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-31 01:00 UTC)"
    )
