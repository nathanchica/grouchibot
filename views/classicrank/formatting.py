from datetime import datetime

from data.common.validators import ensure_utc_datetime
from services.classicrank.constants import CLASSICRANK_SITE_URL


def format_classicrank_source_footer(*, timestamp: datetime, include_time: bool = True) -> str:
    """Formats the clickable ClassicRank source attribution line with a UTC timestamp or date."""
    utc_timestamp = ensure_utc_datetime(timestamp)
    checked_at = utc_timestamp.strftime("%Y-%m-%d %H:%M UTC") if include_time else utc_timestamp.strftime("%Y-%m-%d")
    return f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) ({checked_at})"
