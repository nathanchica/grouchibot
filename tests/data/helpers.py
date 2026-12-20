"""Shared test helpers for data-layer executor, handler, and cache test modules."""

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import ClauseElement


class FakePGError(Exception):
    """Lightweight stand-in for psycopg errors carrying `sqlstate` and `diag.constraint_name`."""

    def __init__(self, *, sqlstate: str, constraint_name: str | None = None) -> None:
        super().__init__(constraint_name or sqlstate)
        self.sqlstate = sqlstate
        self.diag = SimpleNamespace(constraint_name=constraint_name)


def compile_pg(statement: ClauseElement) -> tuple[str, dict[str, object]]:
    """Compiles a SQLAlchemy statement against the PostgreSQL dialect and returns `(sql, params)`."""
    compiled = statement.compile(dialect=postgresql.dialect())
    return " ".join(str(compiled).split()), dict(compiled.params or {})


def await_args(mock: AsyncMock) -> tuple[Any, ...]:
    """Returns positional arguments from an `AsyncMock`'s latest await call after asserting it ran."""
    assert mock.await_args is not None
    return mock.await_args.args


def await_kwargs(mock: AsyncMock) -> Mapping[str, Any]:
    """Returns keyword arguments from an `AsyncMock`'s latest await call after asserting it ran."""
    assert mock.await_args is not None
    return mock.await_args.kwargs
