"""Unit tests for `services.rotation_v2.overrides.common`."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from services.availability.errors import AvailabilityError
from services.rotation_v2.overrides import common as common_mod
from services.rotation_v2.overrides.common import (
    group_block_spans,
    has_open_imminent_block,
    load_actor_timezone_if_needed,
)
from tests.services.rotation_v2.shift_fakes import make_block, make_slot, utc_at


def test_group_block_spans_merges_contiguous_blocks_and_splits_gaps_or_users():
    rot_id = uuid4()
    team_id = uuid4()
    slot_a = make_slot(rot_id, team_id, "Top")
    slot_b = make_slot(rot_id, team_id, "Bottom")
    slot_meta = {
        slot_a.id: ("ch19", slot_a),
        slot_b.id: ("ch20", slot_b),
    }

    assert group_block_spans(blocks=(), slot_meta=slot_meta) == ()

    blocks = (
        make_block(rot_id, slot_b.id, 20, utc_at(8, 0)),
        make_block(rot_id, slot_a.id, 10, utc_at(8, 30)),
        make_block(rot_id, slot_a.id, 10, utc_at(8, 0)),
        make_block(rot_id, slot_a.id, 30, utc_at(9, 0)),
        make_block(rot_id, slot_a.id, 10, utc_at(10, 0)),
    )
    spans = group_block_spans(blocks=blocks, slot_meta=slot_meta)

    assert [
        (s.team_name, s.slot_id, s.slot_name, s.user_id, s.start_utc, s.end_utc, s.block_count) for s in spans
    ] == sorted(
        [
            ("ch19", slot_a.id, "Top", 10, utc_at(8, 0), utc_at(9, 0), 2),
            ("ch19", slot_a.id, "Top", 30, utc_at(9, 0), utc_at(9, 30), 1),
            ("ch19", slot_a.id, "Top", 10, utc_at(10, 0), utc_at(10, 30), 1),
            ("ch20", slot_b.id, "Bottom", 20, utc_at(8, 0), utc_at(8, 30), 1),
        ],
        key=lambda item: (item[1], item[4]),
    )

    # Missing slot metadata falls back to empty names instead of crashing.
    unknown_slot_block = make_block(rot_id, uuid4(), 10, utc_at(11, 0))
    unknown_spans = group_block_spans(blocks=(unknown_slot_block,), slot_meta={})
    assert len(unknown_spans) == 1
    assert unknown_spans[0].team_name == ""
    assert unknown_spans[0].slot_name == ""


def test_has_open_imminent_block():
    rot_id = uuid4()
    slot_id = uuid4()
    current = utc_at(8, 0)
    imminent_end = utc_at(9, 0)

    # Empty or inverted window always returns False.
    assert has_open_imminent_block(slot_map={}, current_block=current, imminent_end=current) is False
    assert has_open_imminent_block(slot_map={}, current_block=imminent_end, imminent_end=current) is False

    full_map = {
        utc_at(8, 0): make_block(rot_id, slot_id, 10, utc_at(8, 0)),
        utc_at(8, 30): make_block(rot_id, slot_id, 10, utc_at(8, 30)),
    }
    assert has_open_imminent_block(slot_map=full_map, current_block=current, imminent_end=imminent_end) is False

    partial_map = {utc_at(8, 0): make_block(rot_id, slot_id, 10, utc_at(8, 0))}
    assert has_open_imminent_block(slot_map=partial_map, current_block=current, imminent_end=imminent_end) is True


async def test_load_actor_timezone_if_needed(monkeypatch: pytest.MonkeyPatch):
    tz_mock = AsyncMock(return_value=SimpleNamespace(timezone=None))
    monkeypatch.setattr(common_mod, "get_user_settings", tz_mock)

    # Non-wall-clock inputs skip querying user settings entirely.
    result = await load_actor_timezone_if_needed(
        actor_user_id=1,
        raw_when="now",
        raw_duration="1h",
        action="slot_assign",
        use_cache=True,
    )
    assert result is None
    tz_mock.assert_not_awaited()

    # Wall-clock inputs without a configured timezone raise AvailabilityError.
    with pytest.raises(AvailabilityError):
        await load_actor_timezone_if_needed(
            actor_user_id=1,
            raw_when="10:00",
            raw_duration=None,
            action="slot_assign",
            use_cache=False,
        )
    tz_mock.assert_awaited_once_with(user_id=1, use_cache=False)

    # Configured timezone is returned directly.
    tz_mock.return_value = SimpleNamespace(timezone="America/New_York")
    tz = await load_actor_timezone_if_needed(
        actor_user_id=1,
        raw_when=None,
        raw_duration="until 12:00",
        action="slot_unassign",
        use_cache=True,
    )
    assert tz == "America/New_York"
