class ServiceError(Exception):
    """Base exception for expected domain and authorization rule rejections."""


class AdminPermissionError(ServiceError):
    """Raised when a user lacks server admin permissions for an action."""

    def __init__(self) -> None:
        super().__init__("User does not have server admin permissions")
