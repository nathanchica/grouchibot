from enum import StrEnum

import pytest

from utils import experimentation
from utils.experimentation import FeatureFlag, is_feature_enabled, parse_bool_env


class _FakeFeatureFlag(StrEnum):
    SAMPLE = "FEAT_SAMPLE_FLAG"


def test_feature_flag_enum_is_empty_after_cleanup() -> None:
    assert issubclass(FeatureFlag, StrEnum)
    assert list(FeatureFlag) == []


def test_is_feature_enabled_uses_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_FakeFeatureFlag.SAMPLE.value, raising=False)
    assert is_feature_enabled(_FakeFeatureFlag.SAMPLE) is False  # type: ignore[arg-type]

    monkeypatch.setattr(
        experimentation,
        "_FEATURE_FLAG_DEFAULTS",
        {_FakeFeatureFlag.SAMPLE: True},
    )
    assert is_feature_enabled(_FakeFeatureFlag.SAMPLE) is True  # type: ignore[arg-type]

    monkeypatch.setenv(_FakeFeatureFlag.SAMPLE.value, "false")
    assert is_feature_enabled(_FakeFeatureFlag.SAMPLE) is False  # type: ignore[arg-type]


@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_parse_bool_env_returns_default_for_empty_values(raw: str) -> None:
    assert parse_bool_env(value=raw, default=True, env_var="FEAT_TEST") is True
    assert parse_bool_env(value=raw, default=False, env_var="FEAT_TEST") is False


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " True ", "yes", "YES", "on", "On"])
def test_parse_bool_env_parses_truthy_values(raw: str) -> None:
    assert parse_bool_env(value=raw, default=False, env_var="FEAT_TEST") is True


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", " False ", "no", "NO", "off", "Off"])
def test_parse_bool_env_parses_falsy_values(raw: str) -> None:
    assert parse_bool_env(value=raw, default=True, env_var="FEAT_TEST") is False


def test_parse_bool_env_uses_custom_default_and_rejects_invalid_values() -> None:
    assert parse_bool_env(value=None, default=True, env_var="CUSTOM_FLAG") is True
    assert parse_bool_env(value="  ", default=True, env_var="CUSTOM_FLAG") is True
    with pytest.raises(ValueError, match="CUSTOM_FLAG"):
        parse_bool_env(value="invalid", default=False, env_var="CUSTOM_FLAG")
