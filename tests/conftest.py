from collections.abc import Iterator

import pytest

from utils.experimentation import FeatureFlag
from utils.metrics import set_metrics_collector


@pytest.fixture(autouse=True)
def _reset_feature_flags(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensures `.env` or shell feature-flag overrides never leak into tests unexpectedly."""
    for flag in FeatureFlag:
        monkeypatch.delenv(flag.value, raising=False)
    yield


@pytest.fixture(autouse=True)
def _reset_metrics_collector() -> Iterator[None]:
    """Ensures no global `MetricsCollector` leaks across tests."""
    set_metrics_collector(None)
    yield
    set_metrics_collector(None)
