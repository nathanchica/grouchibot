"""Pure business rules for fame idempotency keys, target validation, and reaction matching."""

from collections.abc import Sequence

from domain.fame.constants import DEFAULT_FAME_JOIN_EMOJI, MENTION_COMMAND_FAME_SOURCES, FameSource
from domain.fame.errors import FameError
from utils.emoji import emoji_comparison_key
from utils.validation import require_positive_snowflake


def build_mention_idempotency_key(*, message_id: int) -> str:
    """Returns the action-independent idempotency key shared by mention commands for a message."""
    normalized_message_id = require_positive_snowflake(value=message_id, name="message_id")
    return f"mention_command:{normalized_message_id}"


def resolve_fame_idempotency_key(
    *,
    source: FameSource,
    source_id: str | None,
    idempotency_key: str | None,
) -> str | None:
    """Returns the explicit idempotency key, or derives the mention-command key when applicable."""
    if idempotency_key is None and source_id is not None and source in MENTION_COMMAND_FAME_SOURCES:
        return f"mention_command:{source_id}"
    return idempotency_key


def validate_fame_target(
    *,
    actor_id: int,
    target_id: int,
    target_is_bot: bool,
    allow_self: bool = False,
    action: str = "raise",
    target_is_system: bool = False,
) -> None:
    """Validates single-target fame rules, raising a `FameError` when disallowed."""
    if not allow_self and target_id == actor_id:
        raise FameError.self_fame(action=action)

    if target_is_bot or target_is_system:
        raise FameError.bot_target(
            action=action,
            is_system=target_is_system and not target_is_bot,
        )


def matches_fame_join_emoji_rule(
    *,
    fame_emoji_id: str | None,
    reaction_emoji: str,
    has_guild_context: bool,
    custom_emoji_available: bool,
) -> bool:
    """Returns True when `reaction_emoji` matches the active fame join-in emoji (or `👍` fallback)."""
    normalized_reaction = emoji_comparison_key(reaction_emoji)
    default_key = emoji_comparison_key(DEFAULT_FAME_JOIN_EMOJI)
    if fame_emoji_id is None:
        return normalized_reaction == default_key

    if fame_emoji_id.isdigit():
        if not has_guild_context:
            return normalized_reaction in {emoji_comparison_key(fame_emoji_id), default_key}
        if custom_emoji_available:
            return normalized_reaction == emoji_comparison_key(fame_emoji_id)
        return normalized_reaction == default_key

    return normalized_reaction == emoji_comparison_key(fame_emoji_id)


def resolve_reaction_fame_delta_for_emojis(
    *,
    fame_emoji_id: str | None,
    defame_emoji_id: str | None,
    reaction_emoji: str,
) -> int | None:
    """Returns +1 or -1 when `reaction_emoji` matches a configured fame/defame emoji, otherwise None."""
    normalized_reaction = emoji_comparison_key(reaction_emoji)
    if fame_emoji_id is not None and normalized_reaction == emoji_comparison_key(fame_emoji_id):
        return 1
    if defame_emoji_id is not None and normalized_reaction == emoji_comparison_key(defame_emoji_id):
        return -1
    return None


def is_fame_join_reaction_eligible(
    *,
    post_server_id: int,
    guild_id: int,
    post_reaction_emoji: str,
    reaction_emoji: str,
    post_actor_id: int,
    post_target_ids: Sequence[int],
    user_id: int,
) -> bool:
    """Returns True when a reaction matches a tracked fame post and is from an eligible non-actor user."""
    if post_server_id != guild_id:
        return False
    if emoji_comparison_key(reaction_emoji) != emoji_comparison_key(post_reaction_emoji):
        return False
    return user_id != post_actor_id and any(target_id != user_id for target_id in post_target_ids)
