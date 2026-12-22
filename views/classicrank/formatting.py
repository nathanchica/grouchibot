from datetime import datetime

from data.common.validators import ensure_utc_datetime
from services.classicrank.constants import CLASSICRANK_SITE_URL


def format_classicrank_source_footer(*, timestamp: datetime) -> str:
    """Formats the clickable ClassicRank source attribution line with a UTC timestamp."""
    checked_at = ensure_utc_datetime(timestamp).strftime("%Y-%m-%d %H:%M UTC")
    return f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) ({checked_at})"
