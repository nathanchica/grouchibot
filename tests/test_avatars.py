import asyncio
import io
import random
from collections.abc import Sequence
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest
from PIL import Image

from utils import AVATAR_CIRCLE_SIZE as PKG_AVATAR_CIRCLE_SIZE
from utils import GROUP_AVATAR_CANVAS_WIDTH as PKG_GROUP_AVATAR_CANVAS_WIDTH
from utils import GROUP_AVATAR_FILENAME as PKG_GROUP_AVATAR_FILENAME
from utils import build_group_avatar_file as pkg_build_group_avatar_file
from utils import clear_avatar_cache as pkg_clear_avatar_cache
from utils.avatars import (
    AVATAR_CANVAS_PADDING,
    AVATAR_CIRCLE_SIZE,
    AVATAR_FETCH_CONCURRENCY,
    AVATAR_GRID_GAP,
    AVATAR_MAX_BYTES,
    AVATARS_PER_ROW,
    GROUP_AVATAR_CANVAS_WIDTH,
    GROUP_AVATAR_FILENAME,
    _decode_circular_avatar,
    _download_avatar_url,
    _resolve_avatar_urls,
    build_group_avatar_file,
    clear_avatar_cache,
)


def _make_png_bytes(
    *,
    color: tuple[int, int, int, int] = (255, 0, 0, 255),
    size: tuple[int, int] = (64, 64),
    fmt: str = "PNG",
) -> bytes:
    img = Image.new("RGBA", size, color)
    if fmt == "RGB":
        img = img.convert("RGB")
        fmt = "PNG"
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_member(
    *,
    url: str | None = "https://cdn.discordapp.com/avatars/1/abc.png?size=128",
    default_url: str | None = "https://cdn.discordapp.com/embed/avatars/0.png?size=128",
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    if url is None:
        member.display_avatar = None
    else:
        member.display_avatar = MagicMock()
        member.display_avatar.url = url
    if default_url is None:
        member.default_avatar = None
    else:
        member.default_avatar = MagicMock()
        member.default_avatar.url = default_url
    return member


@pytest.fixture(autouse=True)
def _reset_avatar_cache():
    clear_avatar_cache()
    yield
    clear_avatar_cache()


def test_avatars_package_reexports():
    assert pkg_build_group_avatar_file is build_group_avatar_file
    assert pkg_clear_avatar_cache is clear_avatar_cache
    assert PKG_AVATAR_CIRCLE_SIZE == AVATAR_CIRCLE_SIZE
    assert PKG_GROUP_AVATAR_CANVAS_WIDTH == GROUP_AVATAR_CANVAS_WIDTH
    assert PKG_GROUP_AVATAR_FILENAME == GROUP_AVATAR_FILENAME


def test_resolve_avatar_urls_formats_real_discord_assets_and_deduplicates():
    default_asset = discord.Asset._from_default_avatar(None, 2)
    member = MagicMock(spec=discord.Member)
    member.display_avatar = default_asset
    member.default_avatar = default_asset

    urls = _resolve_avatar_urls(member)
    assert urls == ("https://cdn.discordapp.com/embed/avatars/2.png?size=128",)


async def test_build_group_avatar_file_returns_none_for_fewer_than_two_members():
    with patch("utils.avatars._download_avatar_url", new=AsyncMock()) as mock_dl:
        assert await build_group_avatar_file(members=[]) is None
        assert await build_group_avatar_file(members=[_make_member()]) is None
    mock_dl.assert_not_awaited()


async def test_build_group_avatar_file_two_users_renders_fixed_width_transparent_strip():
    red_bytes = _make_png_bytes(color=(220, 40, 40, 255))
    blue_bytes = _make_png_bytes(color=(40, 120, 240, 255))
    m1 = _make_member(url="https://example.com/u1.png", default_url=None)
    m2 = _make_member(url="https://example.com/u2.png", default_url=None)

    async def fake_download(*, url: str, timeout_seconds: float) -> bytes:
        return red_bytes if url.endswith("u1.png") else blue_bytes

    with patch("utils.avatars._download_avatar_url", side_effect=fake_download):
        avatar_file = await build_group_avatar_file(members=[m1, m2])

    assert isinstance(avatar_file, discord.File)
    assert avatar_file.filename == GROUP_AVATAR_FILENAME
    assert avatar_file.fp.tell() == 0

    with Image.open(avatar_file.fp) as rendered:
        assert rendered.mode == "RGBA"
        expected_height = AVATAR_CANVAS_PADDING * 2 + AVATAR_CIRCLE_SIZE
        assert rendered.size == (GROUP_AVATAR_CANVAS_WIDTH, expected_height)

        # Outer corners and trailing empty row slots are fully transparent
        assert rendered.getpixel((0, 0))[3] == 0
        assert rendered.getpixel((GROUP_AVATAR_CANVAS_WIDTH - 1, expected_height - 1))[3] == 0

        # Circular centers for slot 0 and slot 1 match the two avatars, and slot 2 is empty
        slot0_center = (
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        slot1_center = (
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        slot2_center = (
            AVATAR_CANVAS_PADDING + 2 * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        assert rendered.getpixel(slot0_center)[:3] == (220, 40, 40)
        assert rendered.getpixel(slot0_center)[3] == 255
        assert rendered.getpixel(slot1_center)[:3] == (40, 120, 240)
        assert rendered.getpixel(slot1_center)[3] == 255
        assert rendered.getpixel(slot2_center)[3] == 0
        # Corners of slot 0 bounding box are clipped out by circular mask
        assert rendered.getpixel((AVATAR_CANVAS_PADDING, AVATAR_CANVAS_PADDING))[3] == 0


async def test_build_group_avatar_file_renders_50_users_across_5_rows():
    members = [_make_member(url=f"https://example.com/u{i}.png", default_url=None) for i in range(50)]
    payload_by_url = {
        f"https://example.com/u{i}.png": _make_png_bytes(color=((i * 5) % 250, 150, 200, 255)) for i in range(50)
    }

    async def fake_download(*, url: str, timeout_seconds: float) -> bytes:
        return payload_by_url[url]

    with patch("utils.avatars._download_avatar_url", side_effect=fake_download):
        avatar_file = await build_group_avatar_file(members=members, filename="party.png")

    assert avatar_file is not None
    assert avatar_file.filename == "party.png"

    with Image.open(avatar_file.fp) as rendered:
        expected_rows = 5
        assert AVATARS_PER_ROW * expected_rows == 50
        expected_height = (
            AVATAR_CANVAS_PADDING * 2 + expected_rows * AVATAR_CIRCLE_SIZE + (expected_rows - 1) * AVATAR_GRID_GAP
        )
        assert rendered.size == (GROUP_AVATAR_CANVAS_WIDTH, expected_height)

        # Spot-check first avatar (row 0, col 0) and 50th avatar (row 4, col 9)
        last_x = AVATAR_CANVAS_PADDING + 9 * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2
        last_y = AVATAR_CANVAS_PADDING + 4 * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2
        assert rendered.getpixel((last_x, last_y))[3] == 255
        assert rendered.getpixel((last_x, last_y))[0] == (49 * 5) % 250


async def test_build_group_avatar_file_caches_urls_and_does_not_cache_transient_failures():
    png_bytes = _make_png_bytes(color=(10, 200, 100, 255))
    m1 = _make_member(url="https://example.com/shared.png", default_url=None)
    m2 = _make_member(url="https://example.com/other.png", default_url=None)
    m3 = _make_member(url="https://example.com/shared.png", default_url=None)

    call_counts: dict[str, int] = {}

    async def fake_download(*, url: str, timeout_seconds: float) -> bytes:
        call_counts[url] = call_counts.get(url, 0) + 1
        if url.endswith("other.png") and call_counts[url] == 1:
            raise TimeoutError("CDN timed out")
        return png_bytes

    with patch("utils.avatars._download_avatar_url", side_effect=fake_download):
        first = await build_group_avatar_file(members=[m1, m2])
        # Second call reuses cached shared.png, and retries transient failure on other.png
        second = await build_group_avatar_file(members=[m3, m2])

    assert first is not None
    assert second is not None
    assert call_counts["https://example.com/shared.png"] == 1
    assert call_counts["https://example.com/other.png"] == 2

    clear_avatar_cache()
    with patch("utils.avatars._download_avatar_url", side_effect=fake_download):
        await build_group_avatar_file(members=[m1, m2])
    assert call_counts["https://example.com/shared.png"] == 2


async def test_build_group_avatar_file_falls_back_to_default_avatar_on_http_and_decode_failures():
    good_bytes = _make_png_bytes(color=(0, 180, 90, 255))
    default_one_bytes = _make_png_bytes(color=(111, 111, 222, 255))
    default_two_bytes = _make_png_bytes(color=(222, 111, 111, 255))

    m1 = _make_member(
        url="https://example.com/missing.png",
        default_url="https://cdn.discordapp.com/embed/avatars/1.png",
    )
    m2 = _make_member(
        url="https://example.com/corrupt.png",
        default_url="https://cdn.discordapp.com/embed/avatars/2.png",
    )
    m3 = _make_member(url="https://example.com/ok.png", default_url=None)

    async def fake_download(*, url: str, timeout_seconds: float) -> bytes:
        if url.endswith("missing.png"):
            raise ValueError("Unexpected avatar HTTP status 404")
        if url.endswith("corrupt.png"):
            return b"<html>not an image</html>"
        if url.endswith("avatars/1.png"):
            return default_one_bytes
        if url.endswith("avatars/2.png"):
            return default_two_bytes
        return good_bytes

    with patch("utils.avatars._download_avatar_url", side_effect=fake_download):
        avatar_file = await build_group_avatar_file(members=[m1, m2, m3])

    assert avatar_file is not None
    with Image.open(avatar_file.fp) as rendered:
        c0 = (AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2, AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2)
        c1 = (
            AVATAR_CANVAS_PADDING + (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        c2 = (
            AVATAR_CANVAS_PADDING + 2 * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        assert rendered.getpixel(c0)[:3] == (111, 111, 222)
        assert rendered.getpixel(c1)[:3] == (222, 111, 111)
        assert rendered.getpixel(c2)[:3] == (0, 180, 90)


async def test_build_group_avatar_file_returns_none_when_all_fetches_or_decodes_fail():
    m1 = _make_member(url="https://example.com/a.png", default_url="https://example.com/d1.png")
    m2 = _make_member(url="https://example.com/b.png", default_url="https://example.com/d2.png")

    with patch("utils.avatars._download_avatar_url", new=AsyncMock(side_effect=TimeoutError("Timed out"))):
        assert await build_group_avatar_file(members=[m1, m2]) is None

    clear_avatar_cache()
    with patch("utils.avatars._download_avatar_url", new=AsyncMock(return_value=b"invalid-bytes")):
        assert await build_group_avatar_file(members=[m1, m2]) is None


async def test_build_group_avatar_file_bounds_concurrency_and_offloads_to_thread():
    png_bytes = _make_png_bytes()
    members = [_make_member(url=f"https://example.com/m{i}.png", default_url=None) for i in range(25)]

    active = 0
    max_active = 0

    async def tracked_download(*, url: str, timeout_seconds: float) -> bytes:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return png_bytes

    with (
        patch("utils.avatars._download_avatar_url", side_effect=tracked_download),
        patch("utils.avatars.asyncio.to_thread", wraps=asyncio.to_thread) as mock_to_thread,
    ):
        avatar_file = await build_group_avatar_file(members=members)

    assert avatar_file is not None
    assert 1 <= max_active <= AVATAR_FETCH_CONCURRENCY
    mock_to_thread.assert_awaited_once()


async def test_build_group_avatar_file_handles_render_exception_gracefully():
    png_bytes = _make_png_bytes()
    members = [
        _make_member(url="https://example.com/1.png", default_url=None),
        _make_member(url="https://example.com/2.png", default_url=None),
    ]

    with (
        patch("utils.avatars._download_avatar_url", new=AsyncMock(return_value=png_bytes)),
        patch("utils.avatars.asyncio.to_thread", new=AsyncMock(side_effect=RuntimeError("Pillow crash"))),
    ):
        assert await build_group_avatar_file(members=members) is None


def test_decode_circular_avatar_handles_non_square_and_rejects_oversized_dimensions():
    wide_bytes = _make_png_bytes(color=(12, 34, 56, 255), size=(120, 60))
    circle = _decode_circular_avatar(raw_bytes=wide_bytes)
    assert circle is not None
    assert circle.size == (AVATAR_CIRCLE_SIZE, AVATAR_CIRCLE_SIZE)

    mock_huge = MagicMock()
    mock_huge.__enter__.return_value = mock_huge
    mock_huge.__exit__.return_value = False
    mock_huge.size = (5000, 5000)
    with patch("utils.avatars.Image.open", return_value=mock_huge):
        assert _decode_circular_avatar(raw_bytes=b"fake") is None

    with patch(
        "utils.avatars.Image.open",
        side_effect=Image.DecompressionBombError("Image size exceeds limit"),
    ):
        assert _decode_circular_avatar(raw_bytes=b"bomb") is None


async def test_build_group_avatar_file_skips_decompression_bomb_and_renders_valid_members():
    good_bytes = _make_png_bytes(color=(30, 180, 90, 255))
    m_bomb = _make_member(url="https://example.com/bomb.png", default_url=None)
    m_good = _make_member(url="https://example.com/good.png", default_url=None)

    async def fake_download(*, url: str, timeout_seconds: float) -> bytes:
        return b"bomb-bytes" if url.endswith("bomb.png") else good_bytes

    real_open = Image.open

    def fake_open(fp, *args, **kwargs):
        if isinstance(fp, io.BytesIO) and fp.getvalue() == b"bomb-bytes":
            raise Image.DecompressionBombError("Image size exceeds limit")
        return real_open(fp, *args, **kwargs)

    with (
        patch("utils.avatars._download_avatar_url", side_effect=fake_download),
        patch("utils.avatars.Image.open", side_effect=fake_open),
    ):
        avatar_file = await build_group_avatar_file(members=[m_bomb, m_good])

    assert avatar_file is not None
    assert avatar_file.fp.tell() == 0
    with Image.open(avatar_file.fp) as rendered:
        c0 = (AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2, AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2)
        assert rendered.getpixel(c0)[:3] == (30, 180, 90)
        assert rendered.getpixel(c0)[3] == 255


def _make_aiohttp_session_cm(
    *,
    status: int = 200,
    content_length: int | None = None,
    chunks: Sequence[bytes] = (b"ok",),
    chunks_by_url: dict[str, Sequence[bytes]] | None = None,
    tasks_to_await: list[asyncio.Task[None]] | None = None,
) -> MagicMock:
    """Builds a mocked aiohttp.ClientSession backed by real chunked StreamReader instances."""
    loop = asyncio.get_running_loop()

    def _build_get_cm(url: str) -> MagicMock:
        url_chunks = chunks_by_url[url] if chunks_by_url is not None else chunks
        reader = aiohttp.StreamReader(MagicMock(), 2**16, loop=loop)

        async def _feed() -> None:
            for chunk in url_chunks:
                if chunk:
                    reader.feed_data(chunk)
                    await asyncio.sleep(0)
            reader.feed_eof()

        feed_task = loop.create_task(_feed())
        if tasks_to_await is not None:
            tasks_to_await.append(feed_task)

        response = MagicMock()
        response.status = status
        response.content_length = (
            sum(len(chunk) for chunk in url_chunks) if chunks_by_url is not None else content_length
        )
        response.content = reader

        get_cm = MagicMock()
        get_cm.__aenter__ = AsyncMock(return_value=response)
        get_cm.__aexit__ = AsyncMock(return_value=False)
        return get_cm

    session = MagicMock()
    session.get = MagicMock(side_effect=_build_get_cm)
    session_cm = MagicMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)
    return session_cm


async def test_download_avatar_url_enforces_status_empty_and_size_limits():
    feed_tasks: list[asyncio.Task[None]] = []

    with (
        patch(
            "utils.avatars.aiohttp.ClientSession",
            return_value=_make_aiohttp_session_cm(status=404, chunks=(), tasks_to_await=feed_tasks),
        ),
        pytest.raises(ValueError, match="HTTP status 404"),
    ):
        await _download_avatar_url(url="https://example.com/a.png", timeout_seconds=1.0)

    with (
        patch(
            "utils.avatars.aiohttp.ClientSession",
            return_value=_make_aiohttp_session_cm(
                content_length=AVATAR_MAX_BYTES + 1,
                chunks=(),
                tasks_to_await=feed_tasks,
            ),
        ),
        pytest.raises(ValueError, match="Content-Length"),
    ):
        await _download_avatar_url(url="https://example.com/a.png", timeout_seconds=1.0)

    half = AVATAR_MAX_BYTES // 2
    with (
        patch(
            "utils.avatars.aiohttp.ClientSession",
            return_value=_make_aiohttp_session_cm(
                chunks=(b"x" * half, b"x" * (AVATAR_MAX_BYTES - half + 1)),
                tasks_to_await=feed_tasks,
            ),
        ),
        pytest.raises(ValueError, match="exceeded"),
    ):
        await _download_avatar_url(url="https://example.com/a.png", timeout_seconds=1.0)

    with patch(
        "utils.avatars.aiohttp.ClientSession",
        return_value=_make_aiohttp_session_cm(
            chunks=(b"x" * half, b"x" * (AVATAR_MAX_BYTES - half)),
            tasks_to_await=feed_tasks,
        ),
    ):
        downloaded = await _download_avatar_url(url="https://example.com/a.png", timeout_seconds=1.0)
        assert len(downloaded) == AVATAR_MAX_BYTES

    with (
        patch(
            "utils.avatars.aiohttp.ClientSession",
            return_value=_make_aiohttp_session_cm(chunks=(), tasks_to_await=feed_tasks),
        ),
        pytest.raises(ValueError, match="empty"),
    ):
        await _download_avatar_url(url="https://example.com/a.png", timeout_seconds=1.0)

    with patch(
        "utils.avatars.aiohttp.ClientSession",
        return_value=_make_aiohttp_session_cm(chunks=(b"png", b"data"), tasks_to_await=feed_tasks),
    ):
        assert await _download_avatar_url(url="https://example.com/a.png", timeout_seconds=1.0) == b"pngdata"

    await asyncio.gather(*feed_tasks)


async def test_build_group_avatar_file_reads_multi_chunk_png_without_truncation_fallback():
    # Build a multi-chunk 128x128 PNG whose center region is distinct blue/teal (not the red default avatar).
    rng = random.Random(42)
    img = Image.new("RGBA", (128, 128))
    pixels = img.load()
    assert pixels is not None
    for y in range(128):
        for x in range(128):
            if 48 <= x < 80 and 48 <= y < 80:
                pixels[x, y] = (20, 160, 230, 255)
            else:
                pixels[x, y] = (rng.randrange(256), rng.randrange(256), rng.randrange(256), 255)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    multi_chunk_png = buf.getvalue()
    assert len(multi_chunk_png) > 20_000

    default_png = _make_png_bytes(color=(220, 30, 30, 255))
    partner_png = _make_png_bytes(color=(40, 200, 90, 255))

    m1 = _make_member(
        url="https://cdn.discordapp.com/avatars/1/custom.png?size=128",
        default_url="https://cdn.discordapp.com/embed/avatars/0.png?size=128",
    )
    m2 = _make_member(
        url="https://cdn.discordapp.com/avatars/2/partner.png?size=128",
        default_url="https://cdn.discordapp.com/embed/avatars/1.png?size=128",
    )

    chunk_size = len(multi_chunk_png) // 4
    split_chunks = [multi_chunk_png[i : i + chunk_size] for i in range(0, len(multi_chunk_png), chunk_size)]
    assert len(split_chunks) >= 4

    feed_tasks: list[asyncio.Task[None]] = []
    payload_chunks_by_url = {
        "https://cdn.discordapp.com/avatars/1/custom.png?size=128": split_chunks,
        "https://cdn.discordapp.com/embed/avatars/0.png?size=128": [default_png],
        "https://cdn.discordapp.com/avatars/2/partner.png?size=128": [partner_png],
    }

    with patch(
        "utils.avatars.aiohttp.ClientSession",
        side_effect=lambda *args, **kwargs: _make_aiohttp_session_cm(
            chunks_by_url=payload_chunks_by_url,
            tasks_to_await=feed_tasks,
        ),
    ):
        avatar_file = await build_group_avatar_file(members=[m1, m2])

    await asyncio.gather(*feed_tasks)

    assert avatar_file is not None
    with Image.open(avatar_file.fp) as rendered:
        c0 = (AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2, AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2)
        c1 = (
            AVATAR_CANVAS_PADDING + (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        assert rendered.getpixel(c0)[:3] == (20, 160, 230)
        assert rendered.getpixel(c1)[:3] == (40, 200, 90)
