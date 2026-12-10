from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class ClassicRankCharacter:
    """Normalized character record returned by the ClassicRank API."""

    world: str
    name: str
    display_name: str
    level: int
    job: str | None
    job_tier: int | None
    job_tier_label: str | None
    family: str | None
    fame: int
    overall_rank: int | None
    job_rank: int | None
    fame_rank: int | None
    photo_url: str | None
    verified: bool | None
    last_checked: datetime | None
    level_updated: datetime | None
    profile_url: str | None


@dataclass(frozen=True, slots=True)
class ClassicRankBatchResult:
    """Batch character lookup result from the ClassicRank API."""

    characters: tuple[ClassicRankCharacter, ...]
    source_as_of: datetime | None = None
