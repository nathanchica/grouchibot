from collections.abc import Mapping


def requires_db[T](target: T) -> T:
    """Marks a Cog class, prefix command, or app command as requiring an active database connection."""
    if isinstance(target, type):
        target.requires_db = True  # type: ignore[attr-defined]
    else:
        extras = getattr(target, "extras", None)
        if isinstance(extras, dict):
            extras["requires_db"] = True
    return target


def command_requires_db(*, command: object) -> bool:
    """Returns True if `command` or its bound cog/group is marked with `requires_db`."""
    if command is None:
        return False
    extras = getattr(command, "extras", None)
    if isinstance(extras, Mapping) and extras.get("requires_db") is True:
        return True
    for attr in ("cog", "binding", "parent"):
        owner = getattr(command, attr, None)
        if owner is None or owner is command:
            continue
        if getattr(owner, "requires_db", False) is True:
            return True
        owner_extras = getattr(owner, "extras", None)
        if isinstance(owner_extras, Mapping) and owner_extras.get("requires_db") is True:
            return True
    return False
