from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from data.classicrank import executors
from data.classicrank.cache import (
    get_cached_classicrank_character,
    get_cached_classicrank_characters,
)
from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.validators import GetClassicRankCharacterInput, GetClassicRankCharactersInput
from data.common.retry import run_read


async def handle_get_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> ClassicRankCharacterRecord | None:
    """Validates inputs and returns a cached or DB-loaded ClassicRank character snapshot.

    Args:
        name: Character name to look up (normalized case-insensitively).
        world: ClassicRank world identifier.
        use_cache: Whether to read through the in-memory L1 TTL cache.

    Returns:
        The matching `ClassicRankCharacterRecord`, or `None` if absent.
    """
    params = GetClassicRankCharacterInput(world=world, name=name, use_cache=use_cache)

    if params.use_cache:
        return await get_cached_classicrank_character(
            world=params.world,
            normalized_name=params.normalized_name,
        )

    async def _read(session: AsyncSession) -> ClassicRankCharacterRecord | None:
        return await executors.select_classicrank_character(
            session=session,
            world=params.world,
            normalized_name=params.normalized_name,
        )

    return await run_read(_read)


async def handle_get_classicrank_characters(
    *,
    names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> list[ClassicRankCharacterRecord]:
    """Validates inputs and returns cached or DB-loaded ClassicRank character snapshots for a batch of names.

    Args:
        names: Sequence of character names to look up.
        world: ClassicRank world identifier.
        use_cache: Whether to read through the in-memory L1 TTL cache.

    Returns:
        List of matching `ClassicRankCharacterRecord` rows ordered by `normalized_name` ascending.
    """
    params = GetClassicRankCharactersInput(world=world, names=names, use_cache=use_cache)
    unique_keys = params.normalized_names
    if not unique_keys:
        return []

    if params.use_cache:
        return await get_cached_classicrank_characters(
            world=params.world,
            normalized_names=unique_keys,
        )

    async def _read(session: AsyncSession) -> list[ClassicRankCharacterRecord]:
        return await executors.select_classicrank_characters(
            session=session,
            world=params.world,
            normalized_names=unique_keys,
        )

    return await run_read(_read)
