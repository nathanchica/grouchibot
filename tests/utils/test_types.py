from uuid import UUID

from utils.types import UNSET, SnowflakeInput, UnsetType, UUIDInput


def test_common_utils_types() -> None:
    assert type(UNSET) is UnsetType
    assert SnowflakeInput == (int | str)
    assert UUIDInput == (UUID | str)
