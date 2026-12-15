from collections.abc import Iterator

import pytest

from data.server_config.cache import clear_server_config_cache


@pytest.fixture(autouse=True)
def _clear_caches() -> Iterator[None]:
    clear_server_config_cache()
    yield
    clear_server_config_cache()
