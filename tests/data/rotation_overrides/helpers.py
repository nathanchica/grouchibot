from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from data.rotation.constants import (
    RotationCheckinStatus,
    RotationFillReason,
    RotationFillStatus,
    RotationShiftSource,
)
from data.rotation.models import RotationFillRequest, RotationShift


def compile_pg(statement: object) -> tuple[str, dict[str, object]]:
    """Compiles a SQLAlchemy statement with the PostgreSQL dialect for SQL/param assertions."""
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
    return " ".join(str(compiled).split()), dict(compiled.params)


def mock_session() -> MagicMock:
    """Creates a mock async SQLAlchemy session with async query/flush methods."""
    session = MagicMock(spec=AsyncSession)
    session.scalar = AsyncMock()
    session.scalars = AsyncMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    session.expunge = MagicMock()
    return session


def make_shift(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    user_id: int,
    start_utc: datetime,
    end_utc: datetime,
    source: RotationShiftSource = RotationShiftSource.AUTO,
    checkin_status: RotationCheckinStatus = RotationCheckinStatus.PENDING,
    checkin_message_id: int | None = None,
    server_id: int = 111,
) -> RotationShift:
    """Builds a `RotationShift` ORM instance for unit tests."""
    return RotationShift(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        server_id=server_id,
        user_id=user_id,
        start_utc=start_utc,
        end_utc=end_utc,
        source=source,
        checkin_status=checkin_status,
        checkin_message_id=checkin_message_id,
        checkin_pinged_at=start_utc - timedelta(minutes=15)
        if checkin_status in (RotationCheckinStatus.PINGED, RotationCheckinStatus.SEEKING_FILL)
        else None,
        created_at=start_utc,
        updated_at=start_utc,
    )


def make_fill_request(
    *,
    rotation_id: UUID,
    slot_id: UUID,
    gap_start_utc: datetime,
    gap_end_utc: datetime,
    shift_id: UUID | None = None,
    prompt_message_id: int | None = None,
) -> RotationFillRequest:
    """Builds an active `RotationFillRequest` ORM instance for unit tests."""
    return RotationFillRequest(
        id=uuid4(),
        rotation_id=rotation_id,
        slot_id=slot_id,
        shift_id=shift_id,
        requested_by_user_id=None,
        reason=RotationFillReason.SLOT_VACATED if shift_id is None else RotationFillReason.COVER_REQUESTED,
        gap_start_utc=gap_start_utc,
        gap_end_utc=gap_end_utc,
        status=RotationFillStatus.ACTIVE,
        pinged_user_ids=[],
        next_escalation_at=None,
        prompt_message_id=prompt_message_id,
        created_at=gap_start_utc,
        updated_at=gap_start_utc,
    )
