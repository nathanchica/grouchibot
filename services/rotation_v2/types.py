"""Service-layer derived types for rotation v2."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.rotation_v2.constants import RotationBlockSource, RotationBlockState
from data.rotation_v2.grid import BLOCK_STEP, require_30m_grid


@dataclass(frozen=True, slots=True)
class RotationShiftRun:
    """Contiguous derived same-state run of back-to-back 30-minute blocks for one player on one slot."""

    rotation_id: UUID
    slot_id: UUID
    user_id: int
    start_utc: datetime
    end_utc: datetime
    state: RotationBlockState
    sources: tuple[RotationBlockSource, ...]

    def __post_init__(self) -> None:
        """Validates non-empty `sources` and 30-minute UTC grid bounds.

        Initial confirmation for `claim`/`seed` blocks is enforced at creation time by services
        so mid-shift cover splits can revert returning tails to `unconfirmed` for check-ins.
        """
        if not self.sources:
            raise ValueError("sources must not be empty")

        # Normalize both boundaries to aware UTC :00/:30 ticks so block_count never floors a malformed span.
        start_utc = require_30m_grid(value=self.start_utc, field_name="start_utc")
        end_utc = require_30m_grid(value=self.end_utc, field_name="end_utc")
        if end_utc <= start_utc:
            raise ValueError("end_utc must be after start_utc")
        object.__setattr__(self, "start_utc", start_utc)
        object.__setattr__(self, "end_utc", end_utc)

    @property
    def block_count(self) -> int:
        """Returns the number of 30-minute blocks covered by this contiguous run."""
        return (self.end_utc - self.start_utc) // BLOCK_STEP
