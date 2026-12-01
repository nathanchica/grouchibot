import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from bot import GrouchiBot
from cogs.config import CONFIG_COMMAND_DOCS, ConfigCog, setup
from db.constants import DEFAULT_EMBED_COLOR, EmbedColor
from db.models import ServerConfig
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    CONFIG_LOAD_ERROR,
    DB_UNAVAILABLE_ERROR,
    GUILD_ONLY_ERROR,
)
from views.config import (
    CALLER_ONLY_CONTROL_ERROR,
    SELF_LOCKOUT_ERROR,
    ConfigEditView,
    ConfigResetConfirmView,
)

_DEFAULT = object()


@pytest.fixture(autouse=True)
def _mock_no_active_timeouts(monkeypatch: pytest.MonkeyPatch):
    async def _no_timeout(*, db, guild_id, user_id, timeout_seconds=None):
        return None

    monkeypatch.setattr("bot.fetch_active_timeout", _no_timeout)
    monkeypatch.setattr("views.common.fetch_active_timeout", _no_timeout)
    monkeypatch.setattr("views.config.editor.fetch_active_timeout", _no_timeout)


def _make_role(role_id: int, name: str, *, is_default: bool = False) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.is_default = MagicMock(return_value=is_default)
    role.mention = f"<@&{role_id}>"
    return role


def _make_emoji(emoji_id: int, name: str, *, animated: bool = False) -> MagicMock:
    emoji = MagicMock(spec=discord.Emoji)
    emoji.id = emoji_id
    emoji.name = name
    prefix = "<a:" if animated else "<:"
    emoji.__str__ = MagicMock(return_value=f"{prefix}{name}:{emoji_id}>")
    return emoji


def _make_guild(
    *,
    guild_id: int = 111,
    roles: list[MagicMock] | None = None,
    emojis: list[MagicMock] | None = None,
) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    everyone = _make_role(guild_id, "@everyone", is_default=True)
    mods = _make_role(999, "Mods")
    admins = _make_role(888, "Server Admin")
    helpers = _make_role(777, "Helpers")
    all_roles = roles if roles is not None else [everyone, mods, admins, helpers]
    guild.roles = all_roles
    role_map = {role.id: role for role in all_roles}
    guild.get_role = MagicMock(side_effect=lambda rid: role_map.get(rid))

    star = _make_emoji(555001, "customstar")
    boo = _make_emoji(555002, "customboo")
    all_emojis = emojis if emojis is not None else [star, boo]
    guild.emojis = all_emojis
    emoji_map = {emoji.id: emoji for emoji in all_emojis}
    guild.get_emoji = MagicMock(side_effect=lambda eid: emoji_map.get(eid))

    guild.me = MagicMock(spec=discord.Member)
    guild.me.display_name = "grouchibot"
    return guild


def _make_member(
    *,
    user_id: int = 222,
    roles: list[MagicMock] | list[int] | None = None,
    permissions: discord.Permissions | None = None,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.__str__ = lambda self: f"user#{user_id}"
    if roles is None:
        member.roles = [_make_role(999, "Mods")]
    elif roles and isinstance(roles[0], int):
        member.roles = [_make_role(role_id, f"Role{role_id}") for role_id in roles]  # type: ignore[arg-type]
    else:
        member.roles = roles
    member.guild_permissions = permissions if permissions is not None else discord.Permissions.none()
    return member


def _make_context(
    *,
    guild: MagicMock | object | None = _DEFAULT,
    roles: list[int] | None = None,
    permissions: discord.Permissions | None = None,
    author_id: int = 222,
) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    reply_msg = MagicMock(spec=discord.Message)
    reply_msg.id = 888001
    reply_msg.edit = AsyncMock()
    reply_msg.remove_reaction = AsyncMock()
    context.reply = AsyncMock(return_value=reply_msg)
    context.author = _make_member(
        user_id=author_id,
        roles=[999] if roles is None else roles,
        permissions=permissions,
    )
    context.message = MagicMock(spec=discord.Message)
    context.message.attachments = []
    if guild is None:
        context.guild = None
    else:
        context.guild = _make_guild() if guild is _DEFAULT else guild
        reply_msg.guild = context.guild
    return context


def _make_interaction(
    *,
    guild: MagicMock | object | None = _DEFAULT,
    user: MagicMock | None = None,
    message: MagicMock | object | None = _DEFAULT,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = _make_guild() if guild is _DEFAULT else guild
    interaction.user = user if user is not None else _make_member()
    interaction.client = MagicMock(spec=commands.Bot)
    interaction.client.db = MagicMock()
    interaction.message = MagicMock(spec=discord.Message) if message is _DEFAULT else message
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    original_msg = MagicMock(spec=discord.InteractionMessage)
    original_msg.edit = AsyncMock()
    interaction.original_response = AsyncMock(return_value=original_msg)
    return interaction


def _assert_safe_reply(context: MagicMock, expected_substring: str | None = None) -> str:
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.await_args
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    reply_text = args[0]
    if expected_substring is not None:
        assert expected_substring in reply_text
    return reply_text


def _assert_safe_embed_reply(
    context: MagicMock,
    *,
    expected_title: str | None = None,
    expected_color: int | None = None,
    expect_view: bool = False,
) -> discord.Embed:
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.await_args
    assert args == ()
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    if expected_title is not None:
        assert embed.title == expected_title
    if expected_color is not None:
        assert embed.color is not None and embed.color.value == expected_color
    if expect_view:
        assert isinstance(kwargs.get("view"), discord.ui.View)
    else:
        assert "view" not in kwargs
    return embed


def _assert_safe_layout_reply(context: MagicMock, *, expected_color: int | None = None) -> ConfigEditView:
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.await_args
    assert args == ()
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    assert "embed" not in kwargs
    view = kwargs["view"]
    assert isinstance(view, ConfigEditView)
    assert isinstance(view, discord.ui.LayoutView)
    if expected_color is not None:
        assert view.container.accent_color == expected_color
    return view


def _container_text(view: ConfigEditView) -> str:
    texts: list[str] = []
    for child in view.container.children:
        if isinstance(child, discord.ui.TextDisplay):
            texts.append(child.content)
        elif isinstance(child, discord.ui.Section):
            texts.extend(item.content for item in child.children if isinstance(item, discord.ui.TextDisplay))
    return "\n".join(texts)


@pytest.fixture
def config_cog() -> ConfigCog:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
    bot.user = MagicMock(display_name="grouchibot")
    return ConfigCog(bot)


async def test_setup_registers_config_cog():
    bot = MagicMock(spec=commands.Bot)
    bot.add_cog = AsyncMock()

    await setup(bot)

    bot.add_cog.assert_awaited_once()
    cog = bot.add_cog.await_args.args[0]
    assert isinstance(cog, ConfigCog)
    assert cog.bot is bot


async def test_config_authorization_guards(config_cog: ConfigCog):
    dm_context = _make_context(guild=None)
    await config_cog.show_config.callback(config_cog, dm_context)
    _assert_safe_reply(dm_context, GUILD_ONLY_ERROR)

    config_cog.bot.db = None
    no_db_context = _make_context()
    await config_cog.show_config.callback(config_cog, no_db_context)
    _assert_safe_reply(no_db_context, DB_UNAVAILABLE_ERROR)

    config_cog.bot.db = MagicMock()
    db_err_context = _make_context()
    with patch("cogs.config.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await config_cog.show_config.callback(config_cog, db_err_context)
    _assert_safe_reply(db_err_context, CONFIG_LOAD_ERROR)

    non_admin_context = _make_context(roles=[123])
    config = ServerConfig(server_id="111", admin_role_ids=["999"])
    with patch("cogs.config.get_server_config", new=AsyncMock(return_value=config)):
        await config_cog.show_config.callback(config_cog, non_admin_context)
    _assert_safe_reply(non_admin_context, ADMIN_PERMISSION_ERROR)


async def test_config_fallback_moderate_members_permission_when_admin_roles_empty(config_cog: ConfigCog):
    mod_context = _make_context(roles=[], permissions=discord.Permissions(moderate_members=True))
    non_mod_context = _make_context(roles=[], permissions=discord.Permissions.none())
    default_config = ServerConfig(server_id="111")

    with patch("cogs.config.get_server_config", new=AsyncMock(return_value=default_config)):
        await config_cog.show_config.callback(config_cog, mod_context)
        await config_cog.show_config.callback(config_cog, non_mod_context)

    _assert_safe_embed_reply(mod_context, expected_title="Server Configuration")
    _assert_safe_reply(non_mod_context, ADMIN_PERMISSION_ERROR)


async def test_config_group_usage_embed_and_tree_formatting(config_cog: ConfigCog):
    admin_context = _make_context(roles=[999])
    config = ServerConfig(server_id="111", embed_color=EmbedColor.BLURPLE, admin_role_ids=["999"])

    with patch("cogs.config.get_server_config", new=AsyncMock(return_value=config)):
        await config_cog.config_group.callback(config_cog, admin_context)

    root_embed = _assert_safe_embed_reply(
        admin_context,
        expected_title="config [settings]",
        expected_color=EmbedColor.BLURPLE.hex_value,
    )
    assert root_embed.description == CONFIG_COMMAND_DOCS.summary
    assert [f.name for f in root_embed.fields] == [
        "@grouchibot config",
        "@grouchibot config show [view]",
        "@grouchibot config edit [ui]",
        "@grouchibot config reset",
    ]
    assert root_embed.fields[0].value == "```\nconfig\n├─ show\n├─ edit\n└─ reset\n```"


async def test_config_show_formats_fields_including_deleted_roles_and_emojis(config_cog: ConfigCog):
    context = _make_context(roles=[999])
    config = ServerConfig(
        server_id="111",
        embed_color=EmbedColor.GOLD,
        admin_role_ids=["999", "404404"],
        fame_emoji_id="555001",
        defame_emoji_id="999999",
    )

    with patch("cogs.config.get_server_config", new=AsyncMock(return_value=config)):
        await config_cog.show_config.callback(config_cog, context)

    embed = _assert_safe_embed_reply(
        context,
        expected_title="Server Configuration",
        expected_color=EmbedColor.GOLD.hex_value,
    )
    assert [field.name for field in embed.fields] == [
        "Embed Color",
        "Admin Roles",
        "Fame Emoji (+1)",
        "Defame Emoji (-1)",
    ]
    assert all(not field.inline for field in embed.fields)
    fields = {field.name: field.value for field in embed.fields}
    assert "`gold` (`#F1C40F`)" in fields["Embed Color"]
    assert "<@&999>" in fields["Admin Roles"]
    assert "Deleted role (`404404`)" in fields["Admin Roles"]
    assert "<:customstar:555001>" in fields["Fame Emoji (+1)"]
    assert "unavailable in this server" in fields["Defame Emoji (-1)"]


async def test_config_reset_prompts_with_confirmation_view_and_handles_buttons(config_cog: ConfigCog):
    config = ServerConfig(
        server_id="111",
        embed_color=EmbedColor.RED,
        admin_role_ids=["999"],
        fame_emoji_id="⭐",
    )
    default_config = ServerConfig(server_id="111")

    # Self-lockout prevented before prompting
    lockout_ctx = _make_context(roles=[999], permissions=discord.Permissions.none())
    with patch("cogs.config.get_server_config", new=AsyncMock(return_value=config)):
        await config_cog.reset_config.callback(config_cog, lockout_ctx)
    _assert_safe_reply(lockout_ctx, SELF_LOCKOUT_ERROR)

    # Authorized admin with Moderate Members gets confirmation view
    ctx = _make_context(roles=[999], permissions=discord.Permissions(moderate_members=True))
    with patch("cogs.config.get_server_config", new=AsyncMock(return_value=config)):
        await config_cog.reset_config.callback(config_cog, ctx)

    _assert_safe_embed_reply(
        ctx,
        expected_title="Reset Server Configuration?",
        expected_color=EmbedColor.RED.hex_value,
        expect_view=True,
    )
    confirm_view = ctx.reply.await_args.kwargs["view"]
    assert isinstance(confirm_view, ConfigResetConfirmView)

    # Non-caller cannot click Confirm or Cancel
    other_interaction = _make_interaction(user=_make_member(user_id=9999))
    await confirm_view.confirm_button.callback(other_interaction)
    other_interaction.response.send_message.assert_awaited_once_with(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)

    # Caller clicking Cancel aborts without touching DB
    cancel_interaction = _make_interaction(user=ctx.author)
    with patch("views.config.reset.upsert_server_config", new=AsyncMock()) as mock_upsert:
        await confirm_view.cancel_button.callback(cancel_interaction)
    mock_upsert.assert_not_called()
    assert confirm_view.confirm_button.disabled is True
    assert confirm_view.cancel_button.disabled is True
    cancel_embed = cancel_interaction.response.edit_message.await_args.kwargs["embed"]
    assert cancel_embed.title == "Reset Cancelled"

    # Confirm Reset flow executes upsert_server_config and disables controls
    fresh_view = ConfigResetConfirmView(
        db=config_cog.bot.db,
        author_id=ctx.author.id,
        config=config,
        guild=ctx.guild,
    )
    confirm_interaction = _make_interaction(guild=ctx.guild, user=ctx.author)
    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=config)),
        patch("views.config.reset.upsert_server_config", new=AsyncMock(return_value=default_config)) as mock_upsert,
    ):
        await fresh_view.confirm_button.callback(confirm_interaction)

    mock_upsert.assert_awaited_once_with(db=config_cog.bot.db, server_id="111")
    assert fresh_view.confirm_button.disabled is True
    assert fresh_view.cancel_button.disabled is True
    reset_embed = confirm_interaction.response.edit_message.await_args.kwargs["embed"]
    assert reset_embed.title == "Server Configuration Reset"
    assert reset_embed.color.value == DEFAULT_EMBED_COLOR.hex_value


async def test_config_reset_view_timeout_disables_buttons_and_edits_message():
    config = ServerConfig(server_id="111", embed_color=EmbedColor.ORANGE)
    view = ConfigResetConfirmView(db=MagicMock(), author_id=222, config=config)
    view.message = MagicMock(spec=discord.Message)
    view.message.edit = AsyncMock()

    await view.on_timeout()

    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    view.message.edit.assert_awaited_once()
    assert view.message.edit.await_args.kwargs["embed"].title == "Reset Timed Out"


def _make_reaction_payload(
    *,
    message_id: int = 888001,
    user_id: int = 222,
    member: MagicMock | None = None,
    emoji_id: int | None = None,
    emoji_name: str | None = "⭐",
) -> MagicMock:
    payload = MagicMock(spec=discord.RawReactionActionEvent)
    payload.message_id = message_id
    payload.user_id = user_id
    payload.member = member
    emoji = MagicMock(spec=discord.PartialEmoji)
    emoji.id = emoji_id
    emoji.name = emoji_name
    payload.emoji = emoji
    return payload


async def test_config_edit_view_interactions_clear_reset_and_done(config_cog: ConfigCog):
    config_cog.bot.wait_for = AsyncMock(side_effect=asyncio.CancelledError)
    initial = ServerConfig(
        server_id="111",
        embed_color=EmbedColor.TEAL,
        admin_role_ids=["999"],
        fame_emoji_id="555001",
        defame_emoji_id="👎",
    )
    ctx = _make_context(roles=[999], permissions=discord.Permissions(moderate_members=True))

    with patch("cogs.config.get_server_config", new=AsyncMock(return_value=initial)):
        await config_cog.edit_config.callback(config_cog, ctx)

    edit_view = _assert_safe_layout_reply(ctx, expected_color=EmbedColor.TEAL.hex_value)
    assert edit_view.total_children_count <= 40
    assert len(edit_view.to_components()) == 1
    assert len(edit_view.color_select.options) == len(EmbedColor)
    assert [opt.value for opt in edit_view.color_select.options if opt.default] == ["teal"]
    assert [dv.id for dv in edit_view.roles_select.default_values] == [999]

    # Verify vertical layout order and inline Edit Fame Emoji / Edit Defame Emoji section buttons
    sections = [child for child in edit_view.container.children if isinstance(child, discord.ui.Section)]
    assert len(sections) == 2
    assert sections[0].accessory is edit_view.fame_emoji_button
    assert edit_view.fame_emoji_button.label == "Edit Fame Emoji"
    assert "**Fame Emoji (+1)**" in sections[0].children[0].content
    assert sections[1].accessory is edit_view.defame_emoji_button
    assert edit_view.defame_emoji_button.label == "Edit Defame Emoji"
    assert "**Defame Emoji (-1)**" in sections[1].children[0].content

    rendered_text = _container_text(edit_view)
    assert rendered_text.index("**Embed Color**") < rendered_text.index("**Admin Roles**")
    assert rendered_text.index("**Admin Roles**") < rendered_text.index("**Fame Emoji (+1)**")
    assert rendered_text.index("**Fame Emoji (+1)**") < rendered_text.index("**Defame Emoji (-1)**")

    # Non-caller blocked
    stranger = _make_interaction(guild=ctx.guild, user=_make_member(user_id=7777))
    await edit_view.color_select.callback(stranger)
    stranger.response.send_message.assert_awaited_once_with(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)

    # Color select updates DB and refreshes default option + container accent color
    color_updated = ServerConfig(
        server_id="111",
        embed_color=EmbedColor.PINK,
        admin_role_ids=["999"],
        fame_emoji_id="555001",
        defame_emoji_id="👎",
    )
    color_interaction = _make_interaction(guild=ctx.guild, user=ctx.author)
    edit_view.color_select._values = ["pink"]
    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=initial)),
        patch("views.config.controls.set_embed_color", new=AsyncMock(return_value=color_updated)) as mock_set_color,
    ):
        await edit_view.color_select.callback(color_interaction)
    mock_set_color.assert_awaited_once_with(db=config_cog.bot.db, server_id="111", embed_color="pink")
    assert [opt.value for opt in edit_view.color_select.options if opt.default] == ["pink"]
    edited_view = color_interaction.response.edit_message.await_args.kwargs["view"]
    assert edited_view is edit_view
    assert "embed" not in color_interaction.response.edit_message.await_args.kwargs
    assert edit_view.container.accent_color == EmbedColor.PINK.hex_value

    # Role select rejects self-lockout and accepts valid roles
    role_lockout_interaction = _make_interaction(
        guild=ctx.guild,
        user=_make_member(user_id=ctx.author.id, roles=[999], permissions=discord.Permissions.none()),
    )
    edit_view.roles_select._values = [_make_role(888, "Server Admin")]
    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=color_updated)),
        patch("views.config.controls.set_admin_roles", new=AsyncMock()) as mock_set_roles,
    ):
        await edit_view.roles_select.callback(role_lockout_interaction)
    mock_set_roles.assert_not_called()
    role_lockout_interaction.response.send_message.assert_awaited_once_with(SELF_LOCKOUT_ERROR, ephemeral=True)

    roles_updated = ServerConfig(
        server_id="111",
        embed_color=EmbedColor.PINK,
        admin_role_ids=["999", "888"],
        fame_emoji_id="555001",
        defame_emoji_id="👎",
    )
    roles_ok_interaction = _make_interaction(guild=ctx.guild, user=ctx.author)
    edit_view.roles_select._values = [_make_role(999, "Mods"), _make_role(888, "Server Admin")]
    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=color_updated)),
        patch("views.config.controls.set_admin_roles", new=AsyncMock(return_value=roles_updated)) as mock_set_roles,
    ):
        await edit_view.roles_select.callback(roles_ok_interaction)
    mock_set_roles.assert_awaited_once_with(db=config_cog.bot.db, server_id="111", role_ids=["999", "888"])
    assert [dv.id for dv in edit_view.roles_select.default_values] == [999, 888]

    # Clicking Edit Fame Emoji enters reaction picker (hiding other fields) with Clear Emoji & Cancel buttons
    picker_open_interaction = _make_interaction(guild=ctx.guild, user=ctx.author, message=edit_view.message)
    with patch("views.common.get_server_config", new=AsyncMock(return_value=roles_updated)):
        await edit_view.fame_emoji_button.callback(picker_open_interaction)
    assert edit_view.is_picking_emoji is True
    assert edit_view.pending_emoji_field == "fame"
    picker_text = _container_text(edit_view)
    assert "**Fame Emoji (+1)**" in picker_text
    assert "<:customstar:555001>" in picker_text
    assert "**Embed Color**" not in picker_text
    assert "**Admin Roles**" not in picker_text
    assert "**Defame Emoji (-1)**" not in picker_text
    picker_rows = [child for child in edit_view.container.children if isinstance(child, discord.ui.ActionRow)]
    assert len(picker_rows) == 1
    assert picker_rows[0].children == [edit_view.clear_emoji_button, edit_view.cancel_emoji_button]

    emojis_updated = ServerConfig(
        server_id="111",
        embed_color=EmbedColor.PINK,
        admin_role_ids=["999", "888"],
        fame_emoji_id=None,
        defame_emoji_id="👎",
    )
    clear_emoji_interaction = _make_interaction(guild=ctx.guild, user=ctx.author, message=edit_view.message)
    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=roles_updated)),
        patch("views.config.controls.set_fame_emojis", new=AsyncMock(return_value=emojis_updated)) as mock_set_emojis,
    ):
        await edit_view.clear_emoji_button.callback(clear_emoji_interaction)
    mock_set_emojis.assert_awaited_once_with(
        db=config_cog.bot.db,
        server_id="111",
        fame_emoji_id=None,
        defame_emoji_id="👎",
    )
    assert edit_view.is_picking_emoji is False
    assert edit_view.color_select.view is edit_view
    assert "embed" not in clear_emoji_interaction.response.edit_message.await_args.kwargs
    clear_emoji_interaction.response.edit_message.assert_awaited_once_with(view=edit_view)

    # Reset All button opens ephemeral confirmation that captures original_response and refreshes parent on confirm
    reset_btn_interaction = _make_interaction(guild=ctx.guild, user=ctx.author)
    with patch("views.common.get_server_config", new=AsyncMock(return_value=emojis_updated)):
        await edit_view.reset_button.callback(reset_btn_interaction)
    ephemeral_confirm_view = reset_btn_interaction.response.send_message.await_args.kwargs["view"]
    assert reset_btn_interaction.response.send_message.await_args.kwargs["ephemeral"] is True
    assert isinstance(ephemeral_confirm_view, ConfigResetConfirmView)
    reset_btn_interaction.original_response.assert_awaited_once()
    assert ephemeral_confirm_view.message is reset_btn_interaction.original_response.return_value

    # Verify ephemeral confirmation message timeout disables controls via captured original_response
    await ephemeral_confirm_view.on_timeout()
    assert ephemeral_confirm_view.confirm_button.disabled is True
    assert ephemeral_confirm_view.cancel_button.disabled is True
    reset_btn_interaction.original_response.return_value.edit.assert_awaited_once()

    # Re-open Reset All with original_response failing transiently (should still open confirmation cleanly)
    http_err_interaction = _make_interaction(guild=ctx.guild, user=ctx.author)
    http_err_interaction.original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), "Transient error")
    )
    with patch("views.common.get_server_config", new=AsyncMock(return_value=emojis_updated)):
        await edit_view.reset_button.callback(http_err_interaction)
    ephemeral_confirm_view = http_err_interaction.response.send_message.await_args.kwargs["view"]
    assert ephemeral_confirm_view.message is None

    default_config = ServerConfig(server_id="111")
    ephemeral_confirm_interaction = _make_interaction(guild=ctx.guild, user=ctx.author)
    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=emojis_updated)),
        patch("views.config.reset.upsert_server_config", new=AsyncMock(return_value=default_config)),
    ):
        await ephemeral_confirm_view.confirm_button.callback(ephemeral_confirm_interaction)
    edit_view.message.edit.assert_awaited_once_with(view=edit_view)
    assert edit_view.config == default_config

    # Done button closes and disables all items
    done_interaction = _make_interaction(guild=ctx.guild, user=ctx.author)
    await edit_view.done_button.callback(done_interaction)
    for item in (
        edit_view.color_select,
        edit_view.roles_select,
        edit_view.fame_emoji_button,
        edit_view.defame_emoji_button,
        edit_view.reset_button,
        edit_view.done_button,
    ):
        assert item.disabled is True
    done_text = _container_text(edit_view)
    assert "Server Configuration (Closed)" in done_text
    assert "Use the controls below" not in done_text
    done_interaction.response.edit_message.assert_awaited_once_with(view=edit_view)


async def test_config_edit_view_reaction_picker_captures_valid_emoji_and_handles_forbidden_cleanup():
    guild = _make_guild()
    author = _make_member(roles=[999])
    bot = MagicMock(spec=commands.Bot)
    initial = ServerConfig(server_id="111", admin_role_ids=["999"], defame_emoji_id="👎")
    saved_fame = ServerConfig(server_id="111", admin_role_ids=["999"], fame_emoji_id="555001", defame_emoji_id="👎")

    view = ConfigEditView(db=MagicMock(), author_id=author.id, config=initial, guild=guild, bot=bot)
    msg = MagicMock(spec=discord.Message)
    msg.id = 888001
    msg.guild = guild
    msg.edit = AsyncMock()
    forbidden_resp = MagicMock(status=403, reason="Forbidden")
    msg.remove_reaction = AsyncMock(side_effect=discord.Forbidden(forbidden_resp, "Missing Manage Messages"))
    view.message = msg

    payload = _make_reaction_payload(
        message_id=msg.id, user_id=author.id, member=author, emoji_id=555001, emoji_name="customstar"
    )

    async def fake_wait_for(event, *, check, timeout):
        assert event == "raw_reaction_add"
        assert check(payload) is True
        assert check(_make_reaction_payload(message_id=msg.id, user_id=9999)) is False
        assert check(_make_reaction_payload(message_id=123, user_id=author.id)) is False
        return payload

    bot.wait_for = AsyncMock(side_effect=fake_wait_for)
    interaction = _make_interaction(guild=guild, user=author, message=msg)

    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=initial)),
        patch("views.config.editor.get_server_config", new=AsyncMock(return_value=initial)),
        patch("views.config.editor.set_fame_emojis", new=AsyncMock(return_value=saved_fame)) as mock_set_emojis,
    ):
        await view.fame_emoji_button.callback(interaction)
        reaction_task = view._reaction_task
        assert reaction_task is not None
        await reaction_task

    mock_set_emojis.assert_awaited_once_with(
        db=view.db,
        server_id="111",
        fame_emoji_id="555001",
        defame_emoji_id="👎",
    )
    msg.remove_reaction.assert_awaited_once()
    assert view.is_picking_emoji is False
    assert view.config == saved_fame
    assert view.color_select.view is view
    assert "Updated the **fame** reaction emoji." in _container_text(view)
    msg.edit.assert_awaited_once_with(view=view)


async def test_config_edit_view_reaction_picker_retries_on_invalid_or_colliding_emoji():
    guild = _make_guild()
    author = _make_member(roles=[999])
    bot = MagicMock(spec=commands.Bot)
    initial = ServerConfig(server_id="111", admin_role_ids=["999"], fame_emoji_id="⭐")
    saved_defame = ServerConfig(server_id="111", admin_role_ids=["999"], fame_emoji_id="⭐", defame_emoji_id="👎")

    view = ConfigEditView(db=MagicMock(), author_id=author.id, config=initial, guild=guild, bot=bot)
    msg = MagicMock(spec=discord.Message)
    msg.id = 888001
    msg.guild = guild
    msg.edit = AsyncMock()
    msg.remove_reaction = AsyncMock()
    view.message = msg

    external_payload = _make_reaction_payload(user_id=author.id, member=author, emoji_id=999999, emoji_name="external")
    colliding_payload = _make_reaction_payload(user_id=author.id, member=author, emoji_id=None, emoji_name="⭐️")
    valid_payload = _make_reaction_payload(user_id=author.id, member=author, emoji_id=None, emoji_name="👎")
    bot.wait_for = AsyncMock(side_effect=[external_payload, colliding_payload, valid_payload])

    captured_texts: list[str] = []
    msg.edit.side_effect = lambda **kwargs: captured_texts.append(_container_text(kwargs["view"]))

    interaction = _make_interaction(guild=guild, user=author, message=msg)
    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=initial)),
        patch("views.config.editor.get_server_config", new=AsyncMock(return_value=initial)),
        patch("views.config.editor.set_fame_emojis", new=AsyncMock(return_value=saved_defame)) as mock_set_emojis,
    ):
        await view.defame_emoji_button.callback(interaction)
        reaction_task = view._reaction_task
        assert reaction_task is not None
        await reaction_task

    assert msg.remove_reaction.await_count == 3
    assert msg.edit.await_count == 3
    assert "not from this server" in captured_texts[0]
    assert "must be different" in captured_texts[1]
    assert "Updated the **defame** reaction emoji." in captured_texts[2]
    mock_set_emojis.assert_awaited_once_with(
        db=view.db,
        server_id="111",
        fame_emoji_id="⭐",
        defame_emoji_id="👎",
    )
    assert view.is_picking_emoji is False


async def test_config_edit_view_reaction_picker_clear_cancel_and_timeout():
    guild = _make_guild()
    author = _make_member(roles=[999])
    bot = MagicMock(spec=commands.Bot)
    initial = ServerConfig(server_id="111", admin_role_ids=["999"], fame_emoji_id="⭐", defame_emoji_id="👎")
    cleared_fame = ServerConfig(server_id="111", admin_role_ids=["999"], fame_emoji_id=None, defame_emoji_id="👎")

    view = ConfigEditView(
        db=MagicMock(), author_id=author.id, config=initial, guild=guild, bot=bot, reaction_timeout=0.05
    )
    msg = MagicMock(spec=discord.Message)
    msg.id = 888001
    msg.guild = guild
    msg.edit = AsyncMock()
    view.message = msg

    # Timeout restores normal controls with timeout note
    bot.wait_for = AsyncMock(side_effect=TimeoutError)
    open_interaction = _make_interaction(guild=guild, user=author, message=msg)
    with patch("views.common.get_server_config", new=AsyncMock(return_value=initial)):
        await view.fame_emoji_button.callback(open_interaction)
        reaction_task = view._reaction_task
        assert reaction_task is not None
        await reaction_task
    assert view.is_picking_emoji is False
    assert "Timed out waiting for a reaction" in _container_text(view)

    # Cancel aborts pending wait_for task and restores controls
    pending_future = asyncio.Event()

    async def blocking_wait(*args, **kwargs):
        await pending_future.wait()

    bot.wait_for = AsyncMock(side_effect=blocking_wait)
    with patch("views.common.get_server_config", new=AsyncMock(return_value=initial)):
        await view.fame_emoji_button.callback(_make_interaction(guild=guild, user=author, message=msg))
    assert view.clear_emoji_button.disabled is False
    cancel_interaction = _make_interaction(guild=guild, user=author, message=msg)
    await view.cancel_emoji_button.callback(cancel_interaction)
    await asyncio.sleep(0)
    assert view.is_picking_emoji is False
    assert "Cancelled emoji selection." in _container_text(view)

    # Clear Emoji clears the pending field and disables Clear when field is already unset
    with patch("views.common.get_server_config", new=AsyncMock(return_value=initial)):
        await view.fame_emoji_button.callback(_make_interaction(guild=guild, user=author, message=msg))
    clear_interaction = _make_interaction(guild=guild, user=author, message=msg)
    with (
        patch("views.common.get_server_config", new=AsyncMock(return_value=initial)),
        patch("views.config.controls.set_fame_emojis", new=AsyncMock(return_value=cleared_fame)) as mock_clear,
    ):
        await view.clear_emoji_button.callback(clear_interaction)
    mock_clear.assert_awaited_once_with(db=view.db, server_id="111", fame_emoji_id=None, defame_emoji_id="👎")
    assert view.is_picking_emoji is False

    # Re-entering Fame Emoji picker when fame_emoji_id is None disables Clear Emoji button
    with patch("views.common.get_server_config", new=AsyncMock(return_value=cleared_fame)):
        await view.fame_emoji_button.callback(_make_interaction(guild=guild, user=author, message=msg))
    assert view.clear_emoji_button.disabled is True
    view.exit_emoji_picker()


async def test_grouchibot_mention_dispatch_and_message_edit_for_config_commands():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    await bot.add_cog(ConfigCog(bot))
    assert [cmd.name for cmd in bot.commands] == ["config"]

    fake_bot_user = MagicMock(id=777777777777777777)
    fake_bot_user.display_name = "grouchibot"
    bot._connection.user = fake_bot_user

    guild = _make_guild()
    author = _make_member(roles=[999], permissions=discord.Permissions(moderate_members=True))

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = author
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    initial = ServerConfig(server_id="111", embed_color=EmbedColor.AQUA, admin_role_ids=["999"])

    with (
        patch("cogs.config.get_server_config", new=AsyncMock(return_value=initial)),
        patch.object(
            commands.Context, "reply", new=AsyncMock(return_value=MagicMock(spec=discord.Message))
        ) as mock_reply,
    ):
        before_msg = make_msg(f"<@{fake_bot_user.id}> settings")
        await bot.process_commands(before_msg)
        assert mock_reply.await_args.kwargs["embed"].title == "config [settings]"

        edited_msg = make_msg(f"<@{fake_bot_user.id}> config view")
        await bot.on_message_edit(before_msg, edited_msg)
        assert mock_reply.await_args.kwargs["embed"].title == "Server Configuration"

        edit_ctx = await bot.get_context(make_msg(f"<@{fake_bot_user.id}> config ui"))
        assert edit_ctx.valid
        await bot.invoke(edit_ctx)
        assert isinstance(mock_reply.await_args.kwargs["view"], ConfigEditView)

        reset_ctx = await bot.get_context(make_msg(f"<@{fake_bot_user.id}> config reset"))
        assert reset_ctx.valid
        await bot.invoke(reset_ctx)
        assert mock_reply.await_args.kwargs["embed"].title == "Reset Server Configuration?"
        assert isinstance(mock_reply.await_args.kwargs["view"], ConfigResetConfirmView)
