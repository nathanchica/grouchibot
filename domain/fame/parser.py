"""Pure mention target extraction for `@bot fame`, `@bot defame`, and `@bot fame check`."""

from typing import Final

from domain.fame.constants import MAX_FAME_TARGETS, FameAction
from domain.fame.errors import FameError, FameErrorCode
from utils.mentions import UserMentionErrorReason, UserMentionParseError, extract_user_mentions

_VALID_ACTIONS: Final[frozenset[str]] = frozenset({"raise", "drop"})
_FAME_TARGET_ERROR_CODES: Final[dict[UserMentionErrorReason, FameErrorCode]] = {
    "missing": FameErrorCode.PARSE_MISSING_TARGETS,
    "role": FameErrorCode.PARSE_ROLE_TARGET,
    "mass_mention": FameErrorCode.PARSE_MASS_MENTION_TARGET,
    "too_many": FameErrorCode.PARSE_TOO_MANY_TARGETS,
}
_FAME_CHECK_ERROR_CODES: Final[dict[UserMentionErrorReason, FameErrorCode]] = {
    "missing": FameErrorCode.PARSE_MISSING_CHECK_TARGET,
    "role": FameErrorCode.PARSE_ROLE_TARGET,
    "mass_mention": FameErrorCode.PARSE_MASS_MENTION_TARGET,
    "multiple": FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS,
    "invalid_trailing": FameErrorCode.PARSE_INVALID_CHECK_USAGE,
}


def require_fame_action(*, action: str) -> None:
    """Validates that `action` is a supported fame verb (`raise` or `drop`)."""
    if action not in _VALID_ACTIONS:
        raise ValueError(f"Unsupported fame action: {action!r}")


def extract_leading_fame_targets(
    *,
    args: str | None,
    action: FameAction = "raise",
) -> list[int]:
    """Greedily extracts leading `<@id>` / `<@!id>` target IDs, discarding any trailing text.

    Raises `FameError` when no valid leading user mentions exist, a role or
    `@everyone`/`@here` mention appears before plain text, or more than `MAX_FAME_TARGETS`
    unique targets are provided.
    """
    require_fame_action(action=action)
    try:
        extracted = extract_user_mentions(
            text=args,
            max_targets=MAX_FAME_TARGETS,
            allow_trailing=True,
        )
    except UserMentionParseError as err:
        raise FameError.parse(
            code=_FAME_TARGET_ERROR_CODES[err.reason],
            action=action,
            max_targets=err.max_targets,
        ) from err
    return list(extracted.user_ids)


def extract_fame_check_target_id(*, args: str | None) -> int:
    """Extracts a single explicit `<@id>` / `<@!id>` target user ID for `@bot fame check @user`.

    Raises `FameError` when the mention is missing/non-mention, targets a role or
    `@everyone`/`@here`, mentions multiple users, or includes extra trailing arguments.
    """
    try:
        extracted = extract_user_mentions(
            text=args,
            max_targets=1,
            allow_trailing=False,
        )
    except UserMentionParseError as err:
        raise FameError.parse(
            code=_FAME_CHECK_ERROR_CODES[err.reason],
            action="check",
        ) from err
    return extracted.user_ids[0]
