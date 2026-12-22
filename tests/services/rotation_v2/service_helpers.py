"""Shared unit-test helpers for `services.rotation_v2` tests."""

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock


def guard_post_commit(name: str, is_committed: Callable[[], bool], fn: AsyncMock) -> AsyncMock:
    """Wraps an async repository mock so calling it after `uow.commit()` fails the test."""

    async def _wrapped(*args: Any, **kwargs: Any) -> Any:
        if is_committed():
            raise AssertionError(f"Repository method '{name}' called after uow.commit()")
        return await fn(*args, **kwargs)

    return AsyncMock(side_effect=_wrapped)
