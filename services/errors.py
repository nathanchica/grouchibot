from data.common.errors import DatabaseUnavailableError


class ServerConfigLookupError(DatabaseUnavailableError):
    """Raised when server configuration cannot be loaded due to a database failure."""


class TimeoutLookupError(DatabaseUnavailableError):
    """Raised when an active user timeout lookup fails due to a database failure."""


class RestrictionVerificationError(RuntimeError):
    """Raised when a user's guild roles cannot be verified against a configured role blocklist."""
