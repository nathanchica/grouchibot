from typing import Final

from data.classicrank.constants import (
    CLASSICRANK_CHARACTER_NAME_MAX_LENGTH as CLASSICRANK_CHARACTER_NAME_MAX_LENGTH,
)
from data.classicrank.constants import (
    CLASSICRANK_DEFAULT_WORLD as CLASSICRANK_DEFAULT_WORLD,
)

CLASSICRANK_BASE_URL: Final[str] = "https://classicrank.com/api/v1"
CLASSICRANK_SITE_URL: Final[str] = "https://classicrank.com"

CLASSICRANK_API_KEY_ENV_VAR: Final[str] = "CLASSICRANK_API_KEY"
CLASSICRANK_USER_AGENT_ENV_VAR: Final[str] = "CLASSICRANK_USER_AGENT"
DEFAULT_CLASSICRANK_USER_AGENT: Final[str] = "grouchibot/1.0 (+https://classicrank.com; Discord bot)"

CLASSICRANK_DEFAULT_TIMEOUT_SECONDS: Final[float] = 10.0
CLASSICRANK_MAX_RESPONSE_BYTES: Final[int] = 4 * 1024 * 1024
CLASSICRANK_MAX_ERROR_BODY_BYTES: Final[int] = 16 * 1024
CLASSICRANK_RESPONSE_CHUNK_SIZE: Final[int] = 64 * 1024

CLASSICRANK_FREE_BATCH_LIMIT: Final[int] = 20
CLASSICRANK_PARTNER_BATCH_LIMIT: Final[int] = 300
CLASSICRANK_GUILD_CLOSE_MATCHES_MAX: Final[int] = 5
CLASSICRANK_BATCH_QUERY_MAX_BYTES: Final[int] = 6144
CLASSICRANK_BATCH_CHUNK_DELAY_SECONDS: Final[float] = 1.0
CLASSICRANK_LIST_SOURCE_FOOTER: Final[str] = f"-# Character info source: [ClassicRank]({CLASSICRANK_SITE_URL})"
CLASSICRANK_SNAPSHOT_TTL_SECONDS: Final[int] = 900
CLASSICRANK_NEGATIVE_CACHE_TTL_SECONDS: Final[int] = 120
CLASSICRANK_NEGATIVE_CACHE_MAXSIZE: Final[int] = 2048

CLASSICRANK_BATCH_FIELDS: Final[tuple[str, ...]] = (
    "name",
    "display_name",
    "level",
    "job",
    "job_tier",
    "job_tier_label",
    "family",
    "fame",
    "overall_rank",
    "job_rank",
    "fame_rank",
    "photo",
    "verified",
    "last_checked",
    "level_updated",
    "profile_url",
)
CLASSICRANK_KEYED_BATCH_FIELDS: Final[tuple[str, ...]] = (*CLASSICRANK_BATCH_FIELDS, "guild")
