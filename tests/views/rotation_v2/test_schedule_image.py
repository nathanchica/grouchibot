"""Tests for `views/rotation_v2/schedule_image.py`."""

import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from data.rotation_v2.constants import RotationStatus
from services.rotation_v2.queries import RotationScheduleSlotRow, RotationScheduleViewResult
from tests.views.rotation_v2.helpers import BASE_NOW, make_schedule_result, make_slot, make_team
from views.rotation_v2.schedule_image import (
    SCHEDULE_IMAGE_WIDTH,
    build_rotation_schedule_payload,
    build_schedule_filename,
    render_rotation_schedule_png,
    resolve_schedule_player_labels,
)


def _assert_valid_png(data: bytes) -> Image.Image:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(io.BytesIO(data))
    assert img.mode == "RGBA"
    assert img.width == SCHEDULE_IMAGE_WIDTH
    assert img.height > 100
    return img


def test_render_running_schedule_png():
    result = make_schedule_result(status=RotationStatus.RUNNING)
    png = render_rotation_schedule_png(
        result=result,
        player_labels={10: "Alice", 20: "Bob", 30: "Charlie"},
        timezone="UTC",
    )
    img = _assert_valid_png(png)
    # Confirm canvas actually drew opaque interior pixels.
    pixel = img.getpixel((SCHEDULE_IMAGE_WIDTH // 2, img.height // 2))
    assert isinstance(pixel, tuple) and pixel[3] == 255


def test_render_stopped_schedule_with_long_seed_and_unicode():
    base = make_schedule_result(status=RotationStatus.STOPPED)
    assert base.selected_team is not None
    long_seed_slot = make_slot(
        rotation_id=base.rotation.id,
        team_id=base.selected_team.id,
        name="★ Top Platform 長い名前",
        sort_order=0,
        seeded_user_id=10,
        seeded_block_count=36,
    )
    open_slot = make_slot(
        rotation_id=base.rotation.id,
        team_id=base.selected_team.id,
        name="Bottom",
        sort_order=1,
    )
    updated = make_schedule_result(status=RotationStatus.STOPPED)

    custom = RotationScheduleViewResult(
        rotation=updated.rotation,
        teams=(make_team(rotation_id=updated.rotation.id, name="Team ★"),),
        selected_team=updated.selected_team,
        window_start_utc=updated.window_start_utc,
        window_end_utc=updated.window_end_utc,
        now_utc=BASE_NOW,
        rows=(
            RotationScheduleSlotRow(slot=long_seed_slot, runs=(), open_gaps=base.rows[0].open_gaps),
            RotationScheduleSlotRow(slot=open_slot, runs=(), open_gaps=base.rows[1].open_gaps),
        ),
    )
    png = render_rotation_schedule_png(
        result=custom,
        player_labels={10: "Player★漢字"},
        timezone="America/Los_Angeles",
    )
    _assert_valid_png(png)


def test_render_half_hour_timezone_and_midnight_rollover():
    start = datetime(2026, 12, 27, 20, 0, tzinfo=UTC)
    result = make_schedule_result(
        status=RotationStatus.RUNNING,
        window_start_utc=start,
        window_end_utc=start + timedelta(hours=12),
        now_utc=start + timedelta(minutes=20),
    )
    png = render_rotation_schedule_png(
        result=result,
        player_labels={10: "Alice", 20: "Bob", 30: "Charlie"},
        timezone="Asia/Kolkata",
    )
    _assert_valid_png(png)


def test_build_schedule_filename_sanitizes_and_tracks_seq():
    assert build_schedule_filename(alias="Boss-1") == "rotation_schedule_boss-1.png"
    assert build_schedule_filename(alias="BAD! Alias", render_seq=3) == "rotation_schedule_bad_alias_3.png"


async def test_resolve_schedule_player_labels_precedence():
    result = make_schedule_result(status=RotationStatus.RUNNING)
    with (
        patch(
            "views.rotation_v2.schedule_image.get_first_user_characters",
            new=AsyncMock(return_value={10: SimpleNamespace(name="NightLord")}),
        ),
        patch(
            "views.rotation_v2.schedule_image.resolve_display_names",
            new=AsyncMock(return_value={"20": "BobDisplay"}),
        ),
    ):
        labels = await resolve_schedule_player_labels(
            result=result,
            guild=None,
            bot=None,
            existing={30: "CachedCharlie"},
        )
    assert labels == {
        10: "NightLord",
        20: "BobDisplay",
        30: "CachedCharlie",
    }


async def test_resolve_schedule_player_labels_handles_lookup_failures():
    result = make_schedule_result(status=RotationStatus.RUNNING)

    # Character lookup failure still falls back to Discord display names while keeping cached labels.
    with (
        patch(
            "views.rotation_v2.schedule_image.get_first_user_characters",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ),
        patch(
            "views.rotation_v2.schedule_image.resolve_display_names",
            new=AsyncMock(return_value={"10": "AliceDisplay", "20": "BobDisplay"}),
        ),
    ):
        char_fail_labels = await resolve_schedule_player_labels(
            result=result,
            guild=None,
            bot=None,
            existing={30: "CachedCharlie"},
        )
    assert char_fail_labels == {
        10: "AliceDisplay",
        20: "BobDisplay",
        30: "CachedCharlie",
    }

    # Failures in both lookups fall back to `User <id>` while keeping cached labels.
    with (
        patch(
            "views.rotation_v2.schedule_image.get_first_user_characters",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ),
        patch(
            "views.rotation_v2.schedule_image.resolve_display_names",
            new=AsyncMock(side_effect=RuntimeError("discord down")),
        ),
    ):
        both_fail_labels = await resolve_schedule_player_labels(
            result=result,
            guild=None,
            bot=None,
            existing={30: "CachedCharlie"},
        )
    assert both_fail_labels == {
        10: "User 10",
        20: "User 20",
        30: "CachedCharlie",
    }


async def test_build_rotation_schedule_payload_success_and_fallbacks():
    running = make_schedule_result(status=RotationStatus.RUNNING)
    payload = await build_rotation_schedule_payload(
        result=running,
        player_labels={10: "Alice", 20: "Bob", 30: "Charlie"},
        timezone="UTC",
        render_seq=2,
    )
    assert payload.embed is None
    assert payload.file is not None
    assert payload.file.filename == "rotation_schedule_boss_2.png"

    # Empty slots fall back cleanly to an embed.
    empty = make_schedule_result(status=RotationStatus.RUNNING, include_slots=False)
    empty_payload = await build_rotation_schedule_payload(result=empty, player_labels={})
    assert empty_payload.file is None
    assert empty_payload.embed is not None

    # Renderer exception falls back cleanly to an embed instead of raising.
    with patch("views.rotation_v2.schedule_image.render_rotation_schedule_png", side_effect=RuntimeError("boom")):
        fallback = await build_rotation_schedule_payload(result=running, player_labels={10: "Alice"})
    assert fallback.file is None
    assert fallback.embed is not None
