import io
from unittest.mock import AsyncMock, patch

import discord
import pytest
from PIL import Image

from tests.views.helpers import rgba_pixel
from views.card_image import (
    COLOR_CARD_ROW_EVEN,
    COLOR_CARD_ROW_ODD,
    COLOR_CARD_TEXT_MUTED,
    COLOR_CARD_TEXT_PRIMARY,
    load_card_font,
)
from views.classicrank.levelup_image import (
    DAILY_LEVELUP_AVATAR_SIZE,
    DAILY_LEVELUP_BOTTOM_PADDING,
    DAILY_LEVELUP_IMAGE_WIDTH,
    DAILY_LEVELUP_PAGE_SIZE,
    DAILY_LEVELUP_ROW_HEIGHT,
    DAILY_LEVELUP_TOP_ACCENT_HEIGHT,
    DAILY_LEVELUP_TOP_PADDING,
    DailyLevelUpRow,
    build_daily_levelup_filename,
    build_daily_levelup_image_file,
    fit_levelup_name_parts,
    render_daily_levelup_png,
)


def _make_avatar_image(
    *,
    color: tuple[int, int, int, int] = (20, 180, 240, 255),
    size: tuple[int, int] = (DAILY_LEVELUP_AVATAR_SIZE, DAILY_LEVELUP_AVATAR_SIZE),
    mode: str = "RGBA",
) -> Image.Image:
    return Image.new(mode, size, color)


def _make_row(
    *,
    user_id: int = 101,
    display_name: str = "Alice",
    char_name: str = "NightLord",
    old_level: int = 50,
    new_level: int = 53,
    avatar_urls: tuple[str, ...] = (),
) -> DailyLevelUpRow:
    return DailyLevelUpRow(
        user_id=user_id,
        display_name=display_name,
        char_name=char_name,
        old_level=old_level,
        new_level=new_level,
        avatar_urls=avatar_urls,
    )


def test_render_daily_levelup_png_validates_row_bounds() -> None:
    with pytest.raises(ValueError, match="rows must not be empty"):
        render_daily_levelup_png(rows=[])

    too_many = [_make_row(user_id=idx, char_name=f"Char{idx}") for idx in range(1, DAILY_LEVELUP_PAGE_SIZE + 2)]
    with pytest.raises(ValueError, match="at most 15"):
        render_daily_levelup_png(rows=too_many)


def test_render_daily_levelup_png_dimensions_and_layout_for_1_and_15_rows() -> None:
    rows_top = DAILY_LEVELUP_TOP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING

    single_row = [_make_row(user_id=101, display_name="Alice", char_name="Alice", old_level=50, new_level=53)]
    single_png = render_daily_levelup_png(
        rows=single_row,
        avatars={"101": _make_avatar_image(color=(220, 60, 60, 255), size=(64, 64), mode="RGB")},
        embed_color=0x112233,
    )
    expected_single_height = rows_top + DAILY_LEVELUP_ROW_HEIGHT + DAILY_LEVELUP_BOTTOM_PADDING
    with Image.open(io.BytesIO(single_png)) as rendered_single:
        assert rendered_single.mode == "RGBA"
        assert rendered_single.size == (DAILY_LEVELUP_IMAGE_WIDTH, expected_single_height)
        # Outer corners are transparent due to the rounded card mask.
        assert rgba_pixel(rendered_single, x=0, y=0)[3] == 0
        assert rgba_pixel(rendered_single, x=DAILY_LEVELUP_IMAGE_WIDTH - 1, y=expected_single_height - 1)[3] == 0
        # Top accent bar uses the server's embed color.
        assert rendered_single.getpixel((DAILY_LEVELUP_IMAGE_WIDTH // 2, 2)) == (0x11, 0x22, 0x33, 255)
        # Provided RGB avatar was resized and composited inside the 36px circle.
        avatar_x = 24 + DAILY_LEVELUP_AVATAR_SIZE // 2
        assert rgba_pixel(rendered_single, x=avatar_x, y=rows_top + 26)[:3] == (220, 60, 60)
        # Right column renders muted `50 ->` to the left of bright bold `53`.
        row_mid_y = rows_top + 26
        assert any(
            rendered_single.getpixel((x, y)) == COLOR_CARD_TEXT_PRIMARY
            for x in range(660, 697)
            for y in range(row_mid_y - 12, row_mid_y + 12)
        )
        assert any(
            rendered_single.getpixel((x, y)) == COLOR_CARD_TEXT_MUTED
            for x in range(600, 668)
            for y in range(row_mid_y - 12, row_mid_y + 12)
        )

    fifteen_rows = [
        _make_row(
            user_id=200 + (idx // 2),
            display_name=f"Member{idx // 2}",
            char_name=f"Hero{idx}",
            old_level=100 + idx,
            new_level=101 + idx,
        )
        for idx in range(DAILY_LEVELUP_PAGE_SIZE)
    ]
    fifteen_png = render_daily_levelup_png(
        rows=fifteen_rows,
        avatars={"200": _make_avatar_image(color=(40, 210, 110, 255))},
        embed_color=0xABCDEF,
    )
    expected_fifteen_height = (
        rows_top + DAILY_LEVELUP_PAGE_SIZE * DAILY_LEVELUP_ROW_HEIGHT + DAILY_LEVELUP_BOTTOM_PADDING
    )
    with Image.open(io.BytesIO(fifteen_png)) as rendered_fifteen:
        assert rendered_fifteen.mode == "RGBA"
        assert rendered_fifteen.size == (DAILY_LEVELUP_IMAGE_WIDTH, expected_fifteen_height)
        # Alternating even/odd row backgrounds on rows 0 and 1.
        assert rendered_fifteen.getpixel((12, rows_top + 10)) == COLOR_CARD_ROW_EVEN
        assert rendered_fifteen.getpixel((12, rows_top + DAILY_LEVELUP_ROW_HEIGHT + 10)) == COLOR_CARD_ROW_ODD
        # Multi-character user shares fetched avatar across rows 0 and 1.
        avatar_x = 24 + DAILY_LEVELUP_AVATAR_SIZE // 2
        row1_y = rows_top + DAILY_LEVELUP_ROW_HEIGHT + 26
        assert rgba_pixel(rendered_fifteen, x=avatar_x, y=rows_top + 26)[:3] == (40, 210, 110)
        assert rgba_pixel(rendered_fifteen, x=avatar_x, y=row1_y)[:3] == (40, 210, 110)
        # Row 2 without an avatar gets an opaque fallback silhouette badge.
        row2_avatar_center = (avatar_x, rows_top + 2 * DAILY_LEVELUP_ROW_HEIGHT + 26)
        assert rgba_pixel(rendered_fifteen, x=row2_avatar_center[0], y=row2_avatar_center[1])[3] == 255


def test_fit_levelup_name_parts_truncation_and_identical_names() -> None:
    display_font = load_card_font(size=20, bold=True)
    char_font = load_card_font(size=19, bold=False)

    # Identical display and character names always render both.
    assert fit_levelup_name_parts(
        user_id=1,
        display_name="Alice",
        char_name="Alice",
        display_font=display_font,
        char_font=char_font,
        max_width=468,
    ) == ("Alice", " (Alice)")

    # Whitespace/newlines normalize cleanly and blank names fall back safely.
    assert fit_levelup_name_parts(
        user_id=77,
        display_name="   ",
        char_name="  Hero\nOne ",
        display_font=display_font,
        char_font=char_font,
        max_width=468,
    ) == ("User 77", " (Hero One)")

    # Long display_name truncates with `...` while keeping `(<char_name>)` completely intact.
    fitted_display, char_suffix = fit_levelup_name_parts(
        user_id=2,
        display_name="VeryLongDiscordServerDisplayNameThatMustTruncateCleanly",
        char_name="NightLord99",
        display_font=display_font,
        char_font=char_font,
        max_width=468,
    )
    assert fitted_display.endswith("...")
    assert char_suffix == " (NightLord99)"
    assert display_font.getlength(fitted_display) + char_font.getlength(char_suffix) <= 468

    # Adversarial ultra-long char_name truncates safely without exceeding max_width.
    fitted_disp_extreme, fitted_char_extreme = fit_levelup_name_parts(
        user_id=3,
        display_name="ExtremelyLongDisplayNameHere",
        char_name="W" * 50,
        display_font=display_font,
        char_font=char_font,
        max_width=240,
    )
    assert fitted_disp_extreme.endswith("...")
    assert fitted_char_extreme.endswith("...)")
    assert display_font.getlength(fitted_disp_extreme) + char_font.getlength(fitted_char_extreme) <= 240

    # Rendered PNG keeps truncated text clear of the gutter between names and levels.
    png_bytes = render_daily_levelup_png(
        rows=[
            _make_row(
                user_id=10,
                display_name="VeryLongDiscordServerDisplayNameThatMustTruncateCleanlyInCard",
                char_name="ArchMageIL",
                old_level=19999999,
                new_level=20000000,
            )
        ]
    )
    rows_top = DAILY_LEVELUP_TOP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING
    with Image.open(io.BytesIO(png_bytes)) as rendered:
        for y in range(rows_top + 6, rows_top + DAILY_LEVELUP_ROW_HEIGHT - 6):
            assert rendered.getpixel((548, y)) == COLOR_CARD_ROW_EVEN


def test_build_daily_levelup_filename_validation() -> None:
    with pytest.raises(ValueError, match="page must be non-negative"):
        build_daily_levelup_filename(page=-1)

    assert build_daily_levelup_filename() == "daily_levelups_p1.png"
    assert build_daily_levelup_filename(page=0) == "daily_levelups_p1.png"
    assert build_daily_levelup_filename(page=1) == "daily_levelups_p2.png"


async def test_build_daily_levelup_image_file_fetches_deduped_avatars_and_handles_failures() -> None:
    with pytest.raises(ValueError, match="page must be non-negative"):
        await build_daily_levelup_image_file(rows=[], page=-1)
    too_many = [_make_row(user_id=idx, char_name=f"Char{idx}") for idx in range(DAILY_LEVELUP_PAGE_SIZE + 1)]
    with pytest.raises(ValueError, match="at most 15"):
        await build_daily_levelup_image_file(rows=too_many)

    assert await build_daily_levelup_image_file(rows=[]) is None

    rows = [
        _make_row(
            user_id=101,
            display_name="Alice",
            char_name="Mage",
            old_level=50,
            new_level=51,
            avatar_urls=("https://cdn.example/alice.png", "https://cdn.example/default.png"),
        ),
        _make_row(
            user_id=101,
            display_name="Alice",
            char_name="Bishop",
            old_level=120,
            new_level=121,
            avatar_urls=("https://cdn.example/alice.png", "https://cdn.example/default.png"),
        ),
        _make_row(
            user_id=202,
            display_name="Bob",
            char_name="Hero",
            old_level=80,
            new_level=82,
            avatar_urls=(),
        ),
    ]

    fetched_urls: dict[str, tuple[str, ...]] = {}

    async def fake_fetch_avatars(*, avatar_urls_by_key, size: int):
        fetched_urls.update(avatar_urls_by_key)
        assert size == DAILY_LEVELUP_AVATAR_SIZE
        return {"101": _make_avatar_image(color=(250, 70, 70, 255))}

    with patch("views.classicrank.levelup_image.fetch_circular_avatars", side_effect=fake_fetch_avatars):
        file_obj = await build_daily_levelup_image_file(
            rows=rows,
            embed_color=0x2ECC71,
            page=1,
        )

    assert fetched_urls == {
        "101": ("https://cdn.example/alice.png", "https://cdn.example/default.png"),
    }
    assert isinstance(file_obj, discord.File)
    assert file_obj.filename == "daily_levelups_p2.png"
    assert isinstance(file_obj.fp, io.BytesIO)
    with Image.open(file_obj.fp) as img:
        assert img.size == (
            DAILY_LEVELUP_IMAGE_WIDTH,
            DAILY_LEVELUP_TOP_ACCENT_HEIGHT
            + DAILY_LEVELUP_TOP_PADDING
            + 3 * DAILY_LEVELUP_ROW_HEIGHT
            + DAILY_LEVELUP_BOTTOM_PADDING,
        )

    # Custom filename overrides default page-based filename.
    with patch("views.classicrank.levelup_image.fetch_circular_avatars", new=AsyncMock(return_value={})):
        custom_file = await build_daily_levelup_image_file(rows=rows[:1], filename="preview.png")
    assert isinstance(custom_file, discord.File)
    assert custom_file.filename == "preview.png"

    # Avatar fetch failure still renders a valid PNG using fallback silhouette badges.
    with patch(
        "views.classicrank.levelup_image.fetch_circular_avatars",
        new=AsyncMock(side_effect=RuntimeError("CDN timeout")),
    ):
        fallback_file = await build_daily_levelup_image_file(rows=rows)
    assert isinstance(fallback_file, discord.File)
    assert isinstance(fallback_file.fp, io.BytesIO)
    with Image.open(fallback_file.fp) as fallback_img:
        assert fallback_img.size[0] == DAILY_LEVELUP_IMAGE_WIDTH

    # Render failure returns None cleanly instead of raising.
    with (
        patch("views.classicrank.levelup_image.fetch_circular_avatars", new=AsyncMock(return_value={})),
        patch(
            "views.classicrank.levelup_image.asyncio.to_thread",
            new=AsyncMock(side_effect=RuntimeError("Pillow error")),
        ),
    ):
        assert await build_daily_levelup_image_file(rows=rows) is None
