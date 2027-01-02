from collections.abc import AsyncIterator, Iterator

import pytest

from data.guild_applications.cache.lifecycle import clear_guild_applications_caches
from data.rotation_v2.cache import clear_rotation_channel_cache as clear_rotation_v2_channel_cache
from data.server_config.cache import clear_server_config_cache
from data.timeout.cache import clear_user_timeout_cache
from handlers.rotation_v2.roles import clear_rotation_role_meta_locks
from handlers.rotation_v2.runtime import clear_rotation_v2_runtime
from services.classicrank.client import close_classicrank_client
from services.classicrank.lookup_cache import clear_classicrank_caches
from services.guild_applications.locks import clear_guild_applications_locks
from services.party.scheduler import set_party_expiration_scheduler
from services.rotation_hooks import clear_rotation_hook_listeners
from services.rotation_v2.sticky import clear_sticky_board_store
from utils.avatars import clear_avatar_cache
from utils.experimentation import FeatureFlag
from utils.metrics import set_metrics_collector
from views.boom import clear_boom_overlay_cache
from views.card_image import clear_card_font_caches
from views.classicrank.levelup_image import clear_levelup_image_caches
from views.rotation_v2.common import clear_rotation_v2_view_runtime


@pytest.fixture(autouse=True)
def _reset_feature_flags(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensures `.env` or shell feature-flag overrides never leak into tests unexpectedly."""
    for flag in FeatureFlag:
        monkeypatch.delenv(flag.value, raising=False)
    yield


@pytest.fixture(autouse=True)
async def _reset_classicrank_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Ensures ClassicRank env overrides and singleton clients never leak across tests."""
    monkeypatch.delenv("CLASSICRANK_API_KEY", raising=False)
    monkeypatch.delenv("CLASSICRANK_USER_AGENT", raising=False)
    clear_classicrank_caches()
    await close_classicrank_client()
    yield
    clear_classicrank_caches()
    await close_classicrank_client()


@pytest.fixture(autouse=True)
def _reset_metrics_collector() -> Iterator[None]:
    """Ensures no global `MetricsCollector` leaks across tests."""
    set_metrics_collector(None)
    yield
    set_metrics_collector(None)


@pytest.fixture(autouse=True)
def _reset_party_expiration_scheduler() -> Iterator[None]:
    """Ensures no global `PartyExpirationScheduler` leaks across tests."""
    set_party_expiration_scheduler(None)
    yield
    set_party_expiration_scheduler(None)


@pytest.fixture(autouse=True)
def _reset_rotation_hook_listeners() -> Iterator[None]:
    """Ensures no global rotation hook listeners leak across tests."""
    clear_rotation_hook_listeners()
    yield
    clear_rotation_hook_listeners()


@pytest.fixture(autouse=True)
def _reset_restriction_caches() -> Iterator[None]:
    """Ensures startup-preloaded authoritative caches never leak across tests."""
    clear_server_config_cache()
    clear_user_timeout_cache()
    yield
    clear_server_config_cache()
    clear_user_timeout_cache()


@pytest.fixture(autouse=True)
def _reset_rotation_v2_runtime_caches() -> Iterator[None]:
    """Ensures rotation v2 default channel cache, sticky board store, and runtimes never leak across tests."""
    clear_rotation_v2_channel_cache()
    clear_sticky_board_store()
    clear_rotation_v2_view_runtime()
    clear_rotation_v2_runtime()
    clear_rotation_role_meta_locks()
    yield
    clear_rotation_v2_channel_cache()
    clear_sticky_board_store()
    clear_rotation_v2_view_runtime()
    clear_rotation_v2_runtime()
    clear_rotation_role_meta_locks()


@pytest.fixture(autouse=True)
def _reset_boom_overlay_cache() -> Iterator[None]:
    """Ensures cached boom overlay images never leak across tests."""
    clear_boom_overlay_cache()
    yield
    clear_boom_overlay_cache()


@pytest.fixture(autouse=True)
def _reset_avatar_cache() -> Iterator[None]:
    """Ensures cached avatar downloads and loop-scoped semaphores never leak across tests."""
    clear_avatar_cache()
    yield
    clear_avatar_cache()


@pytest.fixture(autouse=True)
def _reset_guild_applications_caches() -> Iterator[None]:
    """Ensures startup-preloaded guild applications caches and indexes never leak across tests."""
    clear_guild_applications_caches()
    yield
    clear_guild_applications_caches()


@pytest.fixture(autouse=True)
def _reset_guild_applications_locks() -> Iterator[None]:
    """Ensures process-wide guild applications lock registries never leak across tests."""
    clear_guild_applications_locks()
    yield
    clear_guild_applications_locks()


@pytest.fixture(autouse=True)
def _reset_card_font_caches() -> Iterator[None]:
    """Ensures cached card fonts, fallback stacks, and parsed cmap tables never leak across tests."""
    clear_card_font_caches()
    clear_levelup_image_caches()
    yield
    clear_card_font_caches()
    clear_levelup_image_caches()
