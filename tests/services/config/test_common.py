from unittest.mock import MagicMock

import discord
import pytest

from db.models import ServerConfig
from services.config.common import (
    build_updated_fame_emojis,
    ensure_not_self_blocked,
    ensure_not_self_lockout,
    extract_custom_role_ids,
    validate_emoji_input,
    would_block_caller,
    would_lock_out_admin,
)
from services.config.errors import (
    BlockedRoleSelfLockoutError,
    InvalidEmojiInputError,
    SameFameEmojiError,
    SelfLockoutError,
)


def _make_role(role_id: int, name: str, *, is_default: bool = False) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.is_default = MagicMock(return_value=is_default)
    return role


def _make_member(
    *,
    roles: list[int] | None = None,
    moderate_members: bool = False,
    administrator: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.roles = [_make_role(rid, f"Role{rid}") for rid in (roles or [])]
    member.guild_permissions = discord.Permissions(
        moderate_members=moderate_members,
        administrator=administrator,
    )
    return member


def _make_guild(*, emoji_ids: list[int] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    emoji_map = {eid: MagicMock(spec=discord.Emoji, id=eid) for eid in (emoji_ids or [555001])}
    guild.get_emoji = MagicMock(side_effect=lambda eid: emoji_map.get(eid))
    return guild


def test_would_lock_out_admin_and_ensure_not_self_lockout():
    role_admin = _make_member(roles=[999])
    mod_admin = _make_member(roles=[999], moderate_members=True)
    super_admin = _make_member(roles=[], administrator=True)

    assert would_lock_out_admin(user=role_admin, proposed_role_ids=[]) is True
    assert would_lock_out_admin(user=role_admin, proposed_role_ids=["888"]) is True
    assert would_lock_out_admin(user=role_admin, proposed_role_ids=["999"]) is False
    assert would_lock_out_admin(user=mod_admin, proposed_role_ids=[]) is False
    assert would_lock_out_admin(user=super_admin, proposed_role_ids=[]) is False
    assert would_lock_out_admin(user=super_admin, proposed_role_ids=["888"]) is True

    ensure_not_self_lockout(user=role_admin, proposed_role_ids=["999"])
    ensure_not_self_lockout(user=mod_admin, proposed_role_ids=[])

    with pytest.raises(SelfLockoutError):
        ensure_not_self_lockout(user=role_admin, proposed_role_ids=[])


def test_would_block_caller_and_ensure_not_self_blocked():
    member = _make_member(roles=[999, 777])

    assert would_block_caller(user=member, proposed_blocked_role_ids=[]) is False
    assert would_block_caller(user=member, proposed_blocked_role_ids=["888"]) is False
    assert would_block_caller(user=member, proposed_blocked_role_ids=["777"]) is True

    ensure_not_self_blocked(user=member, proposed_blocked_role_ids=[])
    ensure_not_self_blocked(user=member, proposed_blocked_role_ids=["888"])

    with pytest.raises(BlockedRoleSelfLockoutError):
        ensure_not_self_blocked(user=member, proposed_blocked_role_ids=["999"])

    plain_user = MagicMock(spec=discord.User)
    assert would_block_caller(user=plain_user, proposed_blocked_role_ids=[]) is False
    assert would_block_caller(user=plain_user, proposed_blocked_role_ids=["888"]) is True
    with pytest.raises(BlockedRoleSelfLockoutError):
        ensure_not_self_blocked(user=plain_user, proposed_blocked_role_ids=["888"])

    with pytest.raises(TypeError, match="iterable of role ID strings"):
        would_block_caller(user=member, proposed_blocked_role_ids="888")  # type: ignore[arg-type]


def test_extract_custom_role_ids_filters_default_and_guild_id_roles():
    roles = [
        _make_role(111, "@everyone", is_default=True),
        _make_role(111, "GuildIdRole", is_default=False),
        _make_role(999, "Mods", is_default=False),
        _make_role(888, "Admins", is_default=False),
    ]
    assert extract_custom_role_ids(roles=roles, guild_id=111) == ["999", "888"]
    assert extract_custom_role_ids(roles=[], guild_id=111) == []


def test_validate_emoji_input_accepts_empty_unicode_and_guild_emojis():
    guild = _make_guild(emoji_ids=[555001])

    assert validate_emoji_input(raw=None, guild=guild, field_name="fame_emoji_id") is None
    assert validate_emoji_input(raw="", guild=guild, field_name="fame_emoji_id") is None
    assert validate_emoji_input(raw="   ", guild=guild, field_name="fame_emoji_id") is None
    assert validate_emoji_input(raw=" ⭐ ", guild=guild, field_name="fame_emoji_id") == "⭐"
    assert validate_emoji_input(raw="<:customstar:555001>", guild=guild, field_name="fame_emoji_id") == "555001"
    assert validate_emoji_input(raw="<a:animstar:555001>", guild=guild, field_name="fame_emoji_id") == "555001"
    assert validate_emoji_input(raw="555001", guild=guild, field_name="fame_emoji_id") == "555001"
    # When guild is None, numeric custom emoji ID skips guild membership check
    assert validate_emoji_input(raw="999999", guild=None, field_name="fame_emoji_id") == "999999"


def test_validate_emoji_input_rejects_shortcodes_bad_formats_and_external_emojis():
    guild = _make_guild(emoji_ids=[555001])

    with pytest.raises(InvalidEmojiInputError) as shortcode_exc:
        validate_emoji_input(raw=" :star: ", guild=guild, field_name="fame_emoji_id")
    assert shortcode_exc.value.reason == "invalid_format"
    assert shortcode_exc.value.raw_value == ":star:"
    assert shortcode_exc.value.is_shortcode is True

    for bad_raw in ("not-emoji", "::"):
        with pytest.raises(InvalidEmojiInputError) as format_exc:
            validate_emoji_input(raw=bad_raw, guild=guild, field_name="fame_emoji_id")
        assert format_exc.value.reason == "invalid_format"
        assert format_exc.value.raw_value == bad_raw
        assert format_exc.value.is_shortcode is False

    with pytest.raises(InvalidEmojiInputError) as external_exc:
        validate_emoji_input(raw="<:other:999999>", guild=guild, field_name="defame_emoji_id")
    assert external_exc.value.reason == "external_emoji"
    assert external_exc.value.raw_value == "999999"


def test_build_updated_fame_emojis_updates_field_and_enforces_distinctness():
    cfg = ServerConfig(server_id="111", fame_emoji_id="⭐", defame_emoji_id="👎")

    assert build_updated_fame_emojis(config=cfg, field="fame", emoji_value=None) == (None, "👎")
    assert build_updated_fame_emojis(config=cfg, field="defame", emoji_value=None) == ("⭐", None)
    assert build_updated_fame_emojis(config=cfg, field="defame", emoji_value="🔥") == ("⭐", "🔥")

    with pytest.raises(SameFameEmojiError):
        build_updated_fame_emojis(config=cfg, field="defame", emoji_value="⭐️")
    with pytest.raises(SameFameEmojiError):
        build_updated_fame_emojis(config=cfg, field="fame", emoji_value="👎")
