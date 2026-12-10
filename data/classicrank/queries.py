from collections.abc import Sequence

from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.query_handlers import (
    handle_get_classicrank_character,
    handle_get_classicrank_characters,
)


async def get_classicrank_character(
    *,
    name: str,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> ClassicRankCharacterRecord | None:
    """Returns a cached ClassicRank character snapshot from L1 cache or PostgreSQL.

    Args:
        name: Character name to look up (case-insensitive).
        world: ClassicRank world identifier (defaults to `windia`).
        use_cache: Whether to read from the in-memory L1 TTL cache when available.

    Returns:
        The matching `ClassicRankCharacterRecord`, or `None` if no snapshot is stored.
    """
    return await handle_get_classicrank_character(
        name=name,
        world=world,
        use_cache=use_cache,
    )


async def get_classicrank_characters(
    *,
    names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    use_cache: bool = True,
) -> list[ClassicRankCharacterRecord]:
    """Returns cached ClassicRank character snapshots for multiple character names.

    Args:
        names: Sequence of character names to look up (case-insensitive).
        world: ClassicRank world identifier (defaults to `windia`).
        use_cache: Whether to read from the in-memory L1 TTL cache when available.

    Returns:
        List of stored `ClassicRankCharacterRecord` rows ordered by `normalized_name` ascending.
    """
    return await handle_get_classicrank_characters(
        names=names,
        world=world,
        use_cache=use_cache,
    )
