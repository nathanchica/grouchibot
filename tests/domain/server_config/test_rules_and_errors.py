import pytest

from domain.server_config.constants import DEFAULT_EMBED_COLOR, EmbedColor
from domain.server_config.errors import ServerConfigError, ServerConfigErrorCode
from domain.server_config.rules import (
    ensure_distinct_fame_emojis,
    find_overlapping_role_ids,
    normalize_role_ids,
    parse_server_config_emoji,
    require_no_admin_blocked_role_overlap,
    require_not_blocking_everyone_role,
    resolve_updated_fame_emojis,
    validate_fame_emoji_ids,
)


def test_embed_color_hex_value() -> None:
    assert DEFAULT_EMBED_COLOR is EmbedColor.AQUA
    assert EmbedColor.AQUA.hex_value == 0x00FFFF
    assert EmbedColor.BLURPLE.hex_value == 0x5865F2


def test_normalize_role_ids() -> None:
    assert normalize_role_ids(role_ids=[10, " 20 ", 10, "20", 30]) == [10, 20, 30]
    with pytest.raises(TypeError, match="iterable of role IDs"):
        normalize_role_ids(role_ids="123")
    for bad in ([True], [0], [-1], ["abc"], [""]):
        with pytest.raises(ValueError, match="Invalid role ID"):
            normalize_role_ids(role_ids=bad)


def test_role_overlap_and_everyone_guards() -> None:
    assert find_overlapping_role_ids(proposed_role_ids=[1, 2, 3], existing_role_ids=[3, 4, 1]) == [1, 3]
    require_no_admin_blocked_role_overlap(proposed_role_ids=[1, 2], existing_role_ids=[3, 4], overlap_target="admin")
    with pytest.raises(ServerConfigError) as exc_info:
        require_no_admin_blocked_role_overlap(
            proposed_role_ids=[1, 2, 3],
            existing_role_ids=[3, 1],
            overlap_target="blocked",
        )
    assert exc_info.value.code is ServerConfigErrorCode.ADMIN_BLOCKED_ROLE_OVERLAP
    assert exc_info.value.context.role_ids == ("1", "3")
    assert exc_info.value.context.overlap_target == "blocked"

    require_not_blocking_everyone_role(role_ids=[2, 3], guild_id=1)
    with pytest.raises(ServerConfigError) as everyone_exc:
        require_not_blocking_everyone_role(role_ids=[1, 2], guild_id=1)
    assert everyone_exc.value.code is ServerConfigErrorCode.BLOCKED_EVERYONE_ROLE
    assert everyone_exc.value.context.role_id == "1"


def test_emoji_rules() -> None:
    ensure_distinct_fame_emojis(fame_emoji_id="⭐", defame_emoji_id="👎")
    with pytest.raises(ValueError, match="must be different"):
        ensure_distinct_fame_emojis(fame_emoji_id="⭐", defame_emoji_id="⭐️")

    assert validate_fame_emoji_ids(fame_emoji_id=" ⭐ ", defame_emoji_id=None) == ("⭐", None)
    assert parse_server_config_emoji(raw=None, field_name="fame_emoji_id") is None
    assert parse_server_config_emoji(raw="  ", field_name="fame_emoji_id") is None
    assert parse_server_config_emoji(raw="<:star:555001>", field_name="fame_emoji_id") == "555001"

    with pytest.raises(ServerConfigError) as shortcode_exc:
        parse_server_config_emoji(raw=" :star: ", field_name="fame_emoji_id")
    assert shortcode_exc.value.code is ServerConfigErrorCode.EMOJI_INVALID_FORMAT
    assert shortcode_exc.value.context.is_shortcode is True

    assert resolve_updated_fame_emojis(
        current_fame_emoji_id="⭐",
        current_defame_emoji_id="👎",
        field="defame",
        emoji_value="🔥",
    ) == ("⭐", "🔥")
    assert resolve_updated_fame_emojis(
        current_fame_emoji_id="⭐",
        current_defame_emoji_id="👎",
        field="fame",
        emoji_value=None,
    ) == (None, "👎")
    with pytest.raises(ServerConfigError) as same_exc:
        resolve_updated_fame_emojis(
            current_fame_emoji_id="⭐",
            current_defame_emoji_id="👎",
            field="defame",
            emoji_value="⭐️",
        )
    assert same_exc.value.code is ServerConfigErrorCode.SAME_FAME_EMOJI
