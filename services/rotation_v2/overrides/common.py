"""Shared DTOs and helpers for rotation v2 leader override services."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from data.common.validators import ensure_utc_datetime
from data.rotation_v2.grid import BLOCK_STEP
from data.rotation_v2.types import RotationBlockRecord, RotationSlotRecord
from data.user_settings.queries import get_user_settings
from services.availability.errors import AvailabilityError
from services.rotation_v2.grid import iter_30m_blocks
from services.rotation_v2.shift_helpers import needs_timezone_for_cover_inputs


@dataclass(frozen=True, slots=True)
class DisplacedShiftSpan:
    """Contiguous block span belonging to one user that was displaced, affected, or removed."""

    team_name: str
    slot_id: UUID
    slot_name: str
    user_id: int
    start_utc: datetime
    end_utc: datetime
    block_count: int


def group_block_spans(
    *,
    blocks: Sequence[RotationBlockRecord],
    slot_meta: Mapping[UUID, tuple[str, RotationSlotRecord]],
) -> tuple[DisplacedShiftSpan, ...]:
    """Groups contiguous blocks per `(slot_id, user_id)` in deterministic chronological order."""
    if not blocks:
        return ()
    ordered = sorted(
        blocks,
        key=lambda item: (item.slot_id, ensure_utc_datetime(item.block_start_utc)),
    )
    spans: list[DisplacedShiftSpan] = []
    curr_slot_id = ordered[0].slot_id
    curr_user_id = ordered[0].user_id
    curr_start = ensure_utc_datetime(ordered[0].block_start_utc)
    curr_end = curr_start + BLOCK_STEP
    curr_count = 1

    def _flush() -> None:
        meta = slot_meta.get(curr_slot_id)
        team_name = meta[0] if meta is not None else ""
        slot_name = meta[1].name if meta is not None else ""
        spans.append(
            DisplacedShiftSpan(
                team_name=team_name,
                slot_id=curr_slot_id,
                slot_name=slot_name,
                user_id=curr_user_id,
                start_utc=curr_start,
                end_utc=curr_end,
                block_count=curr_count,
            )
        )

    for block in ordered[1:]:
        block_start = ensure_utc_datetime(block.block_start_utc)
        # Merge adjacent 30-minute ticks when the same player stays on the same slot.
        if block.slot_id == curr_slot_id and block.user_id == curr_user_id and block_start == curr_end:
            curr_end += BLOCK_STEP
            curr_count += 1
            continue
        _flush()
        curr_slot_id = block.slot_id
        curr_user_id = block.user_id
        curr_start = block_start
        curr_end = block_start + BLOCK_STEP
        curr_count = 1

    _flush()
    return tuple(spans)


def has_open_imminent_block(
    *,
    slot_map: Mapping[datetime, RotationBlockRecord],
    current_block: datetime,
    imminent_end: datetime,
) -> bool:
    """Returns True when any block inside `[current_block, imminent_end)` is open."""
    if imminent_end <= current_block:
        return False
    return any(tick not in slot_map for tick in iter_30m_blocks(start_utc=current_block, end_utc=imminent_end))


async def load_actor_timezone_if_needed(
    *,
    actor_user_id: int,
    raw_when: str | None,
    raw_duration: str | None,
    action: str,
    use_cache: bool,
) -> str | None:
    """Fetches `actor_user_id`'s timezone only when wall-clock inputs require it."""
    if not needs_timezone_for_cover_inputs(raw_when=raw_when, raw_duration=raw_duration):
        return None
    settings = await get_user_settings(user_id=actor_user_id, use_cache=use_cache)
    if settings.timezone is None:
        raise AvailabilityError.timezone_required(user_id=actor_user_id, action=action)
    return settings.timezone
