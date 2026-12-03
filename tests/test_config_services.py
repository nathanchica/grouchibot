from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from pymongo.errors import ServerSelectionTimeoutError

from db.constants import DEFAULT_EMBED_COLOR, EmbedColor
from db.errors import TimeoutLookupError, is_database_error
from db.models import ServerConfig, UserTimeout
from services.config.actions import (
    clear_fame_emoji,
    process_emoji_picker_reaction,
    reset_server_config,
    update_admin_roles,
    update_embed_color,
    update_fame_emojis,
)
from services.config.common import (
    build_updated_fame_emojis,
    ensure_not_self_lockout,
    extract_custom_admin_role_ids,
    validate_emoji_input,
    would_lock_out_admin,
)
from services.config.errors import (
    ConfigError,
    ConfigSaveError,
    InvalidEmojiInputError,
    SameFameEmojiError,
    SelfLockoutError,
)
from services.errors import ServiceError
from utils.constants import GENERIC_ERROR
from views.config.formatting import (
    CONFIG_SAVE_ERROR,
    SELF_LOCKOUT_ERROR,
    build_config_embed,
    build_reset_prompt_embed,
    format_admin_roles_display,
    format_config_error_message,
    format_emoji_display,
)


def _make_role(role_id: int, name: str, *, is_default: bool = False) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.is_default = MagicMock(return_value=is_default)
    return role


def _make_member(
    *,
    user_id: int = 222,
    roles: list[int] | None = None,
    moderate_members: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.roles = [_make_role(rid, f"Role{rid}") for rid in (roles or [])]
    member.guild_permissions = discord.Permissions(moderate_members=moderate_members)
    return member


def _make_guild() -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 111
    star = MagicMock(spec=discord.Emoji, id=555001)
    star.name = "customstar"
    star.__str__ = MagicMock(return_value="<:customstar:555001>")
    guild.get_emoji = MagicMock(side_effect=lambda eid: star if eid == 555001 else None)
    role = _make_role(999, "Mods")
    guild.get_role = MagicMock(side_effect=lambda rid: role if rid == 999 else None)
    return guild


def test_lockout_and_role_extraction_helpers():
    non_mod_admin = _make_member(roles=[999], moderate_members=False)
    mod_admin = _make_member(roles=[999], moderate_members=True)

    assert would_lock_out_admin(user=non_mod_admin, proposed_role_ids=[]) is True
    assert would_lock_out_admin(user=non_mod_admin, proposed_role_ids=["999"]) is False
    assert would_lock_out_admin(user=mod_admin, proposed_role_ids=[]) is False

    ensure_not_self_lockout(user=non_mod_admin, proposed_role_ids=["999"])
    with pytest.raises(SelfLockoutError) as exc_info:
        ensure_not_self_lockout(user=non_mod_admin, proposed_role_ids=[])
    assert isinstance(exc_info.value, ConfigError)
    assert isinstance(exc_info.value, ServiceError)
    assert not is_database_error(exc=exc_info.value)
    assert format_config_error_message(error=exc_info.value) == SELF_LOCKOUT_ERROR

    roles = [
        _make_role(111, "@everyone", is_default=True),
        _make_role(111, "GuildIdRole", is_default=False),
        _make_role(999, "Mods", is_default=False),
        _make_role(888, "Admins", is_default=False),
    ]
    assert extract_custom_admin_role_ids(roles=roles, guild_id=111) == ["999", "888"]


def test_emoji_validation_and_collision_helpers():
    guild = _make_guild()

    assert validate_emoji_input(raw=None, guild=guild, field_name="fame_emoji_id") is None
    assert validate_emoji_input(raw="   ", guild=guild, field_name="fame_emoji_id") is None
    assert validate_emoji_input(raw="⭐", guild=guild, field_name="fame_emoji_id") == "⭐"
    assert validate_emoji_input(raw="<:customstar:555001>", guild=guild, field_name="fame_emoji_id") == "555001"

    with pytest.raises(InvalidEmojiInputError) as shortcode_exc:
        validate_emoji_input(raw=":star:", guild=guild, field_name="fame_emoji_id")
    assert shortcode_exc.value.reason == "invalid_format"
    assert shortcode_exc.value.is_shortcode is True
    assert "Shortcodes like `:star:` are not supported" in format_config_error_message(error=shortcode_exc.value)

    with pytest.raises(InvalidEmojiInputError) as external_exc:
        validate_emoji_input(raw="999999", guild=guild, field_name="fame_emoji_id")
    assert external_exc.value.reason == "external_emoji"
    assert "not from this server" in format_config_error_message(error=external_exc.value)

    cfg = ServerConfig(server_id="111", fame_emoji_id="⭐", defame_emoji_id="👎")
    assert build_updated_fame_emojis(config=cfg, field="fame", emoji_value=None) == (None, "👎")
    assert build_updated_fame_emojis(config=cfg, field="defame", emoji_value="🔥") == ("⭐", "🔥")

    with pytest.raises(SameFameEmojiError) as same_exc:
        build_updated_fame_emojis(config=cfg, field="defame", emoji_value="⭐️")
    assert format_config_error_message(error=same_exc.value) == "fame_emoji_id and defame_emoji_id must be different"


async def test_config_mutation_services_and_error_classification():
    mock_db = MagicMock()
    non_mod_admin = _make_member(roles=[999], moderate_members=False)
    mod_admin = _make_member(roles=[999], moderate_members=True)
    updated_cfg = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])
    db_exc = ServerSelectionTimeoutError("db down")

    with patch("services.config.actions.set_embed_color", new=AsyncMock(return_value=updated_cfg)) as mock_color:
        assert await update_embed_color(db=mock_db, guild_id=111, embed_color="gold") == updated_cfg
    mock_color.assert_awaited_once_with(db=mock_db, server_id="111", embed_color="gold")

    with (
        patch("services.config.actions.set_embed_color", new=AsyncMock(side_effect=db_exc)),
        pytest.raises(ConfigSaveError) as save_db_exc,
    ):
        await update_embed_color(db=mock_db, guild_id=111, embed_color="gold")
    assert save_db_exc.value.is_db_error is True
    assert format_config_error_message(error=save_db_exc.value) == GENERIC_ERROR

    with (
        patch("services.config.actions.set_embed_color", new=AsyncMock(side_effect=RuntimeError("boom"))),
        pytest.raises(ConfigSaveError) as save_non_db_exc,
    ):
        await update_embed_color(db=mock_db, guild_id=111, embed_color="gold")
    assert save_non_db_exc.value.is_db_error is False
    assert format_config_error_message(error=save_non_db_exc.value) == CONFIG_SAVE_ERROR

    with (
        patch("services.config.actions.set_admin_roles", new=AsyncMock()) as mock_roles,
        pytest.raises(SelfLockoutError),
    ):
        await update_admin_roles(db=mock_db, guild_id=111, actor=non_mod_admin, proposed_role_ids=[])
    mock_roles.assert_not_awaited()

    with patch("services.config.actions.set_admin_roles", new=AsyncMock(return_value=updated_cfg)) as mock_roles:
        assert await update_admin_roles(db=mock_db, guild_id=111, actor=non_mod_admin, proposed_role_ids=["999"])
    mock_roles.assert_awaited_once_with(db=mock_db, server_id="111", role_ids=["999"])

    with (
        patch("services.config.actions.set_fame_emojis", new=AsyncMock()) as mock_emojis,
        pytest.raises(SameFameEmojiError),
    ):
        await update_fame_emojis(db=mock_db, guild_id=111, fame_emoji_id="⭐", defame_emoji_id="⭐️")
    mock_emojis.assert_not_awaited()

    emoji_cfg = ServerConfig(server_id="111", fame_emoji_id="⭐", defame_emoji_id="👎")
    cleared_cfg = ServerConfig(server_id="111", fame_emoji_id=None, defame_emoji_id="👎")
    with patch("services.config.actions.set_fame_emojis", new=AsyncMock(return_value=cleared_cfg)) as mock_emojis:
        res = await clear_fame_emoji(db=mock_db, guild_id=111, config=emoji_cfg, field="fame")
    assert res == cleared_cfg
    mock_emojis.assert_awaited_once_with(db=mock_db, server_id="111", fame_emoji_id=None, defame_emoji_id="👎")

    with (
        patch("services.config.actions.upsert_server_config", new=AsyncMock()) as mock_upsert,
        pytest.raises(SelfLockoutError),
    ):
        await reset_server_config(db=mock_db, guild_id=111, actor=non_mod_admin)
    mock_upsert.assert_not_awaited()

    default_cfg = ServerConfig(server_id="111")
    with patch("services.config.actions.upsert_server_config", new=AsyncMock(return_value=default_cfg)) as mock_upsert:
        assert await reset_server_config(db=mock_db, guild_id=111, actor=mod_admin) == default_cfg
    mock_upsert.assert_awaited_once_with(db=mock_db, server_id="111")


async def test_process_emoji_picker_reaction_outcomes():
    mock_db = MagicMock()
    guild = _make_guild()
    admin = _make_member(roles=[999])
    non_admin = _make_member(roles=[100])
    initial = ServerConfig(server_id="111", admin_role_ids=["999"], defame_emoji_id="👎")
    saved = ServerConfig(server_id="111", admin_role_ids=["999"], fame_emoji_id="⭐", defame_emoji_id="👎")
    expires = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    timeout = UserTimeout(server_id="111", user_id="222", moderator_id="333", expires_at=expires)

    with patch("services.config.actions.fetch_active_timeout", new=AsyncMock(side_effect=TimeoutLookupError("err"))):
        err_out = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert err_out.status == "load_error"
    assert err_out.is_db_error is True

    with patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=timeout)):
        to_out = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert to_out.status == "timeout"
    assert to_out.expires_at == expires

    with patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)):
        missing_actor = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=None, field="fame", raw_emoji="⭐"
        )
    assert missing_actor.status == "unauthorized"

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=initial)),
    ):
        unauth_out = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=non_admin, field="fame", raw_emoji="⭐"
        )
        unreadable_out = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji=None
        )
        collision_out = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="👎"
        )
    assert unauth_out.status == "unauthorized"
    assert unreadable_out.status == "retry"
    assert isinstance(unreadable_out.error, InvalidEmojiInputError)
    assert format_config_error_message(error=unreadable_out.error) == (
        "Could not read that reaction emoji. Please try another."
    )
    assert collision_out.status == "retry"
    assert isinstance(collision_out.error, SameFameEmojiError)

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        load_err_out = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert load_err_out.status == "load_error"
    assert load_err_out.is_db_error is False

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=initial)),
        patch(
            "services.config.actions.set_fame_emojis",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("down")),
        ),
    ):
        save_err_out = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert save_err_out.status == "save_error"
    assert save_err_out.is_db_error is True

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=initial)),
        patch("services.config.actions.set_fame_emojis", new=AsyncMock(return_value=saved)),
    ):
        saved_out = await process_emoji_picker_reaction(
            db=mock_db, guild=guild, user_id=222, actor=admin, field="fame", raw_emoji="⭐"
        )
    assert saved_out.status == "saved"
    assert saved_out.config == saved


def test_config_formatting_and_embed_builders():
    guild = _make_guild()
    cfg = ServerConfig(
        server_id="111",
        embed_color=EmbedColor.BLURPLE,
        admin_role_ids=["999", "404"],
        fame_emoji_id="555001",
        defame_emoji_id="👎",
    )

    assert format_emoji_display(emoji_value=None, guild=guild) == "Not set"
    assert format_emoji_display(emoji_value="555001", guild=guild) == "<:customstar:555001> (`:customstar:`)"
    assert "unavailable in this server" in format_emoji_display(emoji_value="999999", guild=guild)
    assert format_admin_roles_display(role_ids=[], guild=guild).startswith("None")
    assert format_admin_roles_display(role_ids=["999", "404"], guild=guild) == "<@&999>, Deleted role (`404`)"

    embed = build_config_embed(config=cfg, guild=guild)
    assert embed.title == "Server Configuration"
    assert embed.color.value == EmbedColor.BLURPLE.hex_value

    prompt = build_reset_prompt_embed(config=cfg, guild=guild)
    assert prompt.title == "Reset Server Configuration?"
    assert f"→ `{DEFAULT_EMBED_COLOR.value}`" in prompt.description

    class CustomConfigError(ConfigError):
        pass

    with pytest.raises(TypeError, match="Unsupported config error type"):
        format_config_error_message(error=CustomConfigError("unexpected"))
