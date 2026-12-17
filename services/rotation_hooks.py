import logging
from collections.abc import Callable
from types import MethodType

from utils.types import UNSET, UnsetType

logger = logging.getLogger(__name__)

type UserUpdatedHook = Callable[[int, int | None], None]
type ServerConfigUpdatedHook = Callable[[int], None]

_on_user_updated: UserUpdatedHook | None = None
_on_server_config_updated: ServerConfigUpdatedHook | None = None


def _same_listener(registered: object, expected: object) -> bool:
    """Matches either identical callables or distinct bound-method wrappers for the same instance and function."""
    if registered is expected:
        return True
    if isinstance(registered, MethodType) and isinstance(expected, MethodType):
        return registered.__self__ is expected.__self__ and registered.__func__ is expected.__func__
    return False


def register_rotation_hook_listeners(
    *,
    on_user_updated: UserUpdatedHook | UnsetType | None = UNSET,
    on_server_config_updated: ServerConfigUpdatedHook | UnsetType | None = UNSET,
) -> None:
    """Registers process-wide listeners for rotation user and server-config updates.

    Omitted parameters leave their existing listener slot unchanged; pass `None`
    explicitly to clear a slot.
    """
    global _on_user_updated, _on_server_config_updated
    if not isinstance(on_user_updated, UnsetType):
        _on_user_updated = on_user_updated
    if not isinstance(on_server_config_updated, UnsetType):
        _on_server_config_updated = on_server_config_updated


def clear_rotation_hook_listeners(
    *,
    on_user_updated: UserUpdatedHook | None = None,
    on_server_config_updated: ServerConfigUpdatedHook | None = None,
) -> None:
    """Clears all rotation hook listeners, or only the slots matching the supplied callables."""
    global _on_user_updated, _on_server_config_updated
    if on_user_updated is None and on_server_config_updated is None:
        _on_user_updated = None
        _on_server_config_updated = None
        return

    # Guard each slot by identity so an older cog unload never clears a newer replacement listener.
    if (
        on_user_updated is not None
        and _on_user_updated is not None
        and _same_listener(_on_user_updated, on_user_updated)
    ):
        _on_user_updated = None

    if (
        on_server_config_updated is not None
        and _on_server_config_updated is not None
        and _same_listener(_on_server_config_updated, on_server_config_updated)
    ):
        _on_server_config_updated = None


def notify_rotation_user_updated(*, user_id: int, server_id: int | None = None) -> None:
    """Notifies the registered rotation listener that a user's eligibility, availability, or restriction changed."""
    listener = _on_user_updated
    if listener is None:
        return
    try:
        listener(user_id, server_id)
    except Exception:
        logger.debug("Ignored rotation user-updated hook failure", exc_info=True)


def notify_rotation_server_config_updated(*, server_id: int) -> None:
    """Notifies the registered rotation listener that a server's blocked-role configuration changed."""
    listener = _on_server_config_updated
    if listener is None:
        return
    try:
        listener(server_id)
    except Exception:
        logger.debug("Ignored rotation server-config-updated hook failure", exc_info=True)
