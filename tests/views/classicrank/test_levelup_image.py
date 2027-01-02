import io
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord
import pytest
from PIL import Image

from domain.daily_levelup.models import DailyLevelUpRow
from tests.views.helpers import rgba_pixel
from views.card_image import (
    COLOR_CARD_HEADER_BG,
    COLOR_CARD_HEADER_BORDER,
    COLOR_CARD_ROW_EVEN,
    COLOR_CARD_ROW_ODD,
    COLOR_CARD_TEXT_MUTED,
    COLOR_CARD_TEXT_PRIMARY,
    load_card_font_stack,
)
from views.classicrank import levelup_image
from views.classicrank.levelup_image import (
    COLOR_LEVELUP_STREAK_TEXT,
    DAILY_LEVELUP_ACCENT_HEIGHT,
    DAILY_LEVELUP_AVATAR_SIZE,
    DAILY_LEVELUP_BOTTOM_PADDING,
    DAILY_LEVELUP_IMAGE_WIDTH,
    DAILY_LEVELUP_PAGE_SIZE,
    DAILY_LEVELUP_ROW_HEIGHT,
    DAILY_LEVELUP_SINGLE_COL_MAX_ROWS,
    DAILY_LEVELUP_TOP_PADDING,
    DAILY_LEVELUP_TWO_COL_AVATAR_SIZE,
    DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH,
    DAILY_LEVELUP_TWO_COL_ROW_HEIGHT,
    DailyLevelUpAccentEdge,
    build_daily_levelup_filename,
    build_daily_levelup_image_file,
    clear_levelup_image_caches,
    fit_levelup_name_parts,
    format_levelup_streak_label,
    render_daily_levelup_png,
    resolve_levelup_accent_edge,
    resolve_levelup_column_count,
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
    fallback_name: str | None = None,
    streak_days: int = 0,
) -> DailyLevelUpRow:
    return DailyLevelUpRow(
        user_id=user_id,
        display_name=display_name,
        char_name=char_name,
        old_level=old_level,
        new_level=new_level,
        avatar_urls=avatar_urls,
        fallback_name=fallback_name,
        streak_days=streak_days,
    )


def test_render_daily_levelup_png_validates_row_bounds_and_columns() -> None:
    with pytest.raises(ValueError, match="rows must not be empty"):
        render_daily_levelup_png(rows=[])

    too_many = [_make_row(user_id=idx, char_name=f"Char{idx}") for idx in range(1, DAILY_LEVELUP_PAGE_SIZE + 2)]
    with pytest.raises(ValueError, match=f"at most {DAILY_LEVELUP_PAGE_SIZE}"):
        render_daily_levelup_png(rows=too_many)

    sixteen = [
        _make_row(user_id=idx, char_name=f"Char{idx}") for idx in range(1, DAILY_LEVELUP_SINGLE_COL_MAX_ROWS + 2)
    ]
    with pytest.raises(ValueError, match=f"single-column layout supports at most {DAILY_LEVELUP_SINGLE_COL_MAX_ROWS}"):
        render_daily_levelup_png(rows=sixteen, columns=1)

    with pytest.raises(ValueError, match="columns must be 1 or 2"):
        resolve_levelup_column_count(row_count=3, columns=3)  # type: ignore[arg-type]

    assert resolve_levelup_column_count(row_count=15) == 1
    assert resolve_levelup_column_count(row_count=16) == 2
    assert resolve_levelup_column_count(row_count=30) == 2
    assert resolve_levelup_column_count(row_count=15, columns=2) == 2


def test_resolve_levelup_accent_edge() -> None:
    with pytest.raises(ValueError, match="total_pages must be positive"):
        resolve_levelup_accent_edge(page=0, total_pages=0)
    with pytest.raises(ValueError, match="0 <= page < total_pages"):
        resolve_levelup_accent_edge(page=-1, total_pages=2)
    with pytest.raises(ValueError, match="0 <= page < total_pages"):
        resolve_levelup_accent_edge(page=2, total_pages=2)

    assert [resolve_levelup_accent_edge(page=i, total_pages=1) for i in range(1)] == [
        DailyLevelUpAccentEdge.TOP,
    ]
    assert [resolve_levelup_accent_edge(page=i, total_pages=2) for i in range(2)] == [
        DailyLevelUpAccentEdge.TOP,
        DailyLevelUpAccentEdge.BOTTOM,
    ]
    assert [resolve_levelup_accent_edge(page=i, total_pages=3) for i in range(3)] == [
        DailyLevelUpAccentEdge.TOP,
        DailyLevelUpAccentEdge.NONE,
        DailyLevelUpAccentEdge.BOTTOM,
    ]
    assert [resolve_levelup_accent_edge(page=i, total_pages=4) for i in range(4)] == [
        DailyLevelUpAccentEdge.TOP,
        DailyLevelUpAccentEdge.NONE,
        DailyLevelUpAccentEdge.NONE,
        DailyLevelUpAccentEdge.BOTTOM,
    ]


def test_render_daily_levelup_png_dimensions_and_layout_for_1_and_15_rows() -> None:
    rows_top = DAILY_LEVELUP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING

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
        for idx in range(DAILY_LEVELUP_SINGLE_COL_MAX_ROWS)
    ]
    fifteen_png = render_daily_levelup_png(
        rows=fifteen_rows,
        avatars={"200": _make_avatar_image(color=(40, 210, 110, 255))},
        embed_color=0xABCDEF,
    )
    expected_fifteen_height = (
        rows_top + DAILY_LEVELUP_SINGLE_COL_MAX_ROWS * DAILY_LEVELUP_ROW_HEIGHT + DAILY_LEVELUP_BOTTOM_PADDING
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


def test_render_daily_levelup_png_accent_edges() -> None:
    row = [_make_row(user_id=101, display_name="Alice", char_name="Alice", old_level=50, new_level=53)]
    avatar = {"101": _make_avatar_image(color=(220, 60, 60, 255), size=(64, 64), mode="RGB")}
    accent_color = 0x112233
    accent_rgba_expected = (0x11, 0x22, 0x33, 255)
    avatar_x = 24 + DAILY_LEVELUP_AVATAR_SIZE // 2

    # First/only card: accent bar along top edge only.
    top_png = render_daily_levelup_png(
        rows=row,
        avatars=avatar,
        embed_color=accent_color,
        accent_edge=DailyLevelUpAccentEdge.TOP,
    )
    top_rows_top = DAILY_LEVELUP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING
    top_height = top_rows_top + DAILY_LEVELUP_ROW_HEIGHT + DAILY_LEVELUP_BOTTOM_PADDING
    with Image.open(io.BytesIO(top_png)) as img:
        assert img.size == (DAILY_LEVELUP_IMAGE_WIDTH, top_height)
        assert rgba_pixel(img, x=0, y=0)[3] == 0
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH - 1, y=top_height - 1)[3] == 0
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH // 2, y=2) == accent_rgba_expected
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH // 2, y=top_height - 3) == COLOR_CARD_HEADER_BG
        assert rgba_pixel(img, x=avatar_x, y=top_rows_top + 26)[:3] == (220, 60, 60)

    # Middle card: no accent bar on either top or bottom edge.
    none_png = render_daily_levelup_png(
        rows=row,
        avatars=avatar,
        embed_color=accent_color,
        accent_edge=DailyLevelUpAccentEdge.NONE,
    )
    none_rows_top = DAILY_LEVELUP_TOP_PADDING
    none_height = none_rows_top + DAILY_LEVELUP_ROW_HEIGHT + DAILY_LEVELUP_BOTTOM_PADDING
    with Image.open(io.BytesIO(none_png)) as img:
        assert img.size == (DAILY_LEVELUP_IMAGE_WIDTH, none_height)
        assert rgba_pixel(img, x=0, y=0)[3] == 0
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH - 1, y=none_height - 1)[3] == 0
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH // 2, y=2) == COLOR_CARD_HEADER_BG
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH // 2, y=none_height - 3) == COLOR_CARD_HEADER_BG
        assert rgba_pixel(img, x=avatar_x, y=none_rows_top + 26)[:3] == (220, 60, 60)

    # Last card: accent bar along bottom edge only.
    bottom_png = render_daily_levelup_png(
        rows=row,
        avatars=avatar,
        embed_color=accent_color,
        accent_edge=DailyLevelUpAccentEdge.BOTTOM,
    )
    bottom_rows_top = DAILY_LEVELUP_TOP_PADDING
    bottom_height = (
        bottom_rows_top + DAILY_LEVELUP_ROW_HEIGHT + DAILY_LEVELUP_BOTTOM_PADDING + DAILY_LEVELUP_ACCENT_HEIGHT
    )
    with Image.open(io.BytesIO(bottom_png)) as img:
        assert img.size == (DAILY_LEVELUP_IMAGE_WIDTH, bottom_height)
        assert rgba_pixel(img, x=0, y=0)[3] == 0
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH - 1, y=bottom_height - 1)[3] == 0
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH // 2, y=2) == COLOR_CARD_HEADER_BG
        assert rgba_pixel(img, x=DAILY_LEVELUP_IMAGE_WIDTH // 2, y=bottom_height - 3) == accent_rgba_expected
        assert rgba_pixel(img, x=avatar_x, y=bottom_rows_top + 26)[:3] == (220, 60, 60)


def test_render_daily_levelup_png_two_column_layout_and_unicode_fallback() -> None:
    rows_top = DAILY_LEVELUP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING
    col_width = DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH // 2

    # 15 rows explicitly forced into 2 columns -> 8 visual rows with empty bottom-right slot.
    fifteen_rows = [
        _make_row(
            user_id=300 + idx,
            display_name="ᴍᴏᴄʜɪɴᴜᴛꜱ | ꜱᴇʀᴇɴɪᴛʏ ᵕ̈" if idx == 0 else ("🌸✨" if idx == 1 else f"Player{idx}"),
            char_name=f"Char{idx}",
            old_level=50 + idx,
            new_level=51 + idx,
            fallback_name="sakura_99" if idx == 1 else None,
        )
        for idx in range(15)
    ]
    two_col_png = render_daily_levelup_png(
        rows=fifteen_rows,
        avatars={
            "300": _make_avatar_image(color=(250, 90, 90, 255), size=(64, 64), mode="RGB"),
            "308": _make_avatar_image(color=(60, 200, 250, 255), size=(64, 64), mode="RGB"),
        },
        columns=2,
    )
    expected_height = rows_top + 8 * DAILY_LEVELUP_TWO_COL_ROW_HEIGHT + DAILY_LEVELUP_BOTTOM_PADDING
    with Image.open(io.BytesIO(two_col_png)) as img:
        assert img.size == (DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH, expected_height)
        # Center vertical column divider separates left and right columns.
        assert rgba_pixel(img, x=col_width, y=rows_top + 20) == COLOR_CARD_HEADER_BORDER
        # Left column row 0 (index 0) and right column row 0 (index 8) receive their respective 32px avatars.
        left_avatar_x = 20 + DAILY_LEVELUP_TWO_COL_AVATAR_SIZE // 2
        right_avatar_x = col_width + 20 + DAILY_LEVELUP_TWO_COL_AVATAR_SIZE // 2
        row0_mid_y = rows_top + DAILY_LEVELUP_TWO_COL_ROW_HEIGHT // 2
        assert rgba_pixel(img, x=left_avatar_x, y=row0_mid_y)[:3] == (250, 90, 90)
        assert rgba_pixel(img, x=right_avatar_x, y=row0_mid_y)[:3] == (60, 200, 250)
        # Bottom-right slot (row 7, col 1) stays cleanly shaded with no avatar drawn.
        last_row_mid_y = rows_top + 7 * DAILY_LEVELUP_TWO_COL_ROW_HEIGHT + DAILY_LEVELUP_TWO_COL_ROW_HEIGHT // 2
        assert rgba_pixel(img, x=right_avatar_x, y=last_row_mid_y) == COLOR_CARD_ROW_ODD

    # Auto mode switches to 2 columns at 16 entries (8 rows per column).
    sixteen_rows = [_make_row(user_id=400 + idx, char_name=f"Auto{idx}") for idx in range(16)]
    auto_png = render_daily_levelup_png(rows=sixteen_rows)
    with Image.open(io.BytesIO(auto_png)) as auto_img:
        assert auto_img.size == (DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH, expected_height)


def test_fit_levelup_name_parts_truncation_and_identical_names() -> None:
    display_font = load_card_font_stack(size=20, bold=True)
    char_font = load_card_font_stack(size=19, bold=False)

    # Identical display and character names always render both.
    assert fit_levelup_name_parts(
        user_id=1,
        display_name="Alice",
        char_name="Alice",
        display_font=display_font,
        char_font=char_font,
        max_width=468,
    ) == ("Alice", " (Alice)")

    # Unsupported all-emoji display name falls back to username when provided.
    assert fit_levelup_name_parts(
        user_id=9,
        display_name="🌸✨",
        char_name="Sakura",
        display_font=display_font,
        char_font=char_font,
        max_width=468,
        fallback_name="sakura_99",
    ) == ("sakura_99", " (Sakura)")

    # Invisible display name falls back to username instead of `User <id>` for both stack and plain measurers.
    assert fit_levelup_name_parts(
        user_id=42,
        display_name="\u200b",
        char_name="Hero",
        display_font=display_font,
        char_font=char_font,
        max_width=468,
        fallback_name="alice_user",
    ) == ("alice_user", " (Hero)")
    assert fit_levelup_name_parts(
        user_id=42,
        display_name="\u200b",
        char_name="Hero",
        display_font=display_font.primary_font,
        char_font=char_font.primary_font,
        max_width=468,
        fallback_name="alice_user",
    ) == ("alice_user", " (Hero)")

    # Small-caps display name with combining smiley is preserved intact when system DejaVu is installed.
    if Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf").is_file():
        assert fit_levelup_name_parts(
            user_id=10,
            display_name="ᴍᴏᴄʜɪɴᴜᴛꜱ | ꜱᴇʀᴇɴɪᴛʏ ᵕ̈",
            char_name="mochinuts",
            display_font=display_font,
            char_font=char_font,
            max_width=468,
        ) == ("ᴍᴏᴄʜɪɴᴜᴛꜱ | ꜱᴇʀᴇɴɪᴛʏ ᵕ̈", " (mochinuts)")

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
    rows_top = DAILY_LEVELUP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING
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
    with pytest.raises(ValueError, match=f"at most {DAILY_LEVELUP_PAGE_SIZE}"):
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
            DAILY_LEVELUP_ACCENT_HEIGHT
            + DAILY_LEVELUP_TOP_PADDING
            + 3 * DAILY_LEVELUP_ROW_HEIGHT
            + DAILY_LEVELUP_BOTTOM_PADDING,
        )

    # Custom filename overrides default page-based filename; explicit columns=2 fetches 32px avatars.
    fetched_sizes: list[int] = []

    async def fake_fetch_size(*, avatar_urls_by_key, size: int):
        fetched_sizes.append(size)
        return {}

    with patch("views.classicrank.levelup_image.fetch_circular_avatars", side_effect=fake_fetch_size):
        custom_file = await build_daily_levelup_image_file(
            rows=rows[:1],
            embed_color=0x33AAFF,
            filename="preview.png",
            columns=2,
            accent_edge=DailyLevelUpAccentEdge.BOTTOM,
        )
    assert fetched_sizes == [DAILY_LEVELUP_TWO_COL_AVATAR_SIZE]
    assert isinstance(custom_file, discord.File)
    assert custom_file.filename == "preview.png"
    assert isinstance(custom_file.fp, io.BytesIO)
    expected_bottom_height = (
        DAILY_LEVELUP_TOP_PADDING
        + DAILY_LEVELUP_TWO_COL_ROW_HEIGHT
        + DAILY_LEVELUP_BOTTOM_PADDING
        + DAILY_LEVELUP_ACCENT_HEIGHT
    )
    with Image.open(custom_file.fp) as custom_img:
        assert custom_img.size == (DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH, expected_bottom_height)
        assert rgba_pixel(custom_img, x=DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH // 2, y=2) == COLOR_CARD_HEADER_BG
        assert rgba_pixel(custom_img, x=DAILY_LEVELUP_TWO_COL_IMAGE_WIDTH // 2, y=expected_bottom_height - 3) == (
            0x33,
            0xAA,
            0xFF,
            255,
        )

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


def test_format_levelup_streak_label_and_row_validation() -> None:
    assert format_levelup_streak_label(streak_days=0) is None
    assert format_levelup_streak_label(streak_days=1) is None
    assert format_levelup_streak_label(streak_days=2) == "2"
    assert format_levelup_streak_label(streak_days=99) == "99"
    assert format_levelup_streak_label(streak_days=100) == "99+"
    assert format_levelup_streak_label(streak_days=250) == "99+"

    with pytest.raises(ValueError, match="streak_days"):
        format_levelup_streak_label(streak_days=-1)
    with pytest.raises(ValueError, match="streak_days"):
        format_levelup_streak_label(streak_days=True)
    with pytest.raises(ValueError, match="streak_days"):
        _make_row(streak_days=-2)
    with pytest.raises(ValueError, match="streak_days"):
        _make_row(streak_days=False)


def test_render_daily_levelup_png_renders_streak_for_2_plus_days_and_handles_missing_icon(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    rows_top = DAILY_LEVELUP_ACCENT_HEIGHT + DAILY_LEVELUP_TOP_PADDING
    rows = [
        _make_row(
            user_id=1, display_name="StreakHigh", char_name="Hero", old_level=199, new_level=200, streak_days=105
        ),
        _make_row(user_id=2, display_name="StreakMin", char_name="Mage", old_level=84, new_level=85, streak_days=2),
        _make_row(user_id=3, display_name="DayOne", char_name="Thief", old_level=50, new_level=51, streak_days=1),
    ]
    png_bytes = render_daily_levelup_png(rows=rows)
    with Image.open(io.BytesIO(png_bytes)) as img:
        for row_idx, expect_streak in ((0, True), (1, True), (2, False)):
            y_start = rows_top + row_idx * DAILY_LEVELUP_ROW_HEIGHT + 6
            y_end = rows_top + (row_idx + 1) * DAILY_LEVELUP_ROW_HEIGHT - 6
            has_amber_streak = any(
                rgba_pixel(img, x=x, y=y) == COLOR_LEVELUP_STREAK_TEXT
                for x in range(480, 620)
                for y in range(y_start, y_end)
            )
            assert has_amber_streak is expect_streak

    # Two-column layout also renders warm amber streaks cleanly alongside truncated long names.
    two_col_rows = [
        _make_row(
            user_id=10 + idx,
            display_name="VeryLongDiscordServerDisplayNameWithStreak" if idx == 0 else f"Player{idx}",
            char_name=f"Char{idx}",
            old_level=120 + idx,
            new_level=121 + idx,
            streak_days=99 if idx == 0 else (0 if idx == 1 else 5),
        )
        for idx in range(16)
    ]
    two_col_png = render_daily_levelup_png(rows=two_col_rows)
    with Image.open(io.BytesIO(two_col_png)) as two_col_img:
        row0_y0 = rows_top + 4
        row0_y1 = rows_top + DAILY_LEVELUP_TWO_COL_ROW_HEIGHT - 4
        assert any(
            rgba_pixel(two_col_img, x=x, y=y) == COLOR_LEVELUP_STREAK_TEXT
            for x in range(430, 540)
            for y in range(row0_y0, row0_y1)
        )
        row1_y0 = rows_top + DAILY_LEVELUP_TWO_COL_ROW_HEIGHT + 4
        row1_y1 = rows_top + 2 * DAILY_LEVELUP_TWO_COL_ROW_HEIGHT - 4
        assert not any(
            rgba_pixel(two_col_img, x=x, y=y) == COLOR_LEVELUP_STREAK_TEXT
            for x in range(430, 540)
            for y in range(row1_y0, row1_y1)
        )

    # Verify the bundled flame sprite exists and renders differently than the missing-icon fallback.
    assert levelup_image.DAILY_LEVELUP_STREAK_ICON_PATH.is_file()
    normal_single_png = render_daily_levelup_png(rows=[rows[0]])

    # Missing flame PNG degrades gracefully without failing the whole card render.
    clear_levelup_image_caches()
    monkeypatch.setattr(levelup_image, "DAILY_LEVELUP_STREAK_ICON_PATH", tmp_path / "missing-fire.png")
    degraded_png = render_daily_levelup_png(rows=[rows[0]])
    assert normal_single_png != degraded_png

    row0_y0 = rows_top + 6
    row0_y1 = rows_top + DAILY_LEVELUP_ROW_HEIGHT - 6
    with (
        Image.open(io.BytesIO(normal_single_png)) as normal_img,
        Image.open(io.BytesIO(degraded_png)) as degraded_img,
    ):
        streak_xs = [
            x
            for x in range(480, 620)
            for y in range(row0_y0, row0_y1)
            if rgba_pixel(normal_img, x=x, y=y) == COLOR_LEVELUP_STREAK_TEXT
        ]
        assert streak_xs
        assert any(
            rgba_pixel(degraded_img, x=x, y=y) == COLOR_LEVELUP_STREAK_TEXT
            for x in range(500, 620)
            for y in range(row0_y0, row0_y1)
        )

        # Icon region just left of the amber digits (beyond glyph anti-aliasing and gap) holds flame
        # pixels only when the icon loads, leaving uniform row background on fallback.
        icon_x0 = min(streak_xs) - 24
        icon_x1 = min(streak_xs) - 3
        bg_pixel = rgba_pixel(degraded_img, x=icon_x0, y=row0_y0)
        assert any(
            rgba_pixel(normal_img, x=x, y=y) not in (bg_pixel, COLOR_LEVELUP_STREAK_TEXT)
            for x in range(icon_x0, icon_x1)
            for y in range(row0_y0, row0_y1)
        )
        assert all(
            rgba_pixel(degraded_img, x=x, y=y) == bg_pixel
            for x in range(icon_x0, icon_x1)
            for y in range(row0_y0, row0_y1)
        )
