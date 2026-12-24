from types import SimpleNamespace
from unittest.mock import MagicMock

from data.server_config.constants import EmbedColor
from services.server_config.errors import ServerConfigError, ServerConfigErrorCode
from tests.factories import make_server_config
from views.server_config.formatting import (
    SELF_LOCKOUT_ERROR,
    build_server_config_embed,
    build_server_config_reset_prompt_embed,
    format_admin_roles_display,
    format_blocked_roles_display,
    format_emoji_display,
    format_party_divider_role_display,
    format_server_config_error_message,
)


class _FakeEmoji:
    def __init__(self, *, name: str, rendered: str) -> None:
        self.name = name
        self._rendered = rendered

    def __str__(self) -> str:
        return self._rendered


def test_format_emoji_display_handles_none_guild_emoji_missing_and_unicode() -> None:
    assert format_emoji_display(emoji_value=None, guild=None) == "Not set"
    assert format_emoji_display(emoji_value="⭐", guild=None) == "⭐"

    emoji_obj = _FakeEmoji(name="grouchy", rendered="<:grouchy:123456789012345678>")
    guild = MagicMock()
    guild.get_emoji.side_effect = lambda eid: emoji_obj if eid == 123456789012345678 else None

    assert format_emoji_display(emoji_value="123456789012345678", guild=guild) == (
        "<:grouchy:123456789012345678> (`:grouchy:`)"
    )
    assert format_emoji_display(emoji_value="999999999999999999", guild=guild) == (
        "Custom emoji (`999999999999999999`, unavailable in this server)"
    )
    assert format_emoji_display(emoji_value="123456789012345678", guild=None) == (
        "Custom emoji (`123456789012345678`, unavailable in this server)"
    )


def test_format_admin_roles_display() -> None:
    assert format_admin_roles_display(role_ids=[], guild=None) == (
        "None *(defaults to Moderate Members / Administrator)*"
    )

    guild = MagicMock()
    guild.get_role.side_effect = lambda rid: SimpleNamespace(id=rid) if rid == 111 else None

    assert format_admin_roles_display(role_ids=["111", "222"], guild=guild) == ("<@&111>, Deleted role (`222`)")
    assert format_admin_roles_display(role_ids=["111", "222"], guild=None) == "<@&111>, <@&222>"


def test_format_blocked_roles_display() -> None:
    assert format_blocked_roles_display(role_ids=[], guild=None) == "None"

    guild = MagicMock()
    guild.get_role.side_effect = lambda rid: SimpleNamespace(id=rid) if rid == 333 else None

    assert format_blocked_roles_display(role_ids=["333", "444"], guild=guild) == ("<@&333>, Deleted role (`444`)")
    assert format_blocked_roles_display(role_ids=["333", "444"], guild=None) == "<@&333>, <@&444>"


def test_format_party_divider_role_display() -> None:
    assert (
        format_party_divider_role_display(role_id=None, guild=None)
        == "Not set *(new party roles use default position)*"
    )
    guild = MagicMock()
    guild.get_role.side_effect = lambda rid: SimpleNamespace(id=rid) if rid == 555 else None
    assert format_party_divider_role_display(role_id=555, guild=guild) == "<@&555>"
    assert format_party_divider_role_display(role_id=666, guild=guild) == "Deleted role (`666`)"
    assert format_party_divider_role_display(role_id=555, guild=None) == "<@&555>"


def test_format_server_config_error_message_covers_all_supported_errors() -> None:
    seen_codes: set[ServerConfigErrorCode] = set()

    def _format(error: ServerConfigError) -> str:
        seen_codes.add(error.code)
        rendered = format_server_config_error_message(error=error)
        assert "\u2014" not in rendered
        return rendered

    assert _format(ServerConfigError.self_lockout()) == SELF_LOCKOUT_ERROR
    assert _format(ServerConfigError.same_fame_emoji()) == "fame_emoji_id and defame_emoji_id must be different"

    assert "Could not read that reaction emoji" in _format(ServerConfigError.emoji_unreadable())
    shortcode_msg = _format(ServerConfigError.emoji_invalid_format(raw_value=":star:", is_shortcode=True))
    assert "Shortcodes like `:star:` are not supported" in shortcode_msg
    plain_invalid_msg = _format(ServerConfigError.emoji_invalid_format(raw_value="abc", is_shortcode=False))
    assert "Invalid emoji `abc`" in plain_invalid_msg
    assert "Shortcodes" not in plain_invalid_msg
    assert "not from this server" in _format(ServerConfigError.emoji_external(raw_value="999"))
    assert "Cannot use `@everyone`" in _format(ServerConfigError.divider_everyone_role(role_id="1"))
    assert "Could not verify my role hierarchy" in _format(ServerConfigError.divider_bot_member_missing(role_id="555"))
    assert "highest role is `@everyone`" in _format(
        ServerConfigError.divider_above_bot_role(
            role_id="555",
            bot_top_role_id="1",
            bot_top_role_is_default=True,
        )
    )
    above_msg = _format(
        ServerConfigError.divider_above_bot_role(
            role_id="555",
            bot_top_role_id="777",
            bot_top_role_is_default=False,
        )
    )
    assert "<@&555>" in above_msg and "<@&777>" in above_msg
    assert "Cannot add `@everyone` to blocked roles" in _format(ServerConfigError.blocked_everyone_role(role_id="1"))
    self_single = _format(ServerConfigError.blocked_self_role(role_ids=("777",)))
    assert "<@&777>" in self_single and "hold it" in self_single
    self_multi = _format(ServerConfigError.blocked_self_role(role_ids=("777", "888")))
    assert "<@&777>, <@&888>" in self_multi and "hold them" in self_multi

    overlap_admin = _format(ServerConfigError.admin_blocked_role_overlap(role_ids=("777",), overlap_target="admin"))
    assert "to admin roles" in overlap_admin and "Blocked Roles" in overlap_admin
    overlap_blocked = _format(
        ServerConfigError.admin_blocked_role_overlap(role_ids=("111", "222"), overlap_target="blocked")
    )
    assert "to blocked roles" in overlap_blocked and "Admin Roles" in overlap_blocked

    party_single = _format(ServerConfigError.blocked_party_role(role_ids=("555",)))
    assert "managed by a server party" in party_single
    party_multi = _format(ServerConfigError.blocked_party_role(role_ids=("555", "666")))
    assert "managed by server parties" in party_multi

    assert "text channel, announcement channel, or thread" in _format(
        ServerConfigError.daily_levelup_channel_invalid(channel_id="123")
    )
    assert "at most 500 characters" in _format(ServerConfigError.daily_levelup_message_too_long(max_length=500))
    assert "at most 25 allowed roles" in _format(ServerConfigError.daily_levelup_too_many_roles(max_roles=25))

    assert _format(ServerConfigError.guild_roster_watch_disabled()) == "This feature is currently disabled."
    assert "text channel, announcement channel, or thread" in _format(
        ServerConfigError.guild_roster_watch_channel_invalid(channel_id="456")
    )
    assert "Windia guild name" in _format(ServerConfigError.guild_roster_watch_guild_name_missing())
    assert "at most 64 characters" in _format(ServerConfigError.guild_roster_watch_guild_name_too_long(max_length=64))
    assert "Invalid guild name" in _format(
        ServerConfigError.guild_roster_watch_guild_name_invalid(raw_value="bad/name")
    )
    already_msg = _format(ServerConfigError.guild_roster_watch_guild_already_registered(guild_name="*Star*"))
    assert r"\*Star\*" in already_msg and "already registered" in already_msg
    assert "at most 10 guilds" in _format(ServerConfigError.guild_roster_watch_too_many_guilds(max_guilds=10))
    assert seen_codes == set(ServerConfigErrorCode)


def test_build_config_and_reset_prompt_embeds() -> None:
    guild = MagicMock()
    guild.get_role.side_effect = lambda rid: SimpleNamespace(id=rid) if rid in {111, 333, 555} else None
    guild.get_emoji.return_value = None

    config = make_server_config(
        server_id=1,
        embed_color=EmbedColor.RED,
        admin_role_ids=[111],
        blocked_role_ids=[333],
        party_divider_role_id=555,
        fame_emoji_id="⭐",
        defame_emoji_id="999",
    )

    summary = build_server_config_embed(
        config=config,
        guild=guild,
        title="Custom Title",
        description="Details",
        daily_levelup_status="Disabled. Use `config dailylevelup edit`.",
        guild_roster_watch_status="Currently disabled.",
    )
    assert summary.title == "Custom Title"
    assert summary.description == "Details"
    assert summary.color is not None
    assert summary.color.value == EmbedColor.RED.hex_value
    assert [(field.name, field.value) for field in summary.fields] == [
        ("Embed Color", f"`red` (`#{EmbedColor.RED.hex_value:06X}`)"),
        ("Admin Roles", "<@&111>"),
        ("Blocked Roles", "<@&333>"),
        ("Party Divider Role", "<@&555>"),
        ("Fame Emoji (+1)", "⭐"),
        ("Defame Emoji (-1)", "Custom emoji (`999`, unavailable in this server)"),
        ("Daily Level-Up", "Disabled. Use `config dailylevelup edit`."),
        ("Guild Roster Watch", "Currently disabled."),
    ]

    reset_embed = build_server_config_reset_prompt_embed(config=config, guild=guild)
    assert reset_embed.title == "Reset Server Configuration?"
    assert reset_embed.color is not None
    assert reset_embed.color.value == EmbedColor.RED.hex_value
    assert reset_embed.description is not None
    assert "Daily level-up and guild roster watch settings are not affected." in reset_embed.description
    assert "\u2014" not in reset_embed.description
    assert f"`red` → `{EmbedColor.AQUA.value}`" in reset_embed.description
    assert "<@&111> → `None`" in reset_embed.description
    assert "<@&333> → `None`" in reset_embed.description
    assert "<@&555> → `Not set`" in reset_embed.description
    assert "⭐ → `Not set`" in reset_embed.description
    assert "Custom emoji (`999`, unavailable in this server) → `Not set`" in reset_embed.description
