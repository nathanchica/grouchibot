from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class ClassicRankCharacterUpsertInput:
    """Validated-to-be data-layer payload for upserting a ClassicRank character snapshot."""

    world: str
    name: str
    display_name: str
    level: int
    fame: int
    job: str | None = None
    job_tier: int | None = None
    job_tier_label: str | None = None
    family: str | None = None
    overall_rank: int | None = None
    job_rank: int | None = None
    fame_rank: int | None = None
    photo_url: str | None = None
    verified: bool | None = None
    last_checked: datetime | None = None
    level_updated: datetime | None = None
    profile_url: str | None = None
    source_as_of: datetime | None = None
