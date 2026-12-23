from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from services.server_config import common as common_service
from services.server_config.common import (
    build_updated_fame_emojis,
    ensure_not_blocking_self,
    ensure_not_self_lockout,
    extract_blocked_role_ids,
    extract_custom_admin_role_ids,
    get_cached_missing_channel_permissions,
    resolve_cached_permission_channel,
    resolve_missing_channel_permissions,
    validate_emoji_input,
    validate_party_divider_role,
    would_lock_out_admin,
)
from services.server_config.errors import ServerConfigError, ServerConfigErrorCode
from tests.factories import make_server_config
from utils.discord import GuildChannelResolution, GuildChannelStatus


def _make_role(role_id: int, name: str, *, is_default: bool = False, position: int = 1) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.position = position
    role.is_default = MagicMock(return_value=is_default)
    role.__ge__ = lambda self, other: self.position >= other.position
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

    with pytest.raises(ServerConfigError) as lockout_exc:
        ensure_not_self_lockout(user=role_admin, proposed_role_ids=[])
    assert lockout_exc.value.code is ServerConfigErrorCode.SELF_LOCKOUT


def test_extract_custom_admin_role_ids_filters_default_and_guild_id_roles():
    roles = [
        _make_role(111, "@everyone", is_default=True),
        _make_role(111, "GuildIdRole", is_default=False),
        _make_role(999, "Mods", is_default=False),
        _make_role(888, "Admins", is_default=False),
    ]
    assert extract_custom_admin_role_ids(roles=roles, guild_id=111) == [999, 888]
    assert extract_custom_admin_role_ids(roles=[], guild_id=111) == []


def test_extract_blocked_role_ids_rejects_everyone_and_deduplicates():
    roles = [
        _make_role(777, "Muted"),
        _make_role(888, "TimeoutRole"),
        _make_role(777, "Muted"),
    ]
    assert extract_blocked_role_ids(roles=roles, guild_id=111) == [777, 888]
    assert extract_blocked_role_ids(roles=[], guild_id=111) == []

    for bad_role in (
        _make_role(111, "@everyone", is_default=True),
        _make_role(111, "GuildIdRole", is_default=False),
    ):
        with pytest.raises(ServerConfigError) as err_exc:
            extract_blocked_role_ids(roles=[_make_role(777, "Muted"), bad_role], guild_id=111)
        assert err_exc.value.code is ServerConfigErrorCode.BLOCKED_EVERYONE_ROLE
        assert err_exc.value.context.role_id == "111"


def test_ensure_not_blocking_self_rejects_held_roles():
    member = _make_member(roles=[777, 888])
    ensure_not_blocking_self(user=member, proposed_role_ids=[])
    ensure_not_blocking_self(user=member, proposed_role_ids=["999"])

    with pytest.raises(ServerConfigError) as exc:
        ensure_not_blocking_self(user=member, proposed_role_ids=["999", "888", "777", "888"])
    assert exc.value.code is ServerConfigErrorCode.BLOCKED_SELF_ROLE
    assert exc.value.context.role_ids == ("888", "777")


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

    with pytest.raises(ServerConfigError) as shortcode_exc:
        validate_emoji_input(raw=" :star: ", guild=guild, field_name="fame_emoji_id")
    assert shortcode_exc.value.code is ServerConfigErrorCode.EMOJI_INVALID_FORMAT
    assert shortcode_exc.value.context.raw_value == ":star:"
    assert shortcode_exc.value.context.is_shortcode is True

    for bad_raw in ("not-emoji", "::"):
        with pytest.raises(ServerConfigError) as format_exc:
            validate_emoji_input(raw=bad_raw, guild=guild, field_name="fame_emoji_id")
        assert format_exc.value.code is ServerConfigErrorCode.EMOJI_INVALID_FORMAT
        assert format_exc.value.context.raw_value == bad_raw
        assert format_exc.value.context.is_shortcode is False

    with pytest.raises(ServerConfigError) as external_exc:
        validate_emoji_input(raw="<:other:999999>", guild=guild, field_name="defame_emoji_id")
    assert external_exc.value.code is ServerConfigErrorCode.EMOJI_EXTERNAL
    assert external_exc.value.context.raw_value == "999999"


def test_build_updated_fame_emojis_updates_field_and_enforces_distinctness():
    cfg = make_server_config(server_id=111, fame_emoji_id="⭐", defame_emoji_id="👎")

    assert build_updated_fame_emojis(config=cfg, field="fame", emoji_value=None) == (None, "👎")
    assert build_updated_fame_emojis(config=cfg, field="defame", emoji_value=None) == ("⭐", None)
    assert build_updated_fame_emojis(config=cfg, field="defame", emoji_value="🔥") == ("⭐", "🔥")

    with pytest.raises(ServerConfigError) as same_exc1:
        build_updated_fame_emojis(config=cfg, field="defame", emoji_value="⭐️")
    assert same_exc1.value.code is ServerConfigErrorCode.SAME_FAME_EMOJI
    with pytest.raises(ServerConfigError) as same_exc2:
        build_updated_fame_emojis(config=cfg, field="fame", emoji_value="👎")
    assert same_exc2.value.code is ServerConfigErrorCode.SAME_FAME_EMOJI


def test_validate_party_divider_role_checks_default_bot_presence_and_hierarchy():
    guild = _make_guild()
    bot_top = _make_role(777, "GrouchiBot", position=5)
    guild.me = MagicMock(spec=discord.Member, top_role=bot_top)

    assert validate_party_divider_role(role=None, guild=guild) is None

    lower_role = _make_role(500, "--- Parties ---", position=3)
    assert validate_party_divider_role(role=lower_role, guild=guild) == 500

    everyone = _make_role(111, "@everyone", is_default=True, position=0)
    with pytest.raises(ServerConfigError) as everyone_exc:
        validate_party_divider_role(role=everyone, guild=guild)
    assert everyone_exc.value.code is ServerConfigErrorCode.DIVIDER_EVERYONE_ROLE

    equal_role = _make_role(777, "Same", position=5)
    with pytest.raises(ServerConfigError) as equal_exc:
        validate_party_divider_role(role=equal_role, guild=guild)
    assert equal_exc.value.code is ServerConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE
    assert equal_exc.value.context.bot_top_role_id == "777"
    assert equal_exc.value.context.bot_top_role_is_default is False

    higher_role = _make_role(888, "Admin", position=9)
    with pytest.raises(ServerConfigError) as higher_exc:
        validate_party_divider_role(role=higher_role, guild=guild)
    assert higher_exc.value.code is ServerConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE

    guild.me = MagicMock(spec=discord.Member, top_role=_make_role(111, "@everyone", is_default=True, position=0))
    with pytest.raises(ServerConfigError) as default_top_exc:
        validate_party_divider_role(role=lower_role, guild=guild)
    assert default_top_exc.value.code is ServerConfigErrorCode.DIVIDER_ABOVE_BOT_ROLE
    assert default_top_exc.value.context.bot_top_role_is_default is True

    guild.me = None
    with pytest.raises(ServerConfigError) as missing_me_exc:
        validate_party_divider_role(role=lower_role, guild=guild)
    assert missing_me_exc.value.code is ServerConfigErrorCode.DIVIDER_BOT_MEMBER_MISSING


def test_resolve_cached_permission_channel_covers_stubs_and_guild_fallbacks():
    live_channel = MagicMock(spec=discord.TextChannel)
    live_channel.permissions_for = MagicMock()
    fallback_channel = MagicMock(spec=discord.TextChannel)
    fallback_channel.permissions_for = MagicMock()

    # Live channel returns immediately without touching guild cache.
    guild = MagicMock(spec=discord.Guild)
    guild.get_channel_or_thread = MagicMock(return_value=None)
    guild.get_channel = MagicMock(return_value=fallback_channel)
    assert resolve_cached_permission_channel(guild=guild, channel=live_channel, channel_id=777) is live_channel
    guild.get_channel_or_thread.assert_not_called()

    # Stub returning a live object via resolve() wins before guild cache lookup.
    stub_ok = MagicMock(spec=discord.app_commands.AppCommandChannel)
    stub_ok.resolve = MagicMock(return_value=live_channel)
    assert resolve_cached_permission_channel(guild=guild, channel=stub_ok, channel_id=777) is live_channel
    guild.get_channel_or_thread.assert_not_called()

    # Stub whose resolve() returns None falls back to get_channel_or_thread, then get_channel.
    stub_none = MagicMock(spec=discord.app_commands.AppCommandChannel)
    stub_none.resolve = MagicMock(return_value=None)
    assert resolve_cached_permission_channel(guild=guild, channel=stub_none, channel_id=777) is fallback_channel
    guild.get_channel_or_thread.assert_called_once_with(777)
    guild.get_channel.assert_called_once_with(777)

    # Stub whose resolve() returns an object without permissions_for also falls back to guild cache.
    stub_no_perms = MagicMock(spec=discord.app_commands.AppCommandChannel)
    stub_no_perms.resolve = MagicMock(return_value=object())
    guild.get_channel_or_thread.return_value = live_channel
    assert resolve_cached_permission_channel(guild=guild, channel=stub_no_perms, channel_id=777) is live_channel

    # Missing guild or channel_id returns None when channel cannot be resolved directly.
    assert resolve_cached_permission_channel(guild=None, channel=stub_none, channel_id=777) is None
    assert resolve_cached_permission_channel(guild=guild, channel=None, channel_id=None) is None


async def test_shared_missing_channel_permissions_handles_cache_forbidden_and_transient_errors():
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    guild.me = MagicMock(spec=discord.Member)
    guild.get_channel_or_thread = MagicMock(return_value=None)
    guild.get_channel = MagicMock(return_value=None)

    assert (
        get_cached_missing_channel_permissions(
            guild=guild,
            channel_id=None,
            required_permissions=("view_channel", "send_messages"),
        )
        == ()
    )
    assert (
        await resolve_missing_channel_permissions(
            guild=guild,
            channel_id=None,
            required_permissions=("view_channel", "send_messages"),
        )
        == ()
    )

    with patch.object(
        common_service,
        "resolve_guild_channel",
        new=AsyncMock(
            return_value=GuildChannelResolution(
                channel_id=888,
                status=GuildChannelStatus.FORBIDDEN,
            )
        ),
    ) as mock_forbidden:
        assert await resolve_missing_channel_permissions(
            guild=guild,
            channel_id=888,
            required_permissions=("view_channel", "send_messages", "embed_links"),
        ) == ("view_channel",)
    mock_forbidden.assert_awaited_once_with(guild=guild, channel_id=888, require_messageable=False)

    for status in (GuildChannelStatus.TRANSIENT_ERROR, GuildChannelStatus.HTTP_ERROR, GuildChannelStatus.NOT_FOUND):
        with patch.object(
            common_service,
            "resolve_guild_channel",
            new=AsyncMock(return_value=GuildChannelResolution(channel_id=888, status=status)),
        ):
            assert (
                await resolve_missing_channel_permissions(
                    guild=guild,
                    channel_id=888,
                    required_permissions=("view_channel", "send_messages", "embed_links"),
                )
                == ()
            )
