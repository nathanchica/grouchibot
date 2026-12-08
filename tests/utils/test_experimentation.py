import pytest

from utils.experimentation import FeatureFlag, is_feature_enabled, parse_bool_env


def test_use_postgres_defaults_to_false_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FeatureFlag.USE_POSTGRES.value, raising=False)
    assert FeatureFlag.USE_POSTGRES == "FEAT_USE_POSTGRES"
    assert is_feature_enabled(FeatureFlag.USE_POSTGRES) is False


@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_use_postgres_defaults_to_false_for_empty_values(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
) -> None:
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, raw)
    assert is_feature_enabled(FeatureFlag.USE_POSTGRES) is False


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " True ", "yes", "YES", "on", "On"])
def test_use_postgres_parses_truthy_values(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
) -> None:
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, raw)
    assert is_feature_enabled(FeatureFlag.USE_POSTGRES) is True


@pytest.mark.parametrize("raw", ["0", "false", "FALSE", " False ", "no", "NO", "off", "Off"])
def test_use_postgres_parses_falsy_values(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
) -> None:
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, raw)
    assert is_feature_enabled(FeatureFlag.USE_POSTGRES) is False


def test_use_postgres_rejects_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "maybe")
    with pytest.raises(ValueError, match="FEAT_USE_POSTGRES"):
        is_feature_enabled(FeatureFlag.USE_POSTGRES)


def test_parse_bool_env_uses_custom_default_and_label() -> None:
    assert parse_bool_env(value=None, default=True, env_var="CUSTOM_FLAG") is True
    assert parse_bool_env(value="  ", default=True, env_var="CUSTOM_FLAG") is True
    with pytest.raises(ValueError, match="CUSTOM_FLAG"):
        parse_bool_env(value="invalid", default=False, env_var="CUSTOM_FLAG")
