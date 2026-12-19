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
        """Validates enum compatibility and 30-minute UTC grid bounds without imposing the 18-hour policy cap."""
        # Reject raw strings and empty/mutable sources before checking source-to-state rules.
        if not isinstance(self.state, RotationBlockState):
            raise ValueError("state must be a RotationBlockState value")
        if not isinstance(self.sources, tuple) or not self.sources:
            raise ValueError("sources must be a non-empty tuple of RotationBlockSource values")
        for source in self.sources:
            if not isinstance(source, RotationBlockSource):
                raise ValueError("sources must contain only RotationBlockSource values")
            # Claimed and pre-seeded blocks are locked immediately and cannot belong to an unconfirmed run.
            if (
                source in (RotationBlockSource.CLAIM, RotationBlockSource.SEED)
                and self.state is RotationBlockState.UNCONFIRMED
            ):
                raise ValueError(f"Block with source '{source.value}' cannot have state 'unconfirmed'")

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
