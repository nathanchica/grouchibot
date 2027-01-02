import logging
from collections.abc import Mapping, Sequence

from data.classicrank.models import ClassicRankCharacterRecord
from data.classicrank.queries import get_classicrank_characters
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.normalization import (
    normalize_bounded_classicrank_name,
    normalize_classicrank_character_name_key,
)

logger = logging.getLogger(__name__)


async def load_cached_classicrank_characters(
    *,
    character_names: Sequence[str],
    world: str = CLASSICRANK_DEFAULT_WORLD,
    log_context: str | None = None,
) -> dict[str, ClassicRankCharacterRecord]:
    """Loads cached ClassicRank snapshots keyed by normalized name, returning `{}` on error."""
    valid_char_names: list[str] = []
    seen_keys: set[str] = set()
    for raw_name in character_names:
        bounded = normalize_bounded_classicrank_name(name=raw_name)
        if bounded is None:
            continue
        key = normalize_classicrank_character_name_key(name=bounded)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        valid_char_names.append(bounded)

    if not valid_char_names:
        return {}

    try:
        records = await get_classicrank_characters(
            names=valid_char_names,
            world=world,
            use_cache=True,
        )
        return {record.normalized_name: record for record in records}
    except Exception:
        context_suffix = f" ({log_context})" if log_context else ""
        logger.warning(
            "Failed to load cached ClassicRank snapshots%s",
            context_suffix,
            exc_info=True,
        )
        return {}


def lookup_cached_classicrank_record(
    *,
    records_by_key: Mapping[str, ClassicRankCharacterRecord],
    character_name: str | None,
) -> ClassicRankCharacterRecord | None:
    """Looks up `character_name` in a mapping returned by `load_cached_classicrank_characters`."""
    if character_name is None:
        return None
    bounded = normalize_bounded_classicrank_name(name=character_name)
    if bounded is None:
        return None
    return records_by_key.get(normalize_classicrank_character_name_key(name=bounded))
