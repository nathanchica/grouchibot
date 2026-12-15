from sqlalchemy.ext.asyncio import AsyncSession

from data.common.pagination import compute_page_bounds
from data.common.retry import run_read
from data.common.types import SnowflakeInput, UUIDInput
from data.rotation import executors
from data.rotation.constants import DEFAULT_ROTATION_MEMBERS_PAGE_SIZE, DEFAULT_ROTATION_PAGE_SIZE, RotationStatus
from data.rotation.models import Rotation
from data.rotation.types import RotationListPage, RotationMembersPage, RotationSummary
from data.rotation.validators import (
    GetRotationInput,
    GetRotationMembersInput,
    GetRotationsInput,
    GetRotationSummaryInput,
)


async def handle_get_rotation(
    *,
    server_id: SnowflakeInput | None = None,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
) -> Rotation | None:
    """Validates lookup args and fetches a `Rotation` by UUID, `(server_id, alias)`, or `(server_id, channel_id)`."""
    params = GetRotationInput(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
    )

    async def _read(session: AsyncSession) -> Rotation | None:
        return await executors.select_rotation(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            alias=params.alias,
            channel_id=params.channel_id,
        )

    return await run_read(_read)


async def handle_get_rotations(
    *,
    server_id: SnowflakeInput,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_PAGE_SIZE,
    alias_prefix: str = "",
    status: RotationStatus | str | None = None,
) -> RotationListPage:
    """Validates list filters and loads a paginated slice of rotations ordered by `alias`."""
    params = GetRotationsInput(
        server_id=server_id,
        page=page,
        page_size=page_size,
        alias_prefix=alias_prefix,
        status=status,
    )

    if params.alias_prefix is None:
        return RotationListPage(
            entries=(),
            page=0,
            page_size=params.page_size,
            total_count=0,
            total_pages=1,
        )

    async def _read(session: AsyncSession) -> RotationListPage:
        total_count = await executors.count_rotations(
            session=session,
            server_id=params.server_id,
            alias_prefix=params.alias_prefix,
            status=params.status,
        )
        bounds = compute_page_bounds(
            total_count=total_count,
            page=params.page,
            page_size=params.page_size,
        )
        if bounds.total_count == 0:
            return RotationListPage(
                entries=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        entries = await executors.select_rotations_page(
            session=session,
            server_id=params.server_id,
            offset=bounds.offset,
            limit=bounds.page_size,
            alias_prefix=params.alias_prefix,
            status=params.status,
        )
        return RotationListPage(
            entries=tuple(entries),
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    return await run_read(_read)


async def handle_get_rotation_summary(
    *,
    server_id: SnowflakeInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    member_user_id: SnowflakeInput | None = None,
) -> RotationSummary | None:
    """Validates lookup args and returns compact rotation metadata, teams, and roster count."""
    params = GetRotationSummaryInput(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        member_user_id=member_user_id,
    )

    async def _read(session: AsyncSession) -> RotationSummary | None:
        return await executors.select_rotation_summary(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            alias=params.alias,
            channel_id=params.channel_id,
            member_user_id=params.member_user_id,
        )

    return await run_read(_read)


async def handle_get_rotation_members(
    *,
    server_id: SnowflakeInput,
    rotation_id: UUIDInput | None = None,
    alias: str | None = None,
    channel_id: SnowflakeInput | None = None,
    page: int = 0,
    page_size: int = DEFAULT_ROTATION_MEMBERS_PAGE_SIZE,
    leaders_first: bool = True,
) -> RotationMembersPage | None:
    """Validates lookup/pagination args and returns a paginated slice of rotation roster members."""
    params = GetRotationMembersInput(
        server_id=server_id,
        rotation_id=rotation_id,
        alias=alias,
        channel_id=channel_id,
        page=page,
        page_size=page_size,
        leaders_first=leaders_first,
    )

    async def _read(session: AsyncSession) -> RotationMembersPage | None:
        resolved_rotation_id = await executors.resolve_rotation_id(
            session=session,
            server_id=params.server_id,
            rotation_id=params.rotation_id,
            alias=params.alias,
            channel_id=params.channel_id,
        )
        if resolved_rotation_id is None:
            return None

        total_count = await executors.count_rotation_members(
            session=session,
            rotation_id=resolved_rotation_id,
        )
        bounds = compute_page_bounds(
            total_count=total_count,
            page=params.page,
            page_size=params.page_size,
        )
        if bounds.total_count == 0:
            return RotationMembersPage(
                members=(),
                page=bounds.page,
                page_size=bounds.page_size,
                total_count=0,
                total_pages=bounds.total_pages,
            )

        members = await executors.select_rotation_members_page(
            session=session,
            rotation_id=resolved_rotation_id,
            offset=bounds.offset,
            limit=bounds.page_size,
            leaders_first=params.leaders_first,
        )
        return RotationMembersPage(
            members=tuple(members),
            page=bounds.page,
            page_size=bounds.page_size,
            total_count=bounds.total_count,
            total_pages=bounds.total_pages,
        )

    return await run_read(_read)
