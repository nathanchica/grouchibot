from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from db.constants import EmbedColor
from db.models import ServerConfig
from services.config.errors import (
    ConfigError,
    ConfigSaveError,
    InvalidEmojiInputError,
    InvalidPartyDividerRoleError,
    SameFameEmojiError,
    SelfLockoutError,
)
from utils.constants import GENERIC_ERROR
from views.config.formatting import (
    CONFIG_SAVE_ERROR,
    SELF_LOCKOUT_ERROR,
    build_config_embed,
    build_reset_prompt_embed,
    format_admin_roles_display,
    format_config_error_message,
    format_emoji_display,
    format_party_divider_role_display,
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
        "Custom emoji (`999999999999999999`) — unavailable in this server"
    )
    assert format_emoji_display(emoji_value="123456789012345678", guild=None) == (
        "Custom emoji (`123456789012345678`) — unavailable in this server"
    )


def test_format_admin_roles_display() -> None:
    assert format_admin_roles_display(role_ids=[], guild=None) == (
        "None *(defaults to Moderate Members / Administrator)*"
    )

    guild = MagicMock()
    guild.get_role.side_effect = lambda rid: SimpleNamespace(id=rid) if rid == 111 else None

    assert format_admin_roles_display(role_ids=["111", "222"], guild=guild) == ("<@&111>, Deleted role (`222`)")
    assert format_admin_roles_display(role_ids=["111", "222"], guild=None) == "<@&111>, <@&222>"


def test_format_party_divider_role_display() -> None:
    assert (
        format_party_divider_role_display(role_id=None, guild=None)
        == "Not set *(new party roles use default position)*"
    )
    guild = MagicMock()
    guild.get_role.side_effect = lambda rid: SimpleNamespace(id=rid) if rid == 555 else None
    assert format_party_divider_role_display(role_id="555", guild=guild) == "<@&555>"
    assert format_party_divider_role_display(role_id="666", guild=guild) == "Deleted role (`666`)"
    assert format_party_divider_role_display(role_id="555", guild=None) == "<@&555>"


def test_format_config_error_message_covers_all_supported_errors() -> None:
    assert format_config_error_message(error=SelfLockoutError()) == SELF_LOCKOUT_ERROR
    assert (
        format_config_error_message(error=SameFameEmojiError()) == "fame_emoji_id and defame_emoji_id must be different"
    )
    assert format_config_error_message(error=ConfigSaveError(action="fame_emoji", is_db_error=True)) == GENERIC_ERROR
    assert (
        format_config_error_message(error=ConfigSaveError(action="fame_emoji", is_db_error=False)) == CONFIG_SAVE_ERROR
    )

    assert "Could not read that reaction emoji" in format_config_error_message(
        error=InvalidEmojiInputError(reason="unreadable")
    )
    shortcode_msg = format_config_error_message(
        error=InvalidEmojiInputError(reason="invalid_format", raw_value=":star:", is_shortcode=True)
    )
    assert "Shortcodes like `:star:` are not supported" in shortcode_msg
    plain_invalid_msg = format_config_error_message(
        error=InvalidEmojiInputError(reason="invalid_format", raw_value="abc", is_shortcode=False)
    )
    assert "Invalid emoji `abc`" in plain_invalid_msg
    assert "Shortcodes" not in plain_invalid_msg
    assert "not from this server" in format_config_error_message(
        error=InvalidEmojiInputError(reason="external_emoji", raw_value="999")
    )
    assert "Cannot use `@everyone`" in format_config_error_message(
        error=InvalidPartyDividerRoleError(reason="everyone_role", role_id="1")
    )
    assert "Could not verify my role hierarchy" in format_config_error_message(
        error=InvalidPartyDividerRoleError(reason="bot_member_missing", role_id="555")
    )
    assert "highest role is `@everyone`" in format_config_error_message(
        error=InvalidPartyDividerRoleError(
            reason="above_bot_role",
            role_id="555",
            bot_top_role_id="1",
            bot_top_role_is_default=True,
        )
    )
    above_msg = format_config_error_message(
        error=InvalidPartyDividerRoleError(
            reason="above_bot_role",
            role_id="555",
            bot_top_role_id="777",
            bot_top_role_is_default=False,
        )
    )
    assert "<@&555>" in above_msg and "<@&777>" in above_msg

    class _UnknownConfigError(ConfigError):
        pass

    with pytest.raises(TypeError, match="Unsupported config error type"):
        format_config_error_message(error=_UnknownConfigError())


def test_build_config_and_reset_prompt_embeds() -> None:
    guild = MagicMock()
    guild.get_role.side_effect = lambda rid: SimpleNamespace(id=rid) if rid in {111, 555} else None
    guild.get_emoji.return_value = None

    config = ServerConfig(
        server_id="1",
        embed_color=EmbedColor.RED,
        admin_role_ids=["111"],
        party_divider_role_id="555",
        fame_emoji_id="⭐",
        defame_emoji_id="999",
    )

    summary = build_config_embed(config=config, guild=guild, title="Custom Title", description="Details")
    assert summary.title == "Custom Title"
    assert summary.description == "Details"
    assert summary.color is not None
    assert summary.color.value == EmbedColor.RED.hex_value
    assert [(field.name, field.value) for field in summary.fields] == [
        ("Embed Color", f"`red` (`#{EmbedColor.RED.hex_value:06X}`)"),
        ("Admin Roles", "<@&111>"),
        ("Party Divider Role", "<@&555>"),
        ("Fame Emoji (+1)", "⭐"),
        ("Defame Emoji (-1)", "Custom emoji (`999`) — unavailable in this server"),
    ]

    reset_embed = build_reset_prompt_embed(config=config, guild=guild)
    assert reset_embed.title == "Reset Server Configuration?"
    assert reset_embed.color is not None
    assert reset_embed.color.value == EmbedColor.RED.hex_value
    assert reset_embed.description is not None
    assert f"`red` → `{EmbedColor.AQUA.value}`" in reset_embed.description
    assert "<@&111> → `None`" in reset_embed.description
    assert "<@&555> → `Not set`" in reset_embed.description
    assert "⭐ → `Not set`" in reset_embed.description
    assert "Custom emoji (`999`) — unavailable in this server → `Not set`" in reset_embed.description
