from dataclasses import dataclass
from datetime import datetime

from data.common.validators import normalize_nfc_name_key


@dataclass(frozen=True, slots=True)
class ClassicRankCharacter:
    """Normalized character snapshot from the ClassicRank API."""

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
    guild_name: str | None = None

    @property
    def normalized_name(self) -> str:
        """Returns the case-insensitive NFC-normalized lookup key for `name`."""
        return normalize_nfc_name_key(name=self.name)
