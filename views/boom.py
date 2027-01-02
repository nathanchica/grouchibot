import asyncio
import io
import logging
from functools import lru_cache
from pathlib import Path
from typing import Final, assert_never

import discord
from PIL import Image, ImageOps

from utils.avatars import fetch_member_avatar_image, validate_avatar_size
from utils.mentions import UserMentionErrorReason

logger = logging.getLogger(__name__)

BOOM_OVERLAY_PATH: Final[Path] = Path(__file__).resolve().parents[1] / "assets" / "images" / "maplestory-destroyed.png"
BOOM_AVATAR_SIZE: Final[int] = 256
BOOM_OVERLAY_MAX_SIZE: Final[int] = 240
BOOM_IMAGE_FILENAME: Final[str] = "boom.png"
BOOM_RENDER_ERROR: Final[str] = "Failed to generate the boom image. Please try again later."


@lru_cache(maxsize=4)
def _load_boom_overlay(*, overlay_path: Path, max_size: int) -> Image.Image:
    """Loads, trims transparent padding from, and proportionally scales the boom overlay image."""
    validate_avatar_size(size=max_size, name="max_size")
    with Image.open(overlay_path) as opened:
        rgba = opened.convert("RGBA")

    # Trim transparent outer padding so the visible banner centers accurately on the avatar.
    bbox = rgba.getchannel("A").getbbox()
    if bbox is None:
        raise ValueError(f"Boom overlay image has no visible pixels: {overlay_path}")

    cropped = rgba.crop(bbox)
    # Use contain so the overlay preserves its natural aspect ratio without stretching or warping.
    return ImageOps.contain(cropped, (max_size, max_size), method=Image.Resampling.LANCZOS)


def _render_boom_avatar_png(
    *,
    avatar: Image.Image,
    overlay_path: Path = BOOM_OVERLAY_PATH,
    max_overlay_size: int = BOOM_OVERLAY_MAX_SIZE,
) -> bytes:
    """Composites the centered boom overlay onto a copy of `avatar` and encodes it as PNG bytes."""
    validate_avatar_size(size=max_overlay_size, name="max_overlay_size")

    # Convert into a fresh RGBA image so we never modify the caller's Image object in place.
    canvas = avatar.convert("RGBA")
    effective_max = min(max_overlay_size, canvas.width, canvas.height)
    overlay = _load_boom_overlay(overlay_path=overlay_path, max_size=effective_max)

    dest_x = (canvas.width - overlay.width) // 2
    dest_y = (canvas.height - overlay.height) // 2
    canvas.alpha_composite(overlay, dest=(dest_x, dest_y))

    output = io.BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue()


def clear_boom_overlay_cache() -> None:
    """Clears the cached boom overlay images."""
    _load_boom_overlay.cache_clear()


def format_boom_parse_error(*, reason: UserMentionErrorReason) -> str:
    """Formats a user-facing error message for invalid `@bot boom` target arguments."""
    match reason:
        case "missing":
            return "Please mention a user to boom (Usage: `boom @user`)."
        case "role":
            return "You cannot boom a role! Please mention a user instead."
        case "mass_mention":
            return "You cannot boom `@everyone` or `@here`! Please mention a user instead."
        case "multiple" | "too_many":
            return "Please mention only one user to boom (Usage: `boom @user`)."
        case "invalid_trailing":
            return "Usage: `boom @user`"
        case _:
            assert_never(reason)


def format_boom_member_not_found(*, user_id: int) -> str:
    """Formats the error reply when a mentioned user cannot be resolved in the server."""
    return f"Could not find server member <@{user_id}>."


async def build_boom_avatar_file(
    *,
    member: object,
    avatar_size: int = BOOM_AVATAR_SIZE,
    overlay_path: Path = BOOM_OVERLAY_PATH,
    max_overlay_size: int = BOOM_OVERLAY_MAX_SIZE,
    filename: str = BOOM_IMAGE_FILENAME,
) -> discord.File | None:
    """Fetches `member`'s avatar, overlays the boom banner centered on it, and returns a `discord.File`."""
    validate_avatar_size(size=avatar_size, name="avatar_size")
    validate_avatar_size(size=max_overlay_size, name="max_overlay_size")
    if max_overlay_size > avatar_size:
        raise ValueError("max_overlay_size must not exceed avatar_size")

    avatar = await fetch_member_avatar_image(member=member, size=avatar_size)
    if avatar is None:
        return None

    # Offload Pillow loading, resizing, compositing, and PNG encoding off the asyncio event loop.
    try:
        png_bytes = await asyncio.to_thread(
            _render_boom_avatar_png,
            avatar=avatar,
            overlay_path=overlay_path,
            max_overlay_size=max_overlay_size,
        )
    except Exception:
        logger.exception("Failed to render boom avatar image")
        return None

    return discord.File(io.BytesIO(png_bytes), filename=filename)
