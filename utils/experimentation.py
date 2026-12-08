from __future__ import annotations

import os
from enum import StrEnum
from typing import Final

_TRUTHY_ENV_VALUES: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV_VALUES: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})


class FeatureFlag(StrEnum):
    """Experimentation feature flags backed by boolean environment variables."""

    USE_POSTGRES = "FEAT_USE_POSTGRES"


_FEATURE_FLAG_DEFAULTS: Final[dict[FeatureFlag, bool]] = {
    FeatureFlag.USE_POSTGRES: False,
}


def parse_bool_env(*, value: str | None, default: bool = False, env_var: str = "") -> bool:
    """Parses an optional boolean environment variable string."""
    if value is None:
        return default
    normalized = value.strip().lower()
    if not normalized:
        return default
    if normalized in _TRUTHY_ENV_VALUES:
        return True
    if normalized in _FALSY_ENV_VALUES:
        return False

    label = env_var or "boolean setting"
    raise ValueError(
        f"Invalid boolean value {value!r} for {label}; expected one of true/false, 1/0, yes/no, or on/off."
    )


def is_feature_enabled(flag: FeatureFlag) -> bool:
    """Returns whether `flag` is enabled via its environment variable."""
    default = _FEATURE_FLAG_DEFAULTS.get(flag, False)
    return parse_bool_env(value=os.getenv(flag.value), default=default, env_var=flag.value)
