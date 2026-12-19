import asyncio
import io
import logging
import math
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Final
from weakref import WeakKeyDictionary

import aiohttp
import discord
from PIL import Image, ImageChops, ImageDraw, ImageOps, UnidentifiedImageError

from data.metrics.constants import GLOBAL_METRIC_SERVER_ID, MetricName, MetricUserType
from utils.cache import AsyncTTLCache
from utils.metrics import increment_metric

logger = logging.getLogger(__name__)

AVATAR_FETCH_CONCURRENCY: Final[int] = 10
AVATAR_FETCH_TIMEOUT_SECONDS: Final[float] = 5.0
AVATAR_FETCH_ASSET_SIZE: Final[int] = 128
AVATAR_MIN_ASSET_SIZE: Final[int] = 16
AVATAR_MAX_ASSET_SIZE: Final[int] = 4096
AVATAR_CACHE_MAXSIZE: Final[int] = 512
AVATAR_CACHE_TTL_SECONDS: Final[int] = 3600
AVATAR_MAX_BYTES: Final[int] = 2 * 1024 * 1024
AVATAR_DOWNLOAD_CHUNK_SIZE: Final[int] = 64 * 1024
AVATAR_MAX_SOURCE_DIMENSION: Final[int] = 4096

GROUP_AVATAR_FILENAME: Final[str] = "fame_avatars.png"
AVATAR_CIRCLE_SIZE: Final[int] = 44
AVATAR_GRID_GAP: Final[int] = 8
AVATAR_CANVAS_PADDING: Final[int] = 4
AVATARS_PER_ROW: Final[int] = 10
GROUP_AVATAR_CANVAS_WIDTH: Final[int] = (
    AVATAR_CANVAS_PADDING * 2 + AVATARS_PER_ROW * AVATAR_CIRCLE_SIZE + (AVATARS_PER_ROW - 1) * AVATAR_GRID_GAP
)
_CIRCLE_MASK_SUPERSAMPLE: Final[int] = 4


def _build_circle_mask(*, size: int) -> Image.Image:
    """Creates a smooth anti-aliased circular alpha mask of `(size, size)`."""
    scaled = size * _CIRCLE_MASK_SUPERSAMPLE
    mask = Image.new("L", (scaled, scaled), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0, 0, scaled - 1, scaled - 1), fill=255)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


def validate_avatar_size(*, size: int, name: str = "size", max_size: int | None = AVATAR_MAX_ASSET_SIZE) -> None:
    """Validates that `size` is a positive non-bool int within `max_size`."""
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise ValueError(f"{name} must be positive")
    if max_size is not None and size > max_size:
        raise ValueError(f"{name} must not exceed {max_size}")


@lru_cache(maxsize=8)
def _get_circle_mask(*, size: int) -> Image.Image:
    """Returns a cached anti-aliased circular alpha mask for `size`."""
    validate_avatar_size(size=size)
    return _build_circle_mask(size=size)


_CIRCLE_MASK: Final[Image.Image] = _get_circle_mask(size=AVATAR_CIRCLE_SIZE)


def _normalize_asset_size(*, size: int) -> int:
    """Validates `size` and normalizes it to a Discord CDN power-of-2 size in [16, 4096]."""
    validate_avatar_size(size=size, max_size=None)
    # Clamp first because 16 and 4096 are already powers of 2, then round up to the next power of 2.
    clamped = max(AVATAR_MIN_ASSET_SIZE, min(AVATAR_MAX_ASSET_SIZE, size))
    return 1 << (clamped - 1).bit_length()


def extract_asset_url(*, asset: object, size: int = AVATAR_FETCH_ASSET_SIZE) -> str | None:
    """Extracts a normalized PNG avatar/icon URL at target resolution from a Discord Asset or mock."""
    # Validate and normalize up front so invalid sizes fail loudly even when asset is None.
    normalized_size = _normalize_asset_size(size=size)
    if asset is None:
        return None
    if isinstance(asset, discord.Asset):
        try:
            formatted = asset.with_size(normalized_size).with_format("png")
            if isinstance(formatted.url, str) and formatted.url.strip():
                return formatted.url.strip()
        except Exception:
            logger.debug("Could not format Discord asset URL %r; falling back to raw URL", asset, exc_info=True)
    raw_url = getattr(asset, "url", None)
    return raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None


def _extract_asset_url(asset: object) -> str | None:
    return extract_asset_url(asset=asset)


def resolve_avatar_urls(*, member: object, size: int = AVATAR_FETCH_ASSET_SIZE) -> tuple[str, ...]:
    """Returns ordered candidate avatar URLs (`display_avatar`, then `default_avatar` if distinct)."""
    primary_url = extract_asset_url(asset=getattr(member, "display_avatar", None), size=size)
    default_url = extract_asset_url(asset=getattr(member, "default_avatar", None), size=size)
    urls: list[str] = []
    for url in (primary_url, default_url):
        if url is not None and url not in urls:
            urls.append(url)
    return tuple(urls)


def _resolve_avatar_urls(member: object) -> tuple[str, ...]:
    return resolve_avatar_urls(member=member)


async def _download_avatar_url(*, url: str, timeout_seconds: float) -> bytes:
    """Downloads image bytes for an avatar URL with timeout and payload size safeguards."""
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url) as response:
        if response.status != 200:
            raise ValueError(f"Unexpected avatar HTTP status {response.status}")
        if response.content_length is not None and response.content_length > AVATAR_MAX_BYTES:
            raise ValueError(f"Avatar Content-Length {response.content_length} exceeds limit")
        # aiohttp's StreamReader.read(n) returns only currently buffered bytes rather than reading until EOF.
        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in response.content.iter_chunked(AVATAR_DOWNLOAD_CHUNK_SIZE):
            total_bytes += len(chunk)
            if total_bytes > AVATAR_MAX_BYTES:
                raise ValueError(f"Avatar payload exceeded {AVATAR_MAX_BYTES} bytes")
            chunks.append(chunk)
        data = b"".join(chunks)
        if not data:
            raise ValueError("Avatar response was empty")
        return data


_avatar_cache: AsyncTTLCache[str, bytes] = AsyncTTLCache(
    maxsize=AVATAR_CACHE_MAXSIZE,
    ttl=AVATAR_CACHE_TTL_SECONDS,
)
# Scope semaphores to their event loop so tests and restarts never bind a semaphore across loops.
_avatar_download_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def _get_avatar_download_semaphore() -> asyncio.Semaphore:
    """Returns the shared download concurrency semaphore for the running event loop."""
    loop = asyncio.get_running_loop()
    semaphore = _avatar_download_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(AVATAR_FETCH_CONCURRENCY)
        _avatar_download_semaphores[loop] = semaphore
    return semaphore


async def _fetch_cached_avatar_bytes(*, url: str) -> bytes:
    """Fetches and caches avatar bytes by URL; transient failures are left uncached."""

    async def _load() -> bytes:
        # Gate only cache-miss downloads so cache hits and single-flight waiters never block.
        async with _get_avatar_download_semaphore():
            return await _download_avatar_url(url=url, timeout_seconds=AVATAR_FETCH_TIMEOUT_SECONDS)

    return await _avatar_cache.get_or_load(
        url,
        loader=_load,
        on_hit=lambda: increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.CACHE_AVATAR_HIT,
            user_type=MetricUserType.SYSTEM,
        ),
        on_miss=lambda: increment_metric(
            server_id=GLOBAL_METRIC_SERVER_ID,
            metric_key=MetricName.CACHE_AVATAR_MISS,
            user_type=MetricUserType.SYSTEM,
        ),
    )


def clear_avatar_cache() -> None:
    """Clears all cached avatar image downloads and loop-scoped download semaphores."""
    _avatar_cache.clear()
    _avatar_download_semaphores.clear()


async def _fetch_candidate_urls(
    *,
    urls: Sequence[str],
) -> tuple[bytes | None, str | None]:
    """Downloads the first reachable avatar URL, returning `(payload_bytes, unused_fallback_url)`."""
    for index, url in enumerate(urls):
        try:
            data = await _fetch_cached_avatar_bytes(url=url)
            unused_fallback = urls[index + 1] if index + 1 < len(urls) else None
            return data, unused_fallback
        except Exception as err:
            logger.warning("Failed to fetch avatar URL %s: %s", url, err)
    return None, None


async def _fetch_member_avatar(
    *,
    member: object,
) -> tuple[bytes | None, str | None]:
    """Downloads a member's primary avatar (falling back to `default_avatar` on HTTP error).

    Returns `(payload_bytes, unused_default_url)` so corrupt primary images can also fall back.
    """
    return await _fetch_candidate_urls(urls=resolve_avatar_urls(member=member))


async def _fetch_fallback_payloads(
    *,
    retry_indices: Sequence[int],
    fallback_urls: list[str | None],
    payloads: list[bytes | None],
) -> None:
    """Concurrently fetches fallback avatar URLs for slots whose primary payload failed decoding."""

    async def _fetch_fallback(index: int, url: str) -> tuple[int, bytes | None]:
        try:
            return index, await _fetch_cached_avatar_bytes(url=url)
        except Exception as err:
            logger.warning("Failed to fetch fallback default avatar URL %s: %s", url, err)
            return index, None

    fallback_results = await asyncio.gather(
        *(_fetch_fallback(index, fallback_urls[index]) for index in retry_indices if fallback_urls[index] is not None)
    )
    for index, fallback_bytes in fallback_results:
        payloads[index] = fallback_bytes
        fallback_urls[index] = None


def _decode_square_avatar(*, raw_bytes: bytes, size: int) -> Image.Image | None:
    """Decodes raw image bytes into a square RGBA image of `(size, size)`, or None if invalid/oversized."""
    validate_avatar_size(size=size)
    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width > AVATAR_MAX_SOURCE_DIMENSION or height > AVATAR_MAX_SOURCE_DIMENSION:
                logger.warning("Skipping avatar with unsafe dimensions %sx%s", width, height)
                return None
            rgba = opened.convert("RGBA")
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as err:
        logger.warning("Failed to decode avatar image bytes: %s", err)
        return None

    return ImageOps.fit(
        rgba,
        (size, size),
        method=Image.Resampling.LANCZOS,
    )


def _decode_circular_avatar(*, raw_bytes: bytes, size: int = AVATAR_CIRCLE_SIZE) -> Image.Image | None:
    """Decodes raw image bytes into a circular RGBA thumbnail of `(size, size)`, or None if invalid/oversized."""
    fitted = _decode_square_avatar(raw_bytes=raw_bytes, size=size)
    if fitted is None:
        return None
    alpha = ImageChops.darker(fitted.getchannel("A"), _get_circle_mask(size=size))
    fitted.putalpha(alpha)
    return fitted


def _render_group_avatars_png(
    *,
    payloads: Sequence[bytes | None],
    fallback_urls: Sequence[str | None],
) -> tuple[bytes | None, list[int]]:
    """Decodes circular avatars and composites a transparent PNG, or reports retryable decode failures."""
    circles: list[Image.Image] = []
    retry_indices: list[int] = []

    for index, raw_bytes in enumerate(payloads):
        if raw_bytes is None:
            continue
        circle = _decode_circular_avatar(raw_bytes=raw_bytes)
        if circle is None:
            if fallback_urls[index] is not None:
                retry_indices.append(index)
            continue
        circles.append(circle)

    if retry_indices:
        return None, retry_indices

    if not circles:
        return None, []

    rows = math.ceil(len(circles) / AVATARS_PER_ROW)
    canvas_height = AVATAR_CANVAS_PADDING * 2 + rows * AVATAR_CIRCLE_SIZE + (rows - 1) * AVATAR_GRID_GAP
    canvas = Image.new("RGBA", (GROUP_AVATAR_CANVAS_WIDTH, canvas_height), (0, 0, 0, 0))

    for index, circle in enumerate(circles):
        row = index // AVATARS_PER_ROW
        col = index % AVATARS_PER_ROW
        x = AVATAR_CANVAS_PADDING + col * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP)
        y = AVATAR_CANVAS_PADDING + row * (AVATAR_CIRCLE_SIZE + AVATAR_GRID_GAP)
        canvas.alpha_composite(circle, dest=(x, y))

    output = io.BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue(), []


async def build_group_avatar_file(
    *,
    members: Sequence[object],
    filename: str = GROUP_AVATAR_FILENAME,
) -> discord.File | None:
    """Fetches member avatars concurrently and renders a left-aligned transparent PNG grid `discord.File`.

    Returns `None` when fewer than 2 members are provided or if all avatar fetches/renders fail.
    """
    if len(members) < 2:
        return None

    fetch_results = await asyncio.gather(*(_fetch_member_avatar(member=member) for member in members))
    payloads = [payload for payload, _ in fetch_results]
    fallback_urls = [fallback_url for _, fallback_url in fetch_results]

    try:
        png_bytes, retry_indices = await asyncio.to_thread(
            _render_group_avatars_png,
            payloads=payloads,
            fallback_urls=fallback_urls,
        )
    except Exception:
        logger.warning("Failed to render group avatar composite image", exc_info=True)
        return None

    if retry_indices:
        await _fetch_fallback_payloads(
            retry_indices=retry_indices,
            fallback_urls=fallback_urls,
            payloads=payloads,
        )

        try:
            png_bytes, _ = await asyncio.to_thread(
                _render_group_avatars_png,
                payloads=payloads,
                fallback_urls=[None] * len(payloads),
            )
        except Exception:
            logger.warning("Failed to render group avatar composite image after fallback", exc_info=True)
            return None

    if png_bytes is None:
        return None

    return discord.File(io.BytesIO(png_bytes), filename=filename)


def _decode_circular_avatar_batch(
    *,
    payloads: Sequence[bytes | None],
    fallback_urls: Sequence[str | None],
    size: int,
) -> tuple[dict[int, Image.Image], list[int]]:
    """Decodes fetched payloads into circular RGBA images, reporting retryable decode failures."""
    decoded: dict[int, Image.Image] = {}
    retry_indices: list[int] = []

    for index, raw_bytes in enumerate(payloads):
        if raw_bytes is None:
            continue
        circle = _decode_circular_avatar(raw_bytes=raw_bytes, size=size)
        if circle is None:
            if fallback_urls[index] is not None:
                retry_indices.append(index)
            continue
        decoded[index] = circle

    return decoded, retry_indices


async def fetch_circular_avatars(
    *,
    avatar_urls_by_key: Mapping[str, Sequence[str]],
    size: int = AVATAR_CIRCLE_SIZE,
) -> dict[str, Image.Image]:
    """Concurrently fetches and decodes circular RGBA avatars keyed by `avatar_urls_by_key` keys."""
    validate_avatar_size(size=size)

    keys: list[str] = []
    candidate_urls: list[tuple[str, ...]] = []
    for key, raw_urls in avatar_urls_by_key.items():
        deduped = tuple(dict.fromkeys(url.strip() for url in raw_urls if isinstance(url, str) and url.strip()))
        if deduped:
            keys.append(key)
            candidate_urls.append(deduped)

    if not keys:
        return {}

    fetch_results = await asyncio.gather(*(_fetch_candidate_urls(urls=urls) for urls in candidate_urls))
    payloads = [payload for payload, _ in fetch_results]
    fallback_urls = [fallback_url for _, fallback_url in fetch_results]

    try:
        decoded_by_index, retry_indices = await asyncio.to_thread(
            _decode_circular_avatar_batch,
            payloads=payloads,
            fallback_urls=fallback_urls,
            size=size,
        )
    except Exception:
        logger.warning("Failed to decode circular avatars", exc_info=True)
        return {}

    if retry_indices:
        await _fetch_fallback_payloads(
            retry_indices=retry_indices,
            fallback_urls=fallback_urls,
            payloads=payloads,
        )
        retry_payloads: list[bytes | None] = [
            payloads[index] if index in retry_indices else None for index in range(len(payloads))
        ]
        try:
            retry_decoded, _ = await asyncio.to_thread(
                _decode_circular_avatar_batch,
                payloads=retry_payloads,
                fallback_urls=[None] * len(payloads),
                size=size,
            )
            decoded_by_index.update(retry_decoded)
        except Exception:
            logger.warning("Failed to decode fallback circular avatars", exc_info=True)

    return {keys[index]: image for index, image in decoded_by_index.items()}


async def _decode_square_avatar_in_thread(
    *,
    raw_bytes: bytes,
    size: int,
    error_message: str,
) -> Image.Image | None:
    """Decodes avatar bytes off the asyncio event loop, logging and returning None on failure."""
    try:
        return await asyncio.to_thread(_decode_square_avatar, raw_bytes=raw_bytes, size=size)
    except Exception:
        logger.warning("%s", error_message, exc_info=True)
        return None


async def fetch_member_avatar_image(
    *,
    member: object,
    size: int = AVATAR_FETCH_ASSET_SIZE,
) -> Image.Image | None:
    """Fetches and decodes a member's avatar into a square RGBA image, falling back to `default_avatar`."""
    validate_avatar_size(size=size)

    urls = resolve_avatar_urls(member=member, size=size)
    if not urls:
        return None

    # Try the first reachable URL (display avatar, then default avatar if HTTP fails).
    payload, fallback_url = await _fetch_candidate_urls(urls=urls)
    if payload is None:
        return None

    # Decode off the asyncio event loop so Pillow image work does not stall Discord heartbeats.
    avatar = await _decode_square_avatar_in_thread(
        raw_bytes=payload,
        size=size,
        error_message="Failed to decode member avatar image",
    )
    if avatar is not None or fallback_url is None:
        return avatar

    # If the primary avatar downloaded cleanly but failed decoding, retry using the unused default avatar URL.
    try:
        fallback_bytes = await _fetch_cached_avatar_bytes(url=fallback_url)
    except Exception as err:
        logger.warning("Failed to fetch fallback default avatar URL %s: %s", fallback_url, err)
        return None

    return await _decode_square_avatar_in_thread(
        raw_bytes=fallback_bytes,
        size=size,
        error_message="Failed to decode fallback default avatar image",
    )
