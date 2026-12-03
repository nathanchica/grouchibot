from services.errors import ServiceError


class ProfileInputError(ServiceError):
    """Raised when a profile command argument or attachment fails validation."""
