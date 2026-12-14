from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from data.party.models import Party
from data.rotation.models import Rotation
from data.rotation.types import CachedChannelBinding


def _row_to_cached_channel_binding(row: Any) -> CachedChannelBinding:
    """Converts a database row from `parties` joined with `rotations` into a `CachedChannelBinding`."""
    return CachedChannelBinding(
        server_id=int(row.server_id),
        channel_id=int(row.channel_id),
        party_id=row.id,
        party_kind=row.party_kind,
        alias=row.alias,
        rotation_status=row.rotation_status,
    )


async def select_all_channel_bindings(*, session: AsyncSession) -> list[CachedChannelBinding]:
    """Selects all channel-bound parties and rotations across every server for startup preloading.

    Args:
        session: Active SQLAlchemy async session.

    Returns:
        List of `CachedChannelBinding` records ordered by `server_id` and `channel_id` ascending.
    """
    statement = (
        select(
            Party.server_id,
            Party.channel_id,
            Party.id,
            Party.party_kind,
            Party.alias,
            Rotation.status.label("rotation_status"),
        )
        .outerjoin(Rotation, Rotation.id == Party.id)
        .where(Party.channel_id.is_not(None))
        .order_by(Party.server_id.asc(), Party.channel_id.asc())
    )
    result = await session.execute(statement)
    return [_row_to_cached_channel_binding(row) for row in result.all()]


async def select_server_channel_bindings(
    *,
    session: AsyncSession,
    server_id: int,
) -> list[CachedChannelBinding]:
    """Selects all channel-bound parties and rotations for a single server.

    Args:
        session: Active SQLAlchemy async session.
        server_id: Normalized server Discord snowflake ID.

    Returns:
        List of `CachedChannelBinding` records for `server_id` ordered by `channel_id` ascending.
    """
    statement = (
        select(
            Party.server_id,
            Party.channel_id,
            Party.id,
            Party.party_kind,
            Party.alias,
            Rotation.status.label("rotation_status"),
        )
        .outerjoin(Rotation, Rotation.id == Party.id)
        .where(Party.server_id == server_id, Party.channel_id.is_not(None))
        .order_by(Party.channel_id.asc())
    )
    result = await session.execute(statement)
    return [_row_to_cached_channel_binding(row) for row in result.all()]
