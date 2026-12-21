"""Unit tests for protocol declarations and concrete conformance in `data.rotation_v2`."""

from typing import Protocol
from unittest.mock import MagicMock

from sqlalchemy.ext.asyncio import AsyncSession

from data.rotation_v2.cache import RotationChannelCache
from data.rotation_v2.protocols import (
    RotationChannelCacheProtocol,
    RotationCheckinRepository,
    RotationFillRequestRepository,
    RotationPlaytimeRepository,
    RotationRepository,
    RotationRosterRepository,
    RotationScheduleRepository,
    RotationSchedulerWakeRepository,
    RotationStructureRepository,
    RotationUnitOfWork,
)
from data.rotation_v2.repositories.checkins import SqlAlchemyRotationCheckinRepository
from data.rotation_v2.repositories.fills import SqlAlchemyRotationFillRequestRepository
from data.rotation_v2.repositories.playtime import SqlAlchemyRotationPlaytimeRepository
from data.rotation_v2.repositories.roster import SqlAlchemyRotationRosterRepository
from data.rotation_v2.repositories.rotations import SqlAlchemyRotationRepository
from data.rotation_v2.repositories.schedule import SqlAlchemyRotationScheduleRepository
from data.rotation_v2.repositories.structure import SqlAlchemyRotationStructureRepository
from data.rotation_v2.repositories.wakes import SqlAlchemyRotationSchedulerWakeRepository
from data.rotation_v2.uow import SqlAlchemyRotationUnitOfWork


def test_rotation_v2_protocols_subclass_typing_protocol():
    protocols = (
        RotationRepository,
        RotationRosterRepository,
        RotationStructureRepository,
        RotationScheduleRepository,
        RotationCheckinRepository,
        RotationFillRequestRepository,
        RotationPlaytimeRepository,
        RotationSchedulerWakeRepository,
        RotationUnitOfWork,
        RotationChannelCacheProtocol,
    )
    for proto in protocols:
        assert Protocol in proto.mro()


def test_concrete_implementations_satisfy_protocols_statically():
    session = MagicMock(spec=AsyncSession)
    rotations_repo: RotationRepository = SqlAlchemyRotationRepository(session)
    roster_repo: RotationRosterRepository = SqlAlchemyRotationRosterRepository(session)
    structure_repo: RotationStructureRepository = SqlAlchemyRotationStructureRepository(session)
    schedule_repo: RotationScheduleRepository = SqlAlchemyRotationScheduleRepository(session)
    checkins_repo: RotationCheckinRepository = SqlAlchemyRotationCheckinRepository(session)
    fills_repo: RotationFillRequestRepository = SqlAlchemyRotationFillRequestRepository(session)
    playtime_repo: RotationPlaytimeRepository = SqlAlchemyRotationPlaytimeRepository(session)
    wakes_repo: RotationSchedulerWakeRepository = SqlAlchemyRotationSchedulerWakeRepository(session)
    uow: RotationUnitOfWork = SqlAlchemyRotationUnitOfWork()
    cache: RotationChannelCacheProtocol = RotationChannelCache()

    assert all(
        obj is not None
        for obj in (
            rotations_repo,
            roster_repo,
            structure_repo,
            schedule_repo,
            checkins_repo,
            fills_repo,
            playtime_repo,
            wakes_repo,
            uow,
            cache,
        )
    )
