from collections.abc import Iterator

import pytest

from utils.experimentation import FeatureFlag


@pytest.fixture(autouse=True)
def _reset_feature_flags(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensures `.env` or shell feature-flag overrides never leak into tests unexpectedly."""
    for flag in FeatureFlag:
        monkeypatch.delenv(flag.value, raising=False)
    yield
