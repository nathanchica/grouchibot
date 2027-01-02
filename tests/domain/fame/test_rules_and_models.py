import pytest

from domain.fame.constants import DEFAULT_FAME_JOIN_EMOJI, FameSource
from domain.fame.errors import FameError, FameErrorCode
from domain.fame.rules import (
    build_mention_idempotency_key,
    is_fame_join_reaction_eligible,
    matches_fame_join_emoji_rule,
    resolve_fame_idempotency_key,
    resolve_reaction_fame_delta_for_emojis,
    validate_fame_target,
)


def test_idempotency_key_helpers() -> None:
    assert build_mention_idempotency_key(message_id=123456) == "mention_command:123456"
    with pytest.raises(ValueError, match="message_id must be a positive integer"):
        build_mention_idempotency_key(message_id=0)
    with pytest.raises(ValueError, match="message_id must be a positive integer"):
        build_mention_idempotency_key(message_id=True)

    assert (
        resolve_fame_idempotency_key(
            source=FameSource.FAME_MENTION_COMMAND,
            source_id="999",
            idempotency_key=None,
        )
        == "mention_command:999"
    )
    assert (
        resolve_fame_idempotency_key(
            source=FameSource.FAME_RAISE_COMMAND,
            source_id="999",
            idempotency_key=None,
        )
        is None
    )
    assert (
        resolve_fame_idempotency_key(
            source=FameSource.FAME_MENTION_COMMAND,
            source_id="999",
            idempotency_key="explicit",
        )
        == "explicit"
    )


def test_validate_fame_target() -> None:
    validate_fame_target(actor_id=1, target_id=2, target_is_bot=False)
    validate_fame_target(actor_id=1, target_id=1, target_is_bot=False, allow_self=True)

    with pytest.raises(FameError) as self_exc:
        validate_fame_target(actor_id=1, target_id=1, target_is_bot=False, action="drop")
    assert self_exc.value.code is FameErrorCode.SELF_FAME

    with pytest.raises(FameError) as bot_exc:
        validate_fame_target(actor_id=1, target_id=2, target_is_bot=True, target_is_system=True, action="raise")
    assert bot_exc.value.code is FameErrorCode.BOT_TARGET
    assert bot_exc.value.context.is_system is False

    with pytest.raises(FameError) as sys_exc:
        validate_fame_target(actor_id=1, target_id=2, target_is_bot=False, target_is_system=True, action="raise")
    assert sys_exc.value.code is FameErrorCode.BOT_TARGET
    assert sys_exc.value.context.is_system is True


def test_reaction_emoji_and_eligibility_rules() -> None:
    assert (
        matches_fame_join_emoji_rule(
            fame_emoji_id=None,
            reaction_emoji=DEFAULT_FAME_JOIN_EMOJI,
            has_guild_context=True,
            custom_emoji_available=False,
        )
        is True
    )
    assert (
        matches_fame_join_emoji_rule(
            fame_emoji_id="12345",
            reaction_emoji=DEFAULT_FAME_JOIN_EMOJI,
            has_guild_context=False,
            custom_emoji_available=False,
        )
        is True
    )
    assert (
        matches_fame_join_emoji_rule(
            fame_emoji_id="12345",
            reaction_emoji="12345",
            has_guild_context=True,
            custom_emoji_available=True,
        )
        is True
    )
    assert (
        matches_fame_join_emoji_rule(
            fame_emoji_id="12345",
            reaction_emoji=DEFAULT_FAME_JOIN_EMOJI,
            has_guild_context=True,
            custom_emoji_available=True,
        )
        is False
    )
    assert (
        matches_fame_join_emoji_rule(
            fame_emoji_id="12345",
            reaction_emoji=DEFAULT_FAME_JOIN_EMOJI,
            has_guild_context=True,
            custom_emoji_available=False,
        )
        is True
    )

    assert resolve_reaction_fame_delta_for_emojis(fame_emoji_id="⭐", defame_emoji_id="💩", reaction_emoji="⭐") == 1
    assert resolve_reaction_fame_delta_for_emojis(fame_emoji_id="⭐", defame_emoji_id="💩", reaction_emoji="💩") == -1
    assert resolve_reaction_fame_delta_for_emojis(fame_emoji_id="⭐", defame_emoji_id="💩", reaction_emoji="🔥") is None

    assert (
        is_fame_join_reaction_eligible(
            post_server_id=10,
            guild_id=10,
            post_reaction_emoji="👍",
            reaction_emoji="👍",
            post_actor_id=1,
            post_target_ids=(2, 3),
            user_id=4,
        )
        is True
    )
    assert (
        is_fame_join_reaction_eligible(
            post_server_id=10,
            guild_id=99,
            post_reaction_emoji="👍",
            reaction_emoji="👍",
            post_actor_id=1,
            post_target_ids=(2,),
            user_id=4,
        )
        is False
    )
    assert (
        is_fame_join_reaction_eligible(
            post_server_id=10,
            guild_id=10,
            post_reaction_emoji="👍",
            reaction_emoji="👍",
            post_actor_id=1,
            post_target_ids=(2,),
            user_id=1,
        )
        is False
    )
    assert (
        is_fame_join_reaction_eligible(
            post_server_id=10,
            guild_id=10,
            post_reaction_emoji="👍",
            reaction_emoji="👍",
            post_actor_id=1,
            post_target_ids=(2,),
            user_id=2,
        )
        is False
    )
