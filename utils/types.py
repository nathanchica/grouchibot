from typing import Final
from uuid import UUID

SnowflakeInput = int | str
UUIDInput = UUID | str


class UnsetType:
    """Sentinel type distinguishing omitted optional fields or arguments from explicit None."""


UNSET: Final[UnsetType] = UnsetType()
