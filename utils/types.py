from typing import Final


class UnsetType:
    """Sentinel type distinguishing omitted optional fields or arguments from explicit None."""


UNSET: Final[UnsetType] = UnsetType()
