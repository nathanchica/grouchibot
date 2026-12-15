from collections.abc import Iterator

import pytest

from data.rotation.cache import clear_rotation_channel_cache
from data.server_config.cache import clear_server_config_cache
from services.classicrank.actions import clear_classicrank_caches
from services.classicrank.warmup import cancel_classicrank_warmups


@pytest.fixture(autouse=True)
def _clear_rotation_test_state() -> Iterator[None]:
    """Resets in-memory caches and background ClassicRank warmup tasks around every test."""
    clear_server_config_cache()
    clear_rotation_channel_cache()
    clear_classicrank_caches()
    cancel_classicrank_warmups()
    yield
    cancel_classicrank_warmups()
    clear_classicrank_caches()
    clear_rotation_channel_cache()
    clear_server_config_cache()
