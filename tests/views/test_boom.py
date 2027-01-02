import io
from pathlib import Path
from typing import Any, get_args
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from PIL import Image

from utils.avatars import AVATAR_MAX_ASSET_SIZE
from utils.mentions import UserMentionErrorReason
from views.boom import (
    BOOM_AVATAR_SIZE,
    BOOM_IMAGE_FILENAME,
    BOOM_OVERLAY_MAX_SIZE,
    BOOM_OVERLAY_PATH,
    _load_boom_overlay,
    _render_boom_avatar_png,
    build_boom_avatar_file,
    format_boom_member_not_found,
    format_boom_parse_error,
)


def _write_overlay(
    *,
    path: Path,
    canvas_size: tuple[int, int],
    box: tuple[int, int, int, int] | None,
    color: tuple[int, int, int, int] = (255, 255, 0, 255),
) -> Path:
    img = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
    if box is not None:
        left, top, right, bottom = box
        for x in range(left, right):
            for y in range(top, bottom):
                img.putpixel((x, y), color)
    img.save(path, format="PNG")
    return path


def test_format_boom_parse_error_covers_all_reasons():
    reasons = get_args(UserMentionErrorReason)
    assert set(reasons) == {"missing", "role", "mass_mention", "multiple", "too_many", "invalid_trailing"}

    assert format_boom_parse_error(reason="missing") == "Please mention a user to boom (Usage: `boom @user`)."
    assert format_boom_parse_error(reason="role") == "You cannot boom a role! Please mention a user instead."
    assert (
        format_boom_parse_error(reason="mass_mention")
        == "You cannot boom `@everyone` or `@here`! Please mention a user instead."
    )
    assert format_boom_parse_error(reason="multiple") == "Please mention only one user to boom (Usage: `boom @user`)."
    assert format_boom_parse_error(reason="too_many") == "Please mention only one user to boom (Usage: `boom @user`)."
    assert format_boom_parse_error(reason="invalid_trailing") == "Usage: `boom @user`"


def test_format_boom_member_not_found():
    assert format_boom_member_not_found(user_id=123456) == "Could not find server member <@123456>."


def test_render_boom_avatar_png_with_bundled_asset_preserves_aspect_and_centers():
    overlay = _load_boom_overlay(overlay_path=BOOM_OVERLAY_PATH, max_size=BOOM_OVERLAY_MAX_SIZE)
    assert overlay.size == (240, 57)

    with Image.open(BOOM_OVERLAY_PATH) as raw_overlay:
        bbox = raw_overlay.convert("RGBA").getchannel("A").getbbox()
    assert bbox is not None
    raw_aspect = (bbox[2] - bbox[0]) / (bbox[3] - bbox[1])
    scaled_aspect = overlay.width / overlay.height
    assert abs(scaled_aspect - raw_aspect) < 0.05

    base_color = (20, 140, 220, 255)
    avatar = Image.new("RGBA", (BOOM_AVATAR_SIZE, BOOM_AVATAR_SIZE), base_color)
    png_bytes = _render_boom_avatar_png(avatar=avatar)

    # Caller's Image object must not be mutated.
    assert avatar.getpixel((BOOM_AVATAR_SIZE // 2, BOOM_AVATAR_SIZE // 2)) == base_color

    with Image.open(io.BytesIO(png_bytes)) as rendered:
        assert rendered.mode == "RGBA"
        assert rendered.size == (BOOM_AVATAR_SIZE, BOOM_AVATAR_SIZE)
        # Outer margins remain pure avatar color while the centered banner alters pixels in the middle band.
        assert rendered.getpixel((0, 0)) == base_color
        assert rendered.getpixel((BOOM_AVATAR_SIZE - 1, BOOM_AVATAR_SIZE - 1)) == base_color
        assert rendered.getpixel((BOOM_AVATAR_SIZE // 2, 50)) == base_color
        assert rendered.getpixel((BOOM_AVATAR_SIZE // 2, BOOM_AVATAR_SIZE - 50)) == base_color
        assert rendered.getpixel((3, BOOM_AVATAR_SIZE // 2)) == base_color
        assert rendered.getpixel((BOOM_AVATAR_SIZE - 4, BOOM_AVATAR_SIZE // 2)) == base_color
        assert rendered.getpixel((BOOM_AVATAR_SIZE // 2, BOOM_AVATAR_SIZE // 2)) != base_color


def test_render_boom_avatar_png_handles_synthetic_wide_tall_and_transparent_overlays(tmp_path: Path):
    base_color = (10, 20, 30, 255)
    overlay_color = (250, 220, 0, 255)
    avatar = Image.new("RGBA", (100, 100), base_color)

    # Wide overlay padded heavily at the bottom should trim padding and center vertically.
    wide_path = _write_overlay(
        path=tmp_path / "wide.png",
        canvas_size=(200, 150),
        box=(20, 10, 180, 50),
        color=overlay_color,
    )
    wide_png = _render_boom_avatar_png(avatar=avatar, overlay_path=wide_path, max_overlay_size=80)
    with Image.open(io.BytesIO(wide_png)) as rendered:
        # 160x40 scaled to max 80 -> 80x20 centered at (10, 40)..(89, 59).
        assert rendered.getpixel((10, 40)) == overlay_color
        assert rendered.getpixel((89, 59)) == overlay_color
        assert rendered.getpixel((9, 50)) == base_color
        assert rendered.getpixel((90, 50)) == base_color
        assert rendered.getpixel((50, 39)) == base_color
        assert rendered.getpixel((50, 60)) == base_color

    # Tall overlay scales proportionally by height instead of stretching horizontally.
    tall_path = _write_overlay(
        path=tmp_path / "tall.png",
        canvas_size=(100, 200),
        box=(25, 0, 75, 200),
        color=overlay_color,
    )
    tall_png = _render_boom_avatar_png(avatar=avatar, overlay_path=tall_path, max_overlay_size=80)
    with Image.open(io.BytesIO(tall_png)) as rendered:
        # 50x200 scaled to max 80 -> 20x80 centered at (40, 10)..(59, 89).
        assert rendered.getpixel((40, 10)) == overlay_color
        assert rendered.getpixel((59, 89)) == overlay_color
        assert rendered.getpixel((39, 50)) == base_color
        assert rendered.getpixel((60, 50)) == base_color
        assert rendered.getpixel((50, 9)) == base_color
        assert rendered.getpixel((50, 90)) == base_color

    # Fully transparent overlay raises ValueError.
    empty_path = _write_overlay(path=tmp_path / "empty.png", canvas_size=(40, 40), box=None)
    with pytest.raises(ValueError, match="no visible pixels"):
        _render_boom_avatar_png(avatar=avatar, overlay_path=empty_path, max_overlay_size=20)

    with pytest.raises(ValueError, match=f"max_overlay_size must not exceed {AVATAR_MAX_ASSET_SIZE}"):
        _render_boom_avatar_png(avatar=avatar, max_overlay_size=AVATAR_MAX_ASSET_SIZE + 1)

    bad_overlay_sizes: tuple[Any, ...] = (20.5, float("nan"))
    for bad_overlay_size in bad_overlay_sizes:
        with pytest.raises(ValueError, match="max_overlay_size must be a positive integer"):
            _render_boom_avatar_png(avatar=avatar, max_overlay_size=bad_overlay_size)


async def test_build_boom_avatar_file_happy_path_and_failures(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    member = MagicMock(spec=discord.Member)
    avatar = Image.new("RGBA", (BOOM_AVATAR_SIZE, BOOM_AVATAR_SIZE), (50, 80, 120, 255))

    with patch("views.boom.fetch_member_avatar_image", new=AsyncMock(return_value=avatar)):
        result = await build_boom_avatar_file(member=member)

    assert isinstance(result, discord.File)
    assert result.filename == BOOM_IMAGE_FILENAME
    assert isinstance(result.fp, io.BytesIO)
    assert result.fp.tell() == 0
    with Image.open(result.fp) as rendered:
        assert rendered.size == (BOOM_AVATAR_SIZE, BOOM_AVATAR_SIZE)

    with patch("views.boom.fetch_member_avatar_image", new=AsyncMock(return_value=None)):
        assert await build_boom_avatar_file(member=member) is None

    with (
        caplog.at_level("ERROR", logger="views.boom"),
        patch("views.boom.fetch_member_avatar_image", new=AsyncMock(return_value=avatar)),
    ):
        assert await build_boom_avatar_file(member=member, overlay_path=tmp_path / "missing.png") is None
    assert any(
        record.levelname == "ERROR" and "Failed to render boom avatar image" in record.message
        for record in caplog.records
    )

    with patch("views.boom.fetch_member_avatar_image", new=AsyncMock()) as mock_fetch:
        bad_sizes: tuple[Any, ...] = (0, -1, True, 128.5, float("nan"))
        for bad_size in bad_sizes:
            with pytest.raises(ValueError, match="avatar_size must be a positive integer"):
                await build_boom_avatar_file(member=member, avatar_size=bad_size)
            with pytest.raises(ValueError, match="max_overlay_size must be a positive integer"):
                await build_boom_avatar_file(member=member, max_overlay_size=bad_size)
        with pytest.raises(ValueError, match=f"avatar_size must not exceed {AVATAR_MAX_ASSET_SIZE}"):
            await build_boom_avatar_file(member=member, avatar_size=AVATAR_MAX_ASSET_SIZE + 1)
        with pytest.raises(ValueError, match=f"max_overlay_size must not exceed {AVATAR_MAX_ASSET_SIZE}"):
            await build_boom_avatar_file(
                member=member,
                avatar_size=AVATAR_MAX_ASSET_SIZE,
                max_overlay_size=AVATAR_MAX_ASSET_SIZE + 1,
            )
        with pytest.raises(ValueError, match="must not exceed avatar_size"):
            await build_boom_avatar_file(member=member, avatar_size=128, max_overlay_size=200)
    mock_fetch.assert_not_awaited()
