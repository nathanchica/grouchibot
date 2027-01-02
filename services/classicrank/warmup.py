import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime

from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from domain.classicrank.normalization import normalize_classicrank_character_name_key
from services.classicrank.actions import lookup_classicrank_characters

logger = logging.getLogger(__name__)

# Tracks background ClassicRank warmup tasks so callers and shutdown hooks can await or cancel them.
_warmup_tasks: set[asyncio.Task[None]] = set()


async def warmup_classicrank_characters(
    *,
    character_names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    curr_time: datetime | None = None,
    log_context: str | None = None,
) -> None:
    """Best-effort refreshes ClassicRank snapshots, suppressing expected lookup and auth errors."""
    context_suffix = f" ({log_context})" if log_context else ""
    try:
        await lookup_classicrank_characters(
            names=character_names,
            world=world,
            curr_time=curr_time,
        )
    except asyncio.CancelledError:
        raise
    except ClassicRankError as err:
        if err.code is not ClassicRankErrorCode.AUTH_FAILED:
            logger.warning(
                "ClassicRank warmup failed (%s)%s",
                err.code.value,
                context_suffix,
            )
    except Exception:
        logger.warning(
            "Unexpected error during ClassicRank warmup%s",
            context_suffix,
            exc_info=True,
        )


def schedule_classicrank_warmup(
    *,
    character_names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    curr_time: datetime | None = None,
    log_context: str | None = None,
) -> asyncio.Task[None] | None:
    """Schedules a non-blocking background ClassicRank batch warmup outside caller locks."""
    cleaned_names: list[str] = []
    seen: set[str] = set()
    for raw_name in character_names:
        stripped = raw_name.strip()
        if not stripped:
            continue
        key = normalize_classicrank_character_name_key(name=stripped)
        if key in seen:
            continue
        seen.add(key)
        cleaned_names.append(stripped)

    if not cleaned_names:
        return None

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None

    task = loop.create_task(
        warmup_classicrank_characters(
            character_names=tuple(cleaned_names),
            world=world,
            curr_time=curr_time,
            log_context=log_context,
        )
    )
    _warmup_tasks.add(task)
    task.add_done_callback(_warmup_tasks.discard)
    return task


async def wait_for_classicrank_warmups() -> None:
    """Awaits all currently pending background ClassicRank warmup tasks (primarily for tests)."""
    pending = tuple(_warmup_tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def cancel_classicrank_warmups() -> None:
    """Synchronously cancels and clears all tracked background ClassicRank warmup tasks."""
    for task in tuple(_warmup_tasks):
        task.cancel()
    _warmup_tasks.clear()


async def aclose_classicrank_warmups() -> None:
    """Cancels all tracked ClassicRank warmup tasks and waits for them to finish shutting down."""
    pending = tuple(_warmup_tasks)
    _warmup_tasks.clear()
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
