"""Unit tests for protocol declarations in `data.rotation_v2.protocols`."""

from typing import Protocol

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
