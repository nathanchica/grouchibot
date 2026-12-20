from datetime import datetime
from typing import TypeGuard


def is_strict_int(value: object) -> TypeGuard[int]:
    """Returns True when `value` is a non-bool `int`."""
    return isinstance(value, int) and not isinstance(value, bool)


def is_strict_number(value: object) -> TypeGuard[int | float]:
    """Returns True when `value` is a non-bool `int` or `float`."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def is_strict_int_or_str(value: object) -> TypeGuard[int | str]:
    """Returns True when `value` is a `str` or a non-bool `int`."""
    return isinstance(value, str) or is_strict_int(value)


def is_datetime(value: object) -> TypeGuard[datetime]:
    """Returns True when `value` is a `datetime` instance."""
    return isinstance(value, datetime)
