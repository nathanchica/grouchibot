import io
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from PIL import Image

from data.fame.types import UserFameTotalEntry, UserFameTotalsPage
from tests.views.helpers import rgba_pixel
from utils.user import ResolvedUserProfile
from views.card_image import clear_card_font_caches, load_card_font, load_font
from views.fame import board_image as board_image_module
from views.fame.board_image import (
    FAME_BOARD_AVATAR_SIZE,
    FAME_BOARD_BOTTOM_PADDING,
    FAME_BOARD_HEADER_HEIGHT,
    FAME_BOARD_IMAGE_WIDTH,
    FAME_BOARD_ROW_HEIGHT,
    FAME_BOARD_TITLE_HEIGHT,
    FAME_BOARD_TOP_ACCENT_HEIGHT,
    FameBoardPayload,
    _extract_fallback_initial,
    _truncate_text_to_width,
    build_fame_board_filename,
    build_fame_board_image_file,
    build_fame_board_payload,
    render_fame_board_png,
)


def _make_avatar_image(
    *,
    color: tuple[int, int, int, int] = (20, 180, 240, 255),
    size: tuple[int, int] = (FAME_BOARD_AVATAR_SIZE, FAME_BOARD_AVATAR_SIZE),
    mode: str = "RGBA",
) -> Image.Image:
    return Image.new(mode, size, color)


def _make_guild(*, name: str, icon_url: str) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.name = name
    icon = MagicMock(spec=discord.Asset)
    icon.url = icon_url
    guild.icon = icon
    return guild


def test_render_fame_board_png_validates_inputs_and_renders_title_icon_avatars_and_corners() -> None:
    with pytest.raises(ValueError, match="entries must not be empty"):
        render_fame_board_png(entries=[])

    entries = [
        UserFameTotalEntry(user_id=101, total_fame=1_234_567_890, delta=42),
        UserFameTotalEntry(user_id=102, total_fame=250, delta=-12),
        UserFameTotalEntry(user_id=103, total_fame=-15, delta=0),
        UserFameTotalEntry(user_id=104, total_fame=10, delta=1_000_000),
    ]
    with pytest.raises(ValueError, match="start_rank must be positive"):
        render_fame_board_png(entries=entries, start_rank=0)
    with pytest.raises(ValueError, match="page must be non-negative"):
        render_fame_board_png(entries=entries, page=-1)
    with pytest.raises(ValueError, match="total_pages must be positive"):
        render_fame_board_png(entries=entries, total_pages=0)

    avatars = {
        "101": _make_avatar_image(color=(255, 40, 40, 255), size=(64, 64), mode="RGB"),
        "102": _make_avatar_image(color=(40, 220, 90, 255)),
    }
    display_names = {
        "101": "VeryLongDisplayNameThatMustBeTruncatedCleanlyWithAnEllipsisInTheBoardTable",
        "102": "  Bob\nTwo  ",
        "103": "日本語",
    }
    guild_icon = _make_avatar_image(color=(90, 140, 255, 255), size=(64, 64), mode="RGB")
    png_bytes = render_fame_board_png(
        entries=entries,
        display_names=display_names,
        avatars=avatars,
        embed_color=0x112233,
        start_rank=1,
        guild_name="VeryLongServerNameThatTruncatesCleanlyNextToPageLabel",
        guild_icon=guild_icon,
        page=0,
        total_pages=3,
    )

    rows_top = FAME_BOARD_TOP_ACCENT_HEIGHT + FAME_BOARD_TITLE_HEIGHT + FAME_BOARD_HEADER_HEIGHT
    expected_height = rows_top + len(entries) * FAME_BOARD_ROW_HEIGHT + FAME_BOARD_BOTTOM_PADDING
    with Image.open(io.BytesIO(png_bytes)) as rendered:
        assert rendered.mode == "RGBA"
        assert rendered.size == (FAME_BOARD_IMAGE_WIDTH, expected_height)
        # Outer corners are transparent due to rounded card mask
        assert rgba_pixel(rendered, x=0, y=0)[3] == 0
        assert rgba_pixel(rendered, x=FAME_BOARD_IMAGE_WIDTH - 1, y=0)[3] == 0
        assert rgba_pixel(rendered, x=0, y=expected_height - 1)[3] == 0
        assert rgba_pixel(rendered, x=FAME_BOARD_IMAGE_WIDTH - 1, y=expected_height - 1)[3] == 0
        # Top accent bar center pixel uses server embed color
        assert rgba_pixel(rendered, x=FAME_BOARD_IMAGE_WIDTH // 2, y=2) == (0x11, 0x22, 0x33, 255)
        # Guild icon composited into title banner
        icon_center = (
            22 + FAME_BOARD_AVATAR_SIZE // 2,
            FAME_BOARD_TOP_ACCENT_HEIGHT + FAME_BOARD_TITLE_HEIGHT // 2,
        )
        assert rgba_pixel(rendered, x=icon_center[0], y=icon_center[1])[:3] == (90, 140, 255)
        # First two avatars were composited (including RGB resize path for #101)
        row0_avatar_center = (76 + FAME_BOARD_AVATAR_SIZE // 2, rows_top + 28)
        row1_avatar_center = (76 + FAME_BOARD_AVATAR_SIZE // 2, rows_top + FAME_BOARD_ROW_HEIGHT + 28)
        assert rgba_pixel(rendered, x=row0_avatar_center[0], y=row0_avatar_center[1])[:3] == (255, 40, 40)
        assert rgba_pixel(rendered, x=row1_avatar_center[0], y=row1_avatar_center[1])[:3] == (40, 220, 90)
        # Row 2 had no avatar -> opaque fallback circular badge
        row2_avatar_edge = (76 + 6, rows_top + 2 * FAME_BOARD_ROW_HEIGHT + 19)
        assert rgba_pixel(rendered, x=row2_avatar_edge[0], y=row2_avatar_edge[1])[3] == 255
        # No triangle drawn left of delta text; green/red pixels appear inside the delta text region
        pos_font = load_card_font(size=21, bold=True)
        pos_width = pos_font.getlength("+42")
        pos_row_y = rows_top + 28
        pos_left_of_text_x = round(696 - pos_width) - 10
        assert rgba_pixel(rendered, x=pos_left_of_text_x, y=pos_row_y) == rgba_pixel(rendered, x=12, y=pos_row_y)
        pos_text_bbox = (round(696 - pos_width), pos_row_y - 10, 696, pos_row_y + 10)
        assert any(
            rgba_pixel(rendered, x=x, y=y)[:3] == (87, 227, 137)
            for x in range(pos_text_bbox[0], pos_text_bbox[2])
            for y in range(pos_text_bbox[1], pos_text_bbox[3])
        )

        neg_width = pos_font.getlength("-12")
        neg_row_y = rows_top + FAME_BOARD_ROW_HEIGHT + 28
        neg_left_of_text_x = round(696 - neg_width) - 10
        assert rgba_pixel(rendered, x=neg_left_of_text_x, y=neg_row_y) == rgba_pixel(rendered, x=12, y=neg_row_y)
        neg_text_bbox = (round(696 - neg_width), neg_row_y - 10, 696, neg_row_y + 10)
        assert any(
            rgba_pixel(rendered, x=x, y=y)[:3] == (245, 115, 123)
            for x in range(neg_text_bbox[0], neg_text_bbox[2])
            for y in range(neg_text_bbox[1], neg_text_bbox[3])
        )

        zero_row_bg_x = 696 - 40
        zero_row_y = rows_top + 2 * FAME_BOARD_ROW_HEIGHT + 14
        assert rgba_pixel(rendered, x=zero_row_bg_x, y=zero_row_y) == rgba_pixel(rendered, x=12, y=zero_row_y)
        assert rgba_pixel(rendered, x=12, y=rows_top + 10)[:3] == (26, 35, 52)

    # Without guild icon or multi-page indicator, title banner renders cleanly without icon background
    no_icon_png = render_fame_board_png(
        entries=entries[:1],
        display_names=display_names,
        guild_name=None,
        guild_icon=None,
        page=0,
        total_pages=1,
    )
    with Image.open(io.BytesIO(no_icon_png)) as rendered_no_icon:
        no_icon_x = 22 + FAME_BOARD_AVATAR_SIZE // 2
        no_icon_y = FAME_BOARD_TOP_ACCENT_HEIGHT + 8
        assert rgba_pixel(rendered_no_icon, x=no_icon_x, y=no_icon_y)[:3] == (16, 22, 34)


def test_font_fallback_truncation_and_fallback_initial_helpers() -> None:
    clear_card_font_caches()
    rubik_font = load_card_font(size=22, bold=True)
    assert getattr(rubik_font, "getname", lambda: ("", ""))()[0] == "Rubik"

    # Small-caps display name and all-emoji/invisible username fallbacks render cleanly on the fame board.
    with patch.object(
        board_image_module,
        "_build_fallback_avatar",
        wraps=board_image_module._build_fallback_avatar,
    ) as fallback_avatar_spy:
        unicode_png = render_fame_board_png(
            entries=[
                UserFameTotalEntry(user_id=1, total_fame=10, delta=2),
                UserFameTotalEntry(user_id=2, total_fame=5, delta=0),
                UserFameTotalEntry(user_id=3, total_fame=1, delta=0),
            ],
            display_names={"1": "ᴍᴏᴄʜɪɴᴜᴛꜱ | ꜱᴇʀᴇɴɪᴛʏ ᵕ̈", "2": "🌸✨", "3": "\u200b"},
            fallback_names={"2": "sakura_user", "3": "invisible_user"},
        )
    assert unicode_png.startswith(b"\x89PNG\r\n\x1a\n")
    assert fallback_avatar_spy.call_args_list[1].kwargs["display_name"] == "sakura_user"
    assert fallback_avatar_spy.call_args_list[2].kwargs["display_name"] == "invisible_user"

    fallback_font = load_font(
        size=18,
        bold=True,
        bundled_font_path=Path("/nonexistent/Rubik.ttf"),
        bold_candidates=("nonexistent-bold.ttf",),
        regular_candidates=("nonexistent-regular.ttf",),
    )
    assert fallback_font is not None

    with patch.object(board_image_module, "load_card_font", return_value=fallback_font):
        rendered_with_fallback = render_fame_board_png(
            entries=[UserFameTotalEntry(user_id=55, total_fame=100, delta=3)],
            display_names={"55": "Alice"},
            start_rank=1200,
        )
        assert len(rendered_with_fallback) > 0

    font = load_card_font(size=20, bold=True)
    truncated = _truncate_text_to_width(text="A" * 80, font=font, max_width=100)
    assert truncated.endswith("…")
    assert font.getlength(truncated) <= 100
    assert _truncate_text_to_width(text="Short", font=font, max_width=300) == "Short"
    assert _truncate_text_to_width(text="ABC", font=font, max_width=1) == ""

    assert _extract_fallback_initial(display_name="***bob") == "B"
    assert _extract_fallback_initial(display_name="日本語") == "?"


def test_build_fame_board_filename_validation_and_sequence() -> None:
    with pytest.raises(ValueError, match="page must be non-negative"):
        build_fame_board_filename(page=-1)
    with pytest.raises(ValueError, match="render_seq must be non-negative"):
        build_fame_board_filename(page=0, render_seq=-1)

    assert build_fame_board_filename(page=0) == "fame_board_p1.png"
    assert build_fame_board_filename(page=2, render_seq=0) == "fame_board_p3.png"
    assert build_fame_board_filename(page=1, render_seq=3) == "fame_board_p2_3.png"


async def test_build_fame_board_image_file_fetches_guild_icon_and_handles_errors() -> None:
    with pytest.raises(ValueError, match="page_size must be positive"):
        await build_fame_board_image_file(entries=[], page_size=0)
    with pytest.raises(ValueError, match="page must be non-negative"):
        await build_fame_board_image_file(entries=[], page=-1)
    with pytest.raises(ValueError, match="total_pages must be positive"):
        await build_fame_board_image_file(entries=[], total_pages=0)

    assert await build_fame_board_image_file(entries=[]) is None

    entry = UserFameTotalEntry(user_id=200, total_fame=15, delta=4)
    profiles = {"200": ResolvedUserProfile(display_name="Alice", avatar_urls=("https://cdn.example/a.png",))}
    guild = _make_guild(name="Grouchi Resort", icon_url="https://cdn.example/guild.png")

    fetched_urls: dict[str, tuple[str, ...]] = {}

    async def fake_fetch_avatars(*, avatar_urls_by_key, size: int):
        fetched_urls.update(avatar_urls_by_key)
        assert size == FAME_BOARD_AVATAR_SIZE
        return {
            "200": _make_avatar_image(color=(250, 50, 50, 255)),
            "__guild_icon__": _make_avatar_image(color=(50, 120, 250, 255)),
        }

    with patch("views.fame.board_image.fetch_circular_avatars", side_effect=fake_fetch_avatars):
        file_obj = await build_fame_board_image_file(
            entries=[entry],
            profiles=profiles,
            embed_color=0xABCDEF,
            page=0,
            page_size=10,
            total_pages=2,
            guild=guild,
            filename="custom.png",
        )
    assert fetched_urls == {
        "200": ("https://cdn.example/a.png",),
        "__guild_icon__": ("https://cdn.example/guild.png",),
    }
    assert isinstance(file_obj, discord.File)
    assert file_obj.filename == "custom.png"
    assert isinstance(file_obj.fp, io.BytesIO)
    with Image.open(file_obj.fp) as img:
        assert img.size[0] == FAME_BOARD_IMAGE_WIDTH

    # Avatar fetch failure still renders board graphic with fallback initials badge
    with patch("views.fame.board_image.fetch_circular_avatars", new=AsyncMock(side_effect=RuntimeError("CDN down"))):
        fallback_avatar_file = await build_fame_board_image_file(
            entries=[entry],
            profiles=profiles,
            guild=guild,
        )
    assert isinstance(fallback_avatar_file, discord.File)

    # Render crash returns None cleanly
    with (
        patch("views.fame.board_image.fetch_circular_avatars", new=AsyncMock(return_value={})),
        patch("views.fame.board_image.asyncio.to_thread", new=AsyncMock(side_effect=RuntimeError("Pillow failed"))),
    ):
        assert await build_fame_board_image_file(entries=[entry], profiles=profiles) is None


async def test_build_fame_board_payload_returns_standalone_file_or_fallback_embed() -> None:
    guild = _make_guild(name="Test Guild", icon_url="https://cdn.example/guild.png")
    empty_page = UserFameTotalsPage(entries=(), page=0, page_size=10, total_count=0, total_pages=1)

    empty_payload = await build_fame_board_payload(
        board_page=empty_page,
        embed_color=0x112233,
        guild=guild,
    )
    assert isinstance(empty_payload, FameBoardPayload)
    assert empty_payload.file is None
    assert empty_payload.embed is not None
    assert empty_payload.embed.description == "No fame has been recorded in this server yet."

    populated_page = UserFameTotalsPage(
        entries=(UserFameTotalEntry(user_id=333, total_fame=25, delta=5),),
        page=1,
        page_size=10,
        total_count=11,
        total_pages=2,
    )
    profiles = {"333": ResolvedUserProfile(display_name="Bob", avatar_urls=("https://cdn.example/bob.png",))}

    with patch("views.fame.board_image.fetch_circular_avatars", new=AsyncMock(return_value={})):
        image_payload = await build_fame_board_payload(
            board_page=populated_page,
            profiles=profiles,
            embed_color=0x223344,
            guild=guild,
            render_seq=2,
        )
    assert image_payload.embed is None
    assert image_payload.file is not None
    assert image_payload.file.filename == "fame_board_p2_2.png"

    with patch("views.fame.board_image.build_fame_board_image_file", new=AsyncMock(return_value=None)):
        fallback_payload = await build_fame_board_payload(
            board_page=populated_page,
            profiles=profiles,
            embed_color=0x223344,
            guild=guild,
        )
    assert fallback_payload.file is None
    assert fallback_payload.embed is not None
    assert fallback_payload.embed.fields[0].value is not None
    assert "[Bob](https://discord.com/users/333)" in fallback_payload.embed.fields[0].value
