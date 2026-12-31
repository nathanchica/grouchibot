from dataclasses import FrozenInstanceError
from unittest.mock import patch

import pytest

from services.classicrank.lookup_cache import (
    CharacterLookupKey,
    InflightLookupKey,
    LookupCacheState,
    clear_classicrank_caches,
    get_lookup_cache_state,
    is_lookup_cache_state_active,
)


def test_lookup_cache_keys_are_frozen_kw_only_and_hashable() -> None:
    char_key_1 = CharacterLookupKey(world="windia", lookup_key="asianeu")
    char_key_2 = CharacterLookupKey(world="windia", lookup_key="asianeu")
    char_key_swapped = CharacterLookupKey(world="asianeu", lookup_key="windia")

    assert char_key_1 == char_key_2
    assert hash(char_key_1) == hash(char_key_2)
    assert char_key_1 != char_key_swapped
    assert char_key_1 != ("windia", "asianeu")

    with pytest.raises(TypeError):
        CharacterLookupKey("windia", "asianeu")  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        char_key_1.world = "bera"  # type: ignore[misc]

    inflight_strict = InflightLookupKey(
        client_id=1,
        world="windia",
        lookup_key="asianeu",
        allow_stale_fallback=False,
    )
    inflight_fallback = InflightLookupKey(
        client_id=1,
        world="windia",
        lookup_key="asianeu",
        allow_stale_fallback=True,
    )
    assert inflight_strict != inflight_fallback
    assert hash(inflight_strict) != hash(inflight_fallback) or inflight_strict != inflight_fallback
    assert len({inflight_strict, inflight_fallback}) == 2

    with pytest.raises(TypeError):
        InflightLookupKey(1, "windia", "asianeu", False)  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        inflight_strict.allow_stale_fallback = True  # type: ignore[misc]


def test_lookup_cache_state_negative_cache_helpers() -> None:
    state = LookupCacheState()
    assert not state.is_negative_cached(world="windia", lookup_key="ghost")

    state.mark_negative(world="windia", lookup_key="ghost")
    assert state.is_negative_cached(world="windia", lookup_key="ghost")
    assert not state.is_negative_cached(world="bera", lookup_key="ghost")

    state.clear_negative(world="windia", lookup_key="ghost")
    assert not state.is_negative_cached(world="windia", lookup_key="ghost")

    # Clearing an absent entry is a safe no-op.
    state.clear_negative(world="windia", lookup_key="missing")
    assert not state.is_negative_cached(world="windia", lookup_key="missing")


def test_clear_classicrank_caches_swaps_state_and_clears_data_layer_cache() -> None:
    old_state = get_lookup_cache_state()
    old_state.mark_negative(world="windia", lookup_key="ghost")
    assert is_lookup_cache_state_active(state=old_state) is True

    with patch("services.classicrank.lookup_cache.clear_classicrank_character_cache") as mock_clear_l1:
        clear_classicrank_caches()

    mock_clear_l1.assert_called_once_with()
    new_state = get_lookup_cache_state()
    assert new_state is not old_state
    assert is_lookup_cache_state_active(state=old_state) is False
    assert is_lookup_cache_state_active(state=new_state) is True
    assert not new_state.is_negative_cached(world="windia", lookup_key="ghost")
