"""Shared SQL-free value types and conversion helpers for guild application lookup indexes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from utils.validation import require_positive_int


@dataclass(frozen=True, slots=True, kw_only=True)
class TrackedApplicationThread:
    """Lightweight reverse lookup entry mapping a Discord thread ID to an application."""

    thread_id: int
    server_id: int
    application_id: int
    applicant_user_id: int

    def __post_init__(self) -> None:
        require_positive_int(value=self.thread_id, name="thread_id")
        require_positive_int(value=self.server_id, name="server_id")
        require_positive_int(value=self.application_id, name="application_id")
        require_positive_int(value=self.applicant_user_id, name="applicant_user_id")


@dataclass(frozen=True, slots=True, kw_only=True)
class TrackedApplicationIndexRow:
    """Lightweight projection row used to populate both guild application startup indexes."""

    application_id: int
    server_id: int
    applicant_user_id: int
    thread_id: int | None = None

    def __post_init__(self) -> None:
        require_positive_int(value=self.application_id, name="application_id")
        require_positive_int(value=self.server_id, name="server_id")
        require_positive_int(value=self.applicant_user_id, name="applicant_user_id")
        if self.thread_id is not None:
            require_positive_int(value=self.thread_id, name="thread_id")


def rows_to_tracked_threads(
    *,
    rows: Sequence[TrackedApplicationIndexRow],
) -> tuple[TrackedApplicationThread, ...]:
    """Converts index projection rows that carry a `thread_id` into tracked thread entries."""
    return tuple(
        TrackedApplicationThread(
            thread_id=row.thread_id,
            server_id=row.server_id,
            application_id=row.application_id,
            applicant_user_id=row.applicant_user_id,
        )
        for row in rows
        if row.thread_id is not None
    )
