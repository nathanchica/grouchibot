from typing import Final

CLASSICRANK_BASE_URL: Final[str] = "https://classicrank.com/api/v1"
CLASSICRANK_SITE_URL: Final[str] = "https://classicrank.com"
CLASSICRANK_DEFAULT_WORLD: Final[str] = "windia"

CLASSICRANK_API_KEY_ENV_VAR: Final[str] = "CLASSICRANK_API_KEY"
CLASSICRANK_USER_AGENT_ENV_VAR: Final[str] = "CLASSICRANK_USER_AGENT"
DEFAULT_CLASSICRANK_USER_AGENT: Final[str] = "grouchibot/1.0 (+https://classicrank.com; Discord bot)"

CLASSICRANK_DEFAULT_TIMEOUT_SECONDS: Final[float] = 10.0
CLASSICRANK_MAX_RESPONSE_BYTES: Final[int] = 1 * 1024 * 1024
CLASSICRANK_RESPONSE_CHUNK_SIZE: Final[int] = 64 * 1024

CLASSICRANK_NAME_MAX_LENGTH: Final[int] = 25
CLASSICRANK_FREE_BATCH_LIMIT: Final[int] = 20
CLASSICRANK_CACHE_TTL_SECONDS: Final[int] = 900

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
