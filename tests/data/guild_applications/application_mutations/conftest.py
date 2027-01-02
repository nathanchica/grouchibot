"""Shared fixtures for guild application lifecycle mutation tests."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from data import client
from data.guild_applications import mutation_executors
from domain.guild_applications.models import GuildApplicationKey


@pytest.fixture(autouse=True)
def _fake_db_session(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    fake_session = MagicMock()
    fake_session.flush = AsyncMock()
    tx_cm = MagicMock()
    tx_cm.__aenter__ = AsyncMock(return_value=None)
    tx_cm.__aexit__ = AsyncMock(return_value=False)
    fake_session.begin = MagicMock(return_value=tx_cm)

    @asynccontextmanager
    async def _fake_tx_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_transaction", _fake_tx_ctx)
    monkeypatch.setattr(mutation_executors, "lock_guild_applications_for_update", AsyncMock())
    monkeypatch.setattr(
        mutation_executors,
        "select_application_guild_exists_matching",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        mutation_executors,
        "select_application_guild_identity",
        AsyncMock(return_value=GuildApplicationKey(world="windia", normalized_guild_name="hive")),
    )
    yield fake_session
