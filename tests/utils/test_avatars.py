import asyncio
import io
import random
from collections.abc import Mapping, Sequence
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
import pytest
from PIL import Image

from utils.avatars import (
    AVATAR_CANVAS_PADDING,
    AVATAR_CIRCLE_SIZE,
    AVATAR_FETCH_CONCURRENCY,
    AVATAR_GRID_GAP,
    AVATAR_MAX_ASSET_SIZE,
    AVATAR_MAX_BYTES,
    AVATARS_PER_ROW,
    GROUP_AVATAR_CANVAS_WIDTH,
    GROUP_AVATAR_FILENAME,
    _decode_circular_avatar,
    _download_avatar_url,
    build_group_avatar_file,
    clear_avatar_cache,
    extract_asset_url,
    fetch_circular_avatars,
    fetch_member_avatar_image,
    resolve_avatar_urls,
)


def _make_png_bytes(
    *,
    color: tuple[int, int, int, int] = (255, 0, 0, 255),
    size: tuple[int, int] = (64, 64),
) -> bytes:
    img = Image.new("RGBA", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _open_file_image(avatar_file: discord.File) -> Image.Image:
    assert isinstance(avatar_file.fp, io.BytesIO)
    return Image.open(avatar_file.fp)


def _rgba_pixel(image: Image.Image, xy: tuple[int, int]) -> tuple[int, int, int, int]:
    pixel = image.getpixel(xy)
    assert isinstance(pixel, tuple) and len(pixel) == 4
    assert all(isinstance(channel, int) and not isinstance(channel, bool) for channel in pixel)
    return (pixel[0], pixel[1], pixel[2], pixel[3])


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


def test_extract_asset_url_and_resolve_avatar_urls():
    assert extract_asset_url(asset=None) is None
    assert extract_asset_url(asset=MagicMock(url="   ")) is None
    assert extract_asset_url(asset=MagicMock(url="  https://example.com/a.png  ")) == "https://example.com/a.png"

    default_asset = discord.Asset._from_default_avatar(cast(Any, None), 2)
    member = MagicMock(spec=discord.Member)
    member.display_avatar = default_asset
    member.default_avatar = default_asset
    assert resolve_avatar_urls(member=member) == ("https://cdn.discordapp.com/embed/avatars/2.png?size=128",)

    broken_asset = MagicMock(spec=discord.Asset)
    broken_asset.url = "https://cdn.discordapp.com/fallback.png"
    broken_asset.with_size.side_effect = ValueError("bad size")
    assert extract_asset_url(asset=broken_asset) == "https://cdn.discordapp.com/fallback.png"

    # Unwired MagicMock(spec=discord.Asset) returns a MagicMock from with_size().with_format().url; fall back to .url.
    unwired_asset = MagicMock(spec=discord.Asset)
    unwired_asset.url = "https://cdn.discordapp.com/raw_fallback.png"
    assert extract_asset_url(asset=unwired_asset) == "https://cdn.discordapp.com/raw_fallback.png"

    two_url_member = _make_member(url="https://example.com/p.png", default_url="https://example.com/d.png")
    assert resolve_avatar_urls(member=two_url_member) == ("https://example.com/p.png", "https://example.com/d.png")
    assert resolve_avatar_urls(member=_make_member(url=None, default_url=None)) == ()


async def test_build_group_avatar_file_returns_none_for_fewer_than_two_members():
    with patch("utils.avatars._download_avatar_url", new=AsyncMock()) as mock_dl:
        assert await build_group_avatar_file(members=[]) is None
        assert await build_group_avatar_file(members=[_make_member()]) is None
    mock_dl.assert_not_awaited()


async def test_build_group_avatar_file_two_users_renders_transparent_strip():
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

    with _open_file_image(avatar_file) as rendered:
        assert rendered.mode == "RGBA"
        expected_height = AVATAR_CANVAS_PADDING * 2 + AVATAR_CIRCLE_SIZE
        assert rendered.size == (GROUP_AVATAR_CANVAS_WIDTH, expected_height)
        assert _rgba_pixel(rendered, (0, 0))[3] == 0
        assert _rgba_pixel(rendered, (GROUP_AVATAR_CANVAS_WIDTH - 1, expected_height - 1))[3] == 0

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
        assert _rgba_pixel(rendered, slot0_center)[:3] == (220, 40, 40)
        assert _rgba_pixel(rendered, slot0_center)[3] == 255
        assert _rgba_pixel(rendered, slot1_center)[:3] == (40, 120, 240)
        assert _rgba_pixel(rendered, slot1_center)[3] == 255
        assert _rgba_pixel(rendered, slot2_center)[3] == 0
        assert _rgba_pixel(rendered, (AVATAR_CANVAS_PADDING, AVATAR_CANVAS_PADDING))[3] == 0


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

    with _open_file_image(avatar_file) as rendered:
        expected_rows = 5
        assert AVATARS_PER_ROW * expected_rows == 50
        expected_height = (
            AVATAR_CANVAS_PADDING * 2 + expected_rows * AVATAR_CIRCLE_SIZE + (expected_rows - 1) * AVATAR_GRID_GAP
        )
        assert rendered.size == (GROUP_AVATAR_CANVAS_WIDTH, expected_height)
        last_x = AVATAR_CANVAS_PADDING + 9 * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2
        last_y = AVATAR_CANVAS_PADDING + 4 * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2
        assert _rgba_pixel(rendered, (last_x, last_y))[3] == 255
        assert _rgba_pixel(rendered, (last_x, last_y))[0] == (49 * 5) % 250


async def test_build_group_avatar_file_caches_urls_and_skips_caching_failures():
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
    m3 = _make_member(
        url="https://example.com/corrupt_no_dl.png",
        default_url="https://cdn.discordapp.com/embed/avatars/3.png",
    )
    m4 = _make_member(url="https://example.com/ok.png", default_url=None)

    async def fake_download(*, url: str, timeout_seconds: float) -> bytes:
        if url.endswith("missing.png"):
            raise ValueError("Unexpected avatar HTTP status 404")
        if url.endswith(("corrupt.png", "corrupt_no_dl.png")):
            return b"<html>not an image</html>"
        if url.endswith("avatars/1.png"):
            return default_one_bytes
        if url.endswith("avatars/2.png"):
            return default_two_bytes
        if url.endswith("avatars/3.png"):
            raise TimeoutError("fallback timeout")
        return good_bytes

    with patch("utils.avatars._download_avatar_url", side_effect=fake_download):
        avatar_file = await build_group_avatar_file(members=[m1, m2, m3, m4])

    assert avatar_file is not None
    with _open_file_image(avatar_file) as rendered:
        c0 = (AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2, AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2)
        c1 = (
            AVATAR_CANVAS_PADDING + (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        c2 = (
            AVATAR_CANVAS_PADDING + 2 * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        assert _rgba_pixel(rendered, c0)[:3] == (111, 111, 222)
        assert _rgba_pixel(rendered, c1)[:3] == (222, 111, 111)
        assert _rgba_pixel(rendered, c2)[:3] == (0, 180, 90)


async def test_build_group_avatar_file_returns_none_when_all_fail_or_render_crashes():
    m1 = _make_member(url="https://example.com/a.png", default_url="https://example.com/d1.png")
    m2 = _make_member(url="https://example.com/b.png", default_url="https://example.com/d2.png")

    with patch("utils.avatars._download_avatar_url", new=AsyncMock(side_effect=TimeoutError("Timed out"))):
        assert await build_group_avatar_file(members=[m1, m2]) is None

    clear_avatar_cache()
    with patch("utils.avatars._download_avatar_url", new=AsyncMock(return_value=b"invalid-bytes")):
        assert await build_group_avatar_file(members=[m1, m2]) is None

    clear_avatar_cache()
    png_bytes = _make_png_bytes()
    with (
        patch("utils.avatars._download_avatar_url", new=AsyncMock(return_value=png_bytes)),
        patch("utils.avatars.asyncio.to_thread", new=AsyncMock(side_effect=RuntimeError("Pillow crash"))),
    ):
        assert await build_group_avatar_file(members=[m1, m2]) is None

    clear_avatar_cache()
    with (
        patch(
            "utils.avatars._download_avatar_url",
            new=AsyncMock(side_effect=[b"corrupt", png_bytes, png_bytes]),
        ),
        patch(
            "utils.avatars.asyncio.to_thread",
            new=AsyncMock(side_effect=[(None, [0]), RuntimeError("Retry crash")]),
        ),
    ):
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


def test_decode_circular_avatar_handles_non_square_and_rejects_unsafe_images():
    wide_bytes = _make_png_bytes(color=(12, 34, 56, 255), size=(120, 60))
    circle = _decode_circular_avatar(raw_bytes=wide_bytes)
    assert circle is not None
    assert circle.size == (AVATAR_CIRCLE_SIZE, AVATAR_CIRCLE_SIZE)

    for bad_size in ((0, 64), (5000, 5000)):
        mock_img = MagicMock()
        mock_img.__enter__.return_value = mock_img
        mock_img.__exit__.return_value = False
        mock_img.size = bad_size
        with patch("utils.avatars.Image.open", return_value=mock_img):
            assert _decode_circular_avatar(raw_bytes=b"fake") is None

    with patch(
        "utils.avatars.Image.open",
        side_effect=Image.DecompressionBombError("Image size exceeds limit"),
    ):
        assert _decode_circular_avatar(raw_bytes=b"bomb") is None


def _make_aiohttp_session_cm(
    *,
    status: int = 200,
    content_length: int | None = None,
    chunks: Sequence[bytes] = (b"ok",),
    chunks_by_url: Mapping[str, Sequence[bytes]] | None = None,
    tasks_to_await: list[asyncio.Task[None]] | None = None,
) -> MagicMock:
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


async def test_build_group_avatar_file_reads_multi_chunk_png_without_truncation():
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
    with _open_file_image(avatar_file) as rendered:
        c0 = (AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2, AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2)
        c1 = (
            AVATAR_CANVAS_PADDING + (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP) + AVATAR_CIRCLE_SIZE // 2,
            AVATAR_CANVAS_PADDING + AVATAR_CIRCLE_SIZE // 2,
        )
        assert _rgba_pixel(rendered, c0)[:3] == (20, 160, 230)
        assert _rgba_pixel(rendered, c1)[:3] == (40, 200, 90)


async def test_avatar_cache_records_unified_hit_and_miss_metrics():
    from datetime import UTC, datetime

    from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
    from data.metrics.types import FlushUsageMetricsResult
    from utils.metrics import MetricsCollector, set_metrics_collector

    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    flush_mock = AsyncMock(return_value=FlushUsageMetricsResult(0, 0))
    collector = MetricsCollector(flush_fn=flush_mock, now_fn=lambda: t0)
    set_metrics_collector(collector)

    png_bytes = _make_png_bytes()
    m1 = _make_member(url="https://example.com/shared.png", default_url=None)
    m2 = _make_member(url="https://example.com/other.png", default_url=None)

    with patch("utils.avatars._download_avatar_url", new=AsyncMock(return_value=png_bytes)):
        await build_group_avatar_file(members=[m1, m2])
        await build_group_avatar_file(members=[m1, m2])

    await collector.flush_once()
    assert flush_mock.await_args is not None
    counters, _, _ = flush_mock.await_args.args
    counter_map = {(c.server_id, c.metric_key): (c.delta, c.user_type) for c in counters}
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_AVATAR_MISS)] == (2, MetricUserType.SYSTEM)
    assert counter_map[(GLOBAL_METRIC_SERVER_ID, MetricName.CACHE_AVATAR_HIT)] == (2, MetricUserType.SYSTEM)


def test_resolve_avatar_urls_and_decode_circular_avatar_custom_size():
    guild_icon = discord.Asset._from_guild_icon(cast(Any, None), 123, "abcdef")
    assert extract_asset_url(asset=guild_icon) == "https://cdn.discordapp.com/icons/123/abcdef.png?size=128"
    assert extract_asset_url(asset=MagicMock(url=" https://example.com/icon.png ")) == "https://example.com/icon.png"

    member = _make_member(url="https://example.com/p.png", default_url="https://example.com/d.png")
    assert resolve_avatar_urls(member=member) == ("https://example.com/p.png", "https://example.com/d.png")

    bad_sizes: tuple[Any, ...] = (0, -1, True, 38.5, float("nan"), "38")
    for bad_size in bad_sizes:
        with pytest.raises(ValueError, match="size must be a positive integer"):
            _decode_circular_avatar(raw_bytes=_make_png_bytes(), size=bad_size)
    with pytest.raises(ValueError, match=f"size must not exceed {AVATAR_MAX_ASSET_SIZE}"):
        _decode_circular_avatar(raw_bytes=_make_png_bytes(), size=AVATAR_MAX_ASSET_SIZE + 1)

    circle = _decode_circular_avatar(raw_bytes=_make_png_bytes(color=(10, 20, 30, 255)), size=38)
    assert circle is not None
    assert circle.size == (38, 38)
    assert _rgba_pixel(circle, (0, 0))[3] == 0
    assert _rgba_pixel(circle, (19, 19)) == (10, 20, 30, 255)


async def test_fetch_circular_avatars_handles_empty_fallbacks_caching_and_concurrency():
    with patch("utils.avatars._download_avatar_url", new=AsyncMock()) as mock_dl:
        bad_sizes: tuple[Any, ...] = (0, -1, True, 38.5, float("nan"), "38")
        for bad_size in bad_sizes:
            with pytest.raises(ValueError, match="size must be a positive integer"):
                await fetch_circular_avatars(
                    avatar_urls_by_key={"1": ["https://example.com/a.png"]},
                    size=bad_size,
                )
        with pytest.raises(ValueError, match=f"size must not exceed {AVATAR_MAX_ASSET_SIZE}"):
            await fetch_circular_avatars(
                avatar_urls_by_key={"1": ["https://example.com/a.png"]},
                size=AVATAR_MAX_ASSET_SIZE + 1,
            )
        assert await fetch_circular_avatars(avatar_urls_by_key={}) == {}
        assert await fetch_circular_avatars(avatar_urls_by_key={"1": ["", "   "]}) == {}
    mock_dl.assert_not_awaited()

    ok_bytes = _make_png_bytes(color=(10, 200, 120, 255))
    http_fallback_bytes = _make_png_bytes(color=(80, 90, 240, 255))
    decode_fallback_bytes = _make_png_bytes(color=(240, 120, 40, 255))
    call_counts: dict[str, int] = {}

    async def fake_download(*, url: str, timeout_seconds: float) -> bytes:
        call_counts[url] = call_counts.get(url, 0) + 1
        if url.endswith("missing.png"):
            raise ValueError("404")
        if url.endswith("corrupt.png"):
            return b"not-an-image"
        if url.endswith("ok.png"):
            return ok_bytes
        if url.endswith("fallback_http.png"):
            return http_fallback_bytes
        if url.endswith("fallback_decode.png"):
            return decode_fallback_bytes
        raise TimeoutError("unreachable")

    with patch("utils.avatars._download_avatar_url", side_effect=fake_download):
        avatars = await fetch_circular_avatars(
            avatar_urls_by_key={
                "1": [" https://example.com/ok.png ", "https://example.com/ok.png"],
                "2": ["https://example.com/missing.png", "https://example.com/fallback_http.png"],
                "3": ["https://example.com/corrupt.png", "https://example.com/fallback_decode.png"],
                "4": ["https://example.com/corrupt.png", "https://example.com/unreachable.png"],
                "5": [],
            },
            size=38,
        )
        # Second pass hits cache for successful URLs
        avatars_cached = await fetch_circular_avatars(
            avatar_urls_by_key={"1": ["https://example.com/ok.png"]},
            size=38,
        )

    assert set(avatars.keys()) == {"1", "2", "3"}
    assert avatars["1"].size == (38, 38)
    assert _rgba_pixel(avatars["1"], (19, 19))[:3] == (10, 200, 120)
    assert _rgba_pixel(avatars["2"], (19, 19))[:3] == (80, 90, 240)
    assert _rgba_pixel(avatars["3"], (19, 19))[:3] == (240, 120, 40)
    assert call_counts["https://example.com/ok.png"] == 1
    assert set(avatars_cached.keys()) == {"1"}

    # Bounds concurrency to AVATAR_FETCH_CONCURRENCY
    clear_avatar_cache()
    active = 0
    max_active = 0

    async def tracked_download(*, url: str, timeout_seconds: float) -> bytes:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return ok_bytes

    urls = {str(i): [f"https://example.com/u{i}.png"] for i in range(15)}
    with patch("utils.avatars._download_avatar_url", side_effect=tracked_download):
        bounded = await fetch_circular_avatars(avatar_urls_by_key=urls, size=38)

    assert len(bounded) == 15
    assert 1 <= max_active <= AVATAR_FETCH_CONCURRENCY


def test_extract_asset_url_and_resolve_avatar_urls_custom_size_normalization():
    guild_icon = discord.Asset._from_guild_icon(cast(Any, None), 123, "abcdef")
    assert extract_asset_url(asset=guild_icon, size=256) == "https://cdn.discordapp.com/icons/123/abcdef.png?size=256"
    assert extract_asset_url(asset=guild_icon, size=200) == "https://cdn.discordapp.com/icons/123/abcdef.png?size=256"
    assert extract_asset_url(asset=guild_icon, size=1) == "https://cdn.discordapp.com/icons/123/abcdef.png?size=16"
    assert extract_asset_url(asset=guild_icon, size=9999) == "https://cdn.discordapp.com/icons/123/abcdef.png?size=4096"

    default_asset = discord.Asset._from_default_avatar(cast(Any, None), 1)
    member = MagicMock(spec=discord.Member)
    member.display_avatar = guild_icon
    member.default_avatar = default_asset
    assert resolve_avatar_urls(member=member, size=256) == (
        "https://cdn.discordapp.com/icons/123/abcdef.png?size=256",
        "https://cdn.discordapp.com/embed/avatars/1.png?size=256",
    )

    bad_sizes: tuple[Any, ...] = (0, -1, True, 128.5, float("nan"), "128")
    for bad_size in bad_sizes:
        with pytest.raises(ValueError, match="size must be a positive integer"):
            extract_asset_url(asset=None, size=bad_size)
        with pytest.raises(ValueError, match="size must be a positive integer"):
            resolve_avatar_urls(member=member, size=bad_size)


async def test_fetch_member_avatar_image_handles_square_crop_fallbacks_and_errors():
    member = _make_member(url="https://example.com/primary.png", default_url="https://example.com/default.png")
    with patch("utils.avatars._download_avatar_url", new=AsyncMock()) as mock_dl:
        bad_sizes: tuple[Any, ...] = (0, -5, True, 64.5, float("nan"), "64")
        for bad_size in bad_sizes:
            with pytest.raises(ValueError, match="size must be a positive integer"):
                await fetch_member_avatar_image(member=member, size=bad_size)
        with pytest.raises(ValueError, match=f"size must not exceed {AVATAR_MAX_ASSET_SIZE}"):
            await fetch_member_avatar_image(member=member, size=AVATAR_MAX_ASSET_SIZE + 1)

        # Empty URLs skip downloading and return None.
        assert await fetch_member_avatar_image(member=_make_member(url=None, default_url=None), size=64) is None
    mock_dl.assert_not_awaited()

    # Non-square avatar is cropped and fitted to an exact square without warping.
    # Leave a small blue buffer outside the center 60x60 crop so Lanczos resampling does not bleed edge red.
    wide_img = Image.new("RGBA", (120, 60), (20, 120, 220, 255))
    for x in range(25):
        for y in range(60):
            wide_img.putpixel((x, y), (255, 0, 0, 255))
            wide_img.putpixel((119 - x, y), (255, 0, 0, 255))
    wide_buf = io.BytesIO()
    wide_img.save(wide_buf, format="PNG")
    wide_bytes = wide_buf.getvalue()

    with (
        patch("utils.avatars._download_avatar_url", new=AsyncMock(return_value=wide_bytes)),
        patch("utils.avatars.asyncio.to_thread", wraps=asyncio.to_thread) as mock_to_thread,
    ):
        avatar = await fetch_member_avatar_image(member=member, size=64)

    mock_to_thread.assert_awaited_once()

    assert avatar is not None
    assert avatar.mode == "RGBA"
    assert avatar.size == (64, 64)
    # Outer red bands (x < 25 and x >= 95) are center-cropped away, leaving blue edge-to-edge.
    assert _rgba_pixel(avatar, (0, 32)) == (20, 120, 220, 255)
    assert _rgba_pixel(avatar, (63, 32)) == (20, 120, 220, 255)

    # Primary HTTP error falls back to default avatar.
    clear_avatar_cache()
    default_bytes = _make_png_bytes(color=(30, 200, 90, 255), size=(64, 64))

    async def http_fail_primary(*, url: str, timeout_seconds: float) -> bytes:
        if url.endswith("primary.png"):
            raise ValueError("404")
        return default_bytes

    with patch("utils.avatars._download_avatar_url", side_effect=http_fail_primary):
        avatar = await fetch_member_avatar_image(member=member, size=64)

    assert avatar is not None
    assert _rgba_pixel(avatar, (32, 32)) == (30, 200, 90, 255)

    # Corrupt primary payload falls back to default avatar.
    clear_avatar_cache()
    fallback_bytes = _make_png_bytes(color=(240, 160, 40, 255), size=(64, 64))

    async def corrupt_primary(*, url: str, timeout_seconds: float) -> bytes:
        if url.endswith("primary.png"):
            return b"corrupt-bytes"
        return fallback_bytes

    with patch("utils.avatars._download_avatar_url", side_effect=corrupt_primary):
        avatar = await fetch_member_avatar_image(member=member, size=64)

    assert avatar is not None
    assert _rgba_pixel(avatar, (32, 32)) == (240, 160, 40, 255)

    # All candidate URLs failing returns None.
    clear_avatar_cache()
    with patch("utils.avatars._download_avatar_url", new=AsyncMock(side_effect=TimeoutError("timeout"))):
        assert await fetch_member_avatar_image(member=member, size=64) is None

    # Corrupt primary plus failing fallback download returns None.
    clear_avatar_cache()

    async def corrupt_then_http_fail(*, url: str, timeout_seconds: float) -> bytes:
        if url.endswith("primary.png"):
            return b"corrupt-bytes"
        raise ValueError("500")

    with patch("utils.avatars._download_avatar_url", side_effect=corrupt_then_http_fail):
        assert await fetch_member_avatar_image(member=member, size=64) is None

    # Corrupt primary plus corrupt fallback bytes returns None.
    clear_avatar_cache()
    with patch("utils.avatars._download_avatar_url", new=AsyncMock(return_value=b"corrupt-bytes")):
        assert await fetch_member_avatar_image(member=member, size=64) is None

    # Unexpected exception from decode thread on primary falls back to default avatar.
    clear_avatar_cache()
    fallback_ok_bytes = _make_png_bytes(color=(90, 60, 210, 255), size=(64, 64))
    fallback_ok_img = Image.new("RGBA", (64, 64), (90, 60, 210, 255))

    async def both_download_ok(*, url: str, timeout_seconds: float) -> bytes:
        return default_bytes if url.endswith("primary.png") else fallback_ok_bytes

    with (
        patch("utils.avatars._download_avatar_url", side_effect=both_download_ok),
        patch(
            "utils.avatars.asyncio.to_thread",
            new=AsyncMock(side_effect=[RuntimeError("Pillow crash"), fallback_ok_img]),
        ) as mock_to_thread,
    ):
        avatar = await fetch_member_avatar_image(member=member, size=64)

    assert avatar is fallback_ok_img
    assert mock_to_thread.await_count == 2

    # Unexpected exception from decode thread on fallback returns None.
    clear_avatar_cache()
    with (
        patch("utils.avatars._download_avatar_url", side_effect=both_download_ok),
        patch(
            "utils.avatars.asyncio.to_thread",
            new=AsyncMock(side_effect=[RuntimeError("primary crash"), RuntimeError("fallback crash")]),
        ) as mock_to_thread,
    ):
        assert await fetch_member_avatar_image(member=member, size=64) is None
    assert mock_to_thread.await_count == 2


async def test_fetch_member_avatar_image_shares_download_semaphore_across_calls_and_fallbacks():
    ok_bytes = _make_png_bytes(color=(10, 180, 90, 255), size=(64, 64))
    members = [
        _make_member(
            url=f"https://example.com/u{i}.png",
            default_url=f"https://example.com/d{i}.png",
        )
        for i in range(20)
    ]

    active = 0
    max_active = 0

    async def tracked_download(*, url: str, timeout_seconds: float) -> bytes:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.01)
            # Return corrupt bytes for primary URLs so every call also triggers a fallback download.
            if "/u" in url:
                return b"corrupt-primary"
            return ok_bytes
        finally:
            active -= 1

    with patch("utils.avatars._download_avatar_url", side_effect=tracked_download):
        results = await asyncio.gather(*(fetch_member_avatar_image(member=member, size=64) for member in members))

    assert len(results) == 20
    assert all(img is not None and img.size == (64, 64) for img in results)
    assert 1 <= max_active <= AVATAR_FETCH_CONCURRENCY
