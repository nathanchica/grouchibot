from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from sqlalchemy.exc import OperationalError

from data.daily_levelup.constants import DEFAULT_DAILY_LEVELUP_MESSAGE
from data.server_config.constants import EmbedColor
from services.classicrank.daily_levelup_types import DailyLevelupPreview, RenderedLevelupPage
from services.server_config.daily_levelup import DailyLevelupChannelUpdateResult
from services.server_config.errors import ServerConfigError
from tests.factories import make_daily_levelup_config, make_server_config
from utils.constants import GENERIC_ERROR, SERVER_CONFIG_LOAD_ERROR
from views.classicrank.levelup_image import DailyLevelUpRow
from views.context import ViewContext
from views.server_config import daily_levelup_controls as controls_mod
from views.server_config import reset as reset_mod
from views.server_config.daily_levelup_editor import DailyLevelupConfigEditView
from views.server_config.daily_levelup_formatting import (
    DAILY_LEVELUP_PREVIEW_ERROR,
    DAILY_LEVELUP_SAVE_ERROR,
    build_daily_levelup_config_embed,
    build_daily_levelup_reset_prompt_embed,
    format_daily_levelup_compact_status,
    format_daily_levelup_roles_display,
    format_daily_levelup_status_warning,
)
from views.server_config.reset import DailyLevelupResetConfirmView


def _make_role(role_id: int, name: str) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    return role


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    mods = _make_role(999, "Mods")
    guild.get_role = MagicMock(side_effect=lambda rid: mods if rid == 999 else None)
    guild.get_channel_or_thread = MagicMock(return_value=None)
    guild.get_channel = MagicMock(return_value=None)
    return guild


def _make_interaction(
    *,
    guild: discord.Guild | None = None,
    user_id: int = 222,
    is_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild if guild is not None else _make_guild()
    interaction.guild_id = interaction.guild.id if interaction.guild is not None else None
    interaction.user = MagicMock(spec=discord.Member, id=user_id)
    interaction.message = MagicMock(spec=discord.Message, id=555)
    interaction.type = discord.InteractionType.component
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=is_done)
    interaction.response.defer = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.edit_original_response = AsyncMock(return_value=MagicMock(spec=discord.Message))
    interaction.original_response = AsyncMock(return_value=MagicMock(spec=discord.Message))
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _make_view_ctx(*, guild: discord.Guild | None = None, author_id: int = 222) -> ViewContext:
    return ViewContext(
        author_id=author_id,
        guild=guild,
        bot=MagicMock(spec=discord.Client),
        embed_color=EmbedColor.AQUA.hex_value,
    )


def _awaited_message(mock: AsyncMock) -> str:
    assert mock.await_args is not None
    msg = mock.await_args.kwargs["message"]
    assert isinstance(msg, str)
    return msg


def _rendered_texts(*, view: DailyLevelupConfigEditView) -> str:
    parts: list[str] = []
    for child in view.container.children:
        if isinstance(child, discord.ui.TextDisplay):
            parts.append(child.content)
        elif isinstance(child, discord.ui.Section):
            for item in child.children:
                if isinstance(item, discord.ui.TextDisplay):
                    parts.append(item.content)
    return "\n".join(parts)


def test_daily_levelup_formatting_helpers_and_embeds() -> None:
    guild = _make_guild(guild_id=111)
    assert format_daily_levelup_roles_display(role_ids=[111, 999, 404], guild=guild) == (
        "@everyone, <@&999>, Deleted role (`404`)"
    )

    missing_roles_cfg = make_daily_levelup_config(server_id=111, channel_id=777)
    warning = format_daily_levelup_status_warning(
        config=missing_roles_cfg,
        missing_permissions=("send_messages", "attach_files"),
    )
    assert warning is not None
    assert "select at least one allowed role" in warning
    assert "Send Messages, Attach Files" in warning

    missing_channel_cfg = make_daily_levelup_config(server_id=111, allowed_role_ids=[999])
    assert "select an announcement channel" in (format_daily_levelup_status_warning(config=missing_channel_cfg) or "")

    active_cfg = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[999])
    assert "Active (<#777>, 1 role)" in format_daily_levelup_compact_status(config=active_cfg)
    assert "Disabled." in format_daily_levelup_compact_status(config=None)

    embed = build_daily_levelup_config_embed(
        config=missing_roles_cfg,
        guild=guild,
        embed_color=EmbedColor.GOLD.hex_value,
        missing_permissions=("embed_links",),
    )
    assert all(field.value is not None for field in embed.fields)
    fields = {field.name: field.value or "" for field in embed.fields}
    assert "Incomplete" in fields["Status"]
    assert fields["Announcement Channel"] == "<#777>"
    assert "None" in fields["Allowed Roles"]
    assert DEFAULT_DAILY_LEVELUP_MESSAGE in fields["Message"]
    assert "Enabled" in fields["Level-Up Streaks"]
    assert "Embed Links" in fields["Channel Permissions Warning"]

    disabled_streaks_embed = build_daily_levelup_config_embed(
        config=make_daily_levelup_config(server_id=111, channel_id=777, show_streaks=False),
        guild=guild,
        embed_color=EmbedColor.GOLD.hex_value,
    )
    disabled_fields = {field.name: field.value or "" for field in disabled_streaks_embed.fields}
    assert "Disabled" in disabled_fields["Level-Up Streaks"]

    reset_embed = build_daily_levelup_reset_prompt_embed(
        config=active_cfg,
        guild=guild,
        embed_color=EmbedColor.RED.hex_value,
    )
    assert reset_embed.description is not None
    assert "Core server settings" in reset_embed.description
    assert "Level-Up Streaks" in reset_embed.description
    assert "\u2014" not in reset_embed.description


async def test_channel_and_roles_select_update_view_and_surface_warnings() -> None:
    guild = _make_guild(guild_id=111)
    view = DailyLevelupConfigEditView(
        view_ctx=_make_view_ctx(guild=guild),
        config=None,
    )
    assert "Disabled" in _rendered_texts(view=view)

    # Select channel -> shows incomplete role warning and missing permission warning.
    selected_ch = MagicMock(id=777)
    view.channel_select._values = [selected_ch]
    ch_interaction = _make_interaction(guild=guild, is_done=True)
    updated_ch_cfg = make_daily_levelup_config(server_id=111, channel_id=777)

    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(
            controls_mod,
            "update_daily_levelup_channel",
            new=AsyncMock(
                return_value=DailyLevelupChannelUpdateResult(
                    config=updated_ch_cfg,
                    missing_permissions=("attach_files",),
                )
            ),
        ),
    ):
        await view.channel_select.callback(ch_interaction)

    rendered = _rendered_texts(view=view)
    assert "select at least one allowed role" in rendered
    assert "Attach Files" in rendered
    # Header note should not duplicate the missing-permissions warning rendered by status_warning.
    assert rendered.count("Attach Files") == 1
    ch_interaction.edit_original_response.assert_awaited_once()

    # Select role on an uncached thread -> becomes Active and preserves REST-resolved missing_permissions.
    view.roles_select._values = [_make_role(999, "Mods")]
    role_interaction = _make_interaction(guild=guild, is_done=True)
    active_cfg = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[999])

    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "update_daily_levelup_allowed_roles", new=AsyncMock(return_value=active_cfg)),
    ):
        await view.roles_select.callback(role_interaction)

    after_role = _rendered_texts(view=view)
    assert "Active" in after_role
    assert "<@&999>" in after_role
    assert after_role.count("Attach Files") == 1

    # Clearing roles removes allowed roles without duplicating the incomplete warning.
    view.roles_select._values = []
    clear_roles_ix = _make_interaction(guild=guild, is_done=True)
    cleared_roles_cfg = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[])
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "update_daily_levelup_allowed_roles", new=AsyncMock(return_value=cleared_roles_cfg)),
    ):
        await view.roles_select.callback(clear_roles_ix)

    after_clear_roles = _rendered_texts(view=view)
    assert "Cleared allowed roles." in after_clear_roles
    assert after_clear_roles.count("**Incomplete:** select at least one allowed role") == 1

    # Clearing channel resets missing_permissions and default_values.
    view.channel_select._values = []
    clear_ch_ix = _make_interaction(guild=guild, is_done=True)
    cleared_ch_cfg = make_daily_levelup_config(server_id=111, channel_id=None, allowed_role_ids=[])
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(
            controls_mod,
            "update_daily_levelup_channel",
            new=AsyncMock(return_value=DailyLevelupChannelUpdateResult(config=cleared_ch_cfg, missing_permissions=())),
        ),
    ):
        await view.channel_select.callback(clear_ch_ix)

    assert view.missing_permissions == ()
    assert view.channel_select.default_values == []
    assert "Cleared the daily level-up announcement channel." in _rendered_texts(view=view)


async def test_edit_message_button_and_modal_update_and_clear_message() -> None:
    guild = _make_guild(guild_id=111)
    cfg = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[999], message="Old msg")
    view = DailyLevelupConfigEditView(
        view_ctx=_make_view_ctx(guild=guild),
        config=cfg,
        missing_permissions=("embed_links",),
    )

    btn_interaction = _make_interaction(guild=guild)
    with (
        patch.object(controls_mod, "authorize_admin_server_config", new=AsyncMock(return_value=make_server_config())),
        patch.object(controls_mod, "get_server_daily_levelup_config", new=AsyncMock()) as mock_get_cfg,
    ):
        await view.edit_message_button.callback(btn_interaction)

    # Opening the modal reads from view.config directly without an extra DB round-trip.
    mock_get_cfg.assert_not_awaited()
    btn_interaction.response.send_modal.assert_awaited_once()
    modal = btn_interaction.response.send_modal.await_args.args[0]
    assert modal.message_input.default == "Old msg"

    modal.message_input._value = "New reset greeting!"
    submit_interaction = _make_interaction(guild=guild, is_done=True)
    updated_cfg = make_daily_levelup_config(
        server_id=111,
        channel_id=777,
        allowed_role_ids=[999],
        message="New reset greeting!",
    )
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "update_daily_levelup_message", new=AsyncMock(return_value=updated_cfg)),
    ):
        await modal.on_submit(submit_interaction)

    assert "New reset greeting!" in _rendered_texts(view=view)
    assert "Embed Links" in _rendered_texts(view=view)
    submit_interaction.edit_original_response.assert_awaited_once()

    # Submitting blank clears the custom message back to the default display.
    modal.message_input._value = ""
    clear_interaction = _make_interaction(guild=guild, is_done=True)
    cleared_cfg = make_daily_levelup_config(
        server_id=111,
        channel_id=777,
        allowed_role_ids=[999],
        message=None,
    )
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "update_daily_levelup_message", new=AsyncMock(return_value=cleared_cfg)),
    ):
        await modal.on_submit(clear_interaction)

    cleared_text = _rendered_texts(view=view)
    assert "Cleared custom message (using default)." in cleared_text
    assert DEFAULT_DAILY_LEVELUP_MESSAGE in cleared_text


async def test_preview_button_renders_ephemeral_pages_without_recording() -> None:
    guild = _make_guild(guild_id=111)
    cfg = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[999])
    view = DailyLevelupConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=cfg)

    page_1 = RenderedLevelupPage(embed=discord.Embed(title="Happy Daily Reset!"), file=MagicMock(spec=discord.File))
    page_2 = RenderedLevelupPage(embed=discord.Embed(color=0x33AAFF), file=MagicMock(spec=discord.File))
    preview = DailyLevelupPreview(
        server_id=111,
        utc_day=date(2026, 12, 16),
        is_sample=False,
        rows=(
            DailyLevelUpRow(
                user_id=222,
                display_name="Player",
                char_name="Hero",
                old_level=50,
                new_level=51,
                avatar_urls=(),
            ),
        ),
        pages=(page_1, page_2),
    )

    interaction = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(
            controls_mod,
            "defer_and_authorize_admin_server_config",
            new=AsyncMock(return_value=make_server_config()),
        ),
        patch.object(controls_mod, "preview_daily_levelup_config", new=AsyncMock(return_value=preview)),
    ):
        await view.preview_button.callback(interaction)

    # 2 pages fit inside one stacked ephemeral response with zero followups.
    interaction.edit_original_response.assert_awaited_once()
    edit_kwargs = interaction.edit_original_response.await_args.kwargs
    assert "today's live data" in edit_kwargs["content"]
    assert edit_kwargs["embeds"] == [page_1.embed, page_2.embed]
    assert edit_kwargs["attachments"] == [page_1.file, page_2.file]
    interaction.followup.send.assert_not_awaited()

    # 11 pages send 10 stacked in edit_original_response and the remaining 1 in followup.send.
    eleven_pages = tuple(
        RenderedLevelupPage(embed=discord.Embed(title=f"Page {idx + 1}"), file=MagicMock(spec=discord.File))
        for idx in range(11)
    )
    large_preview = DailyLevelupPreview(
        server_id=111,
        utc_day=date(2026, 12, 16),
        is_sample=False,
        rows=preview.rows,
        pages=eleven_pages,
    )
    large_interaction = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(
            controls_mod,
            "defer_and_authorize_admin_server_config",
            new=AsyncMock(return_value=make_server_config()),
        ),
        patch.object(controls_mod, "preview_daily_levelup_config", new=AsyncMock(return_value=large_preview)),
    ):
        await view.preview_button.callback(large_interaction)

    large_edit_kwargs = large_interaction.edit_original_response.await_args.kwargs
    assert len(large_edit_kwargs["embeds"]) == 10
    assert len(large_edit_kwargs["attachments"]) == 10
    large_interaction.followup.send.assert_awaited_once()
    followup_kwargs = large_interaction.followup.send.await_args.kwargs
    assert followup_kwargs["embeds"] == [eleven_pages[10].embed]
    assert followup_kwargs["files"] == [eleven_pages[10].file]
    assert followup_kwargs["ephemeral"] is True
    assert isinstance(followup_kwargs["allowed_mentions"], discord.AllowedMentions)
    assert not followup_kwargs["allowed_mentions"].everyone
    assert not followup_kwargs["allowed_mentions"].users
    assert not followup_kwargs["allowed_mentions"].roles

    sample_preview = DailyLevelupPreview(
        server_id=111,
        utc_day=date(2026, 12, 16),
        is_sample=True,
        rows=preview.rows,
        pages=(page_1,),
    )
    sample_interaction = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(
            controls_mod,
            "defer_and_authorize_admin_server_config",
            new=AsyncMock(return_value=make_server_config()),
        ),
        patch.object(controls_mod, "preview_daily_levelup_config", new=AsyncMock(return_value=sample_preview)),
    ):
        await view.preview_button.callback(sample_interaction)

    assert "sample rows" in sample_interaction.edit_original_response.await_args.kwargs["content"]


async def test_reset_button_confirm_done_and_timeout_flows() -> None:
    guild = _make_guild(guild_id=111)
    cfg = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[999])
    view = DailyLevelupConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=cfg)

    reset_interaction = _make_interaction(guild=guild, is_done=True)
    reset_interaction.message.edit = AsyncMock()
    server_cfg = make_server_config(server_id=111, embed_color=EmbedColor.BLURPLE)
    with (
        patch.object(
            controls_mod,
            "defer_and_authorize_admin_server_config",
            new=AsyncMock(return_value=server_cfg),
        ),
        patch.object(controls_mod, "get_server_daily_levelup_config", new=AsyncMock(return_value=cfg)),
    ):
        await view.reset_button.callback(reset_interaction)

    assert view.message is reset_interaction.message
    reset_interaction.edit_original_response.assert_awaited_once()
    confirm_view = reset_interaction.edit_original_response.await_args.kwargs["view"]
    assert isinstance(confirm_view, DailyLevelupResetConfirmView)

    confirm_interaction = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(reset_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(reset_mod, "reset_daily_levelup_config", new=AsyncMock(return_value=cfg)) as mock_reset,
    ):
        await confirm_view.confirm_button.callback(confirm_interaction)

    mock_reset.assert_awaited_once()
    assert view.config is None
    assert "Disabled" in _rendered_texts(view=view)
    reset_interaction.message.edit.assert_awaited_once()

    done_interaction = _make_interaction(guild=guild)
    with patch.object(controls_mod, "authorize_caller_interaction", new=AsyncMock(return_value=True)):
        await view.done_button.callback(done_interaction)

    assert view.is_finished() is True
    assert view.channel_select.disabled is True
    assert view.done_button.disabled is True
    done_interaction.response.edit_message.assert_awaited_once()

    timeout_view = DailyLevelupConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=cfg)
    timeout_view.message = MagicMock(spec=discord.Message)
    timeout_view.message.edit = AsyncMock()
    await timeout_view.on_timeout()
    assert timeout_view.preview_button.disabled is True
    assert "Timed Out" in _rendered_texts(view=timeout_view)
    timeout_view.message.edit.assert_awaited_once()


async def test_daily_levelup_controls_and_reset_error_cancel_and_timeout_paths() -> None:
    guild = _make_guild(guild_id=111)
    cfg = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[999])
    view = DailyLevelupConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=cfg)

    notice_mock = AsyncMock()
    deferred_notice_mock = AsyncMock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "update_daily_levelup_channel",
            new=AsyncMock(side_effect=ServerConfigError.daily_levelup_channel_invalid(channel_id="123")),
        ),
    ):
        await view.channel_select.callback(_make_interaction(guild=guild, is_done=True))
    assert "text channel" in _awaited_message(notice_mock)

    notice_mock.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "update_daily_levelup_channel",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
    ):
        await view.channel_select.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(notice_mock) == GENERIC_ERROR

    notice_mock.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "update_daily_levelup_allowed_roles",
            new=AsyncMock(side_effect=ServerConfigError.daily_levelup_too_many_roles(max_roles=25)),
        ),
    ):
        await view.roles_select.callback(_make_interaction(guild=guild, is_done=True))
    assert "at most 25" in _awaited_message(notice_mock)

    notice_mock.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "update_daily_levelup_allowed_roles",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await view.roles_select.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(notice_mock) == DAILY_LEVELUP_SAVE_ERROR

    modal = controls_mod.EditDailyLevelupMessageModal(editor_view=view, current_message="Old")
    modal.message_input._value = "x" * 600
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice_mock),
        patch.object(
            controls_mod,
            "update_daily_levelup_message",
            new=AsyncMock(side_effect=ServerConfigError.daily_levelup_message_too_long(max_length=500)),
        ),
    ):
        await modal.on_submit(_make_interaction(guild=guild, is_done=True))
    assert "at most 500" in _awaited_message(deferred_notice_mock)

    deferred_notice_mock.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice_mock),
        patch.object(
            controls_mod,
            "update_daily_levelup_message",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
    ):
        await modal.on_submit(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(deferred_notice_mock) == GENERIC_ERROR

    deferred_notice_mock.reset_mock()
    with (
        patch.object(
            controls_mod,
            "defer_and_authorize_admin_server_config",
            new=AsyncMock(return_value=make_server_config()),
        ),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice_mock),
        patch.object(controls_mod, "preview_daily_levelup_config", new=AsyncMock(return_value=None)),
    ):
        await view.preview_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(deferred_notice_mock) == DAILY_LEVELUP_PREVIEW_ERROR

    deferred_notice_mock.reset_mock()
    with (
        patch.object(
            controls_mod,
            "defer_and_authorize_admin_server_config",
            new=AsyncMock(return_value=make_server_config()),
        ),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice_mock),
        patch.object(
            controls_mod,
            "preview_daily_levelup_config",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
    ):
        await view.preview_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(deferred_notice_mock) == GENERIC_ERROR

    deferred_notice_mock.reset_mock()
    with (
        patch.object(
            controls_mod,
            "defer_and_authorize_admin_server_config",
            new=AsyncMock(return_value=make_server_config()),
        ),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice_mock),
        patch.object(
            controls_mod,
            "get_server_daily_levelup_config",
            new=AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
        ),
    ):
        await view.reset_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(deferred_notice_mock) == GENERIC_ERROR

    deferred_notice_mock.reset_mock()
    with (
        patch.object(
            controls_mod,
            "defer_and_authorize_admin_server_config",
            new=AsyncMock(return_value=make_server_config()),
        ),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice_mock),
        patch.object(
            controls_mod,
            "get_server_daily_levelup_config",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await view.reset_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(deferred_notice_mock) == SERVER_CONFIG_LOAD_ERROR

    # DailyLevelupResetConfirmView: DB error, cancel (unauthorized + authorized), and timeout.
    confirm_view = DailyLevelupResetConfirmView(view_ctx=_make_view_ctx(guild=guild))
    notice_mock.reset_mock()
    with (
        patch.object(reset_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(reset_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            reset_mod,
            "reset_daily_levelup_config",
            new=AsyncMock(side_effect=OperationalError("DELETE", {}, Exception("down"))),
        ),
    ):
        await confirm_view.confirm_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(notice_mock) == GENERIC_ERROR
    assert not confirm_view.is_finished()

    denied_cancel = _make_interaction(guild=guild)
    with patch.object(reset_mod, "authorize_caller_interaction", new=AsyncMock(return_value=False)):
        await confirm_view.cancel_button.callback(denied_cancel)
    denied_cancel.response.edit_message.assert_not_awaited()
    assert not confirm_view.is_finished()

    accepted_cancel = _make_interaction(guild=guild)
    with patch.object(reset_mod, "authorize_caller_interaction", new=AsyncMock(return_value=True)):
        await confirm_view.cancel_button.callback(accepted_cancel)
    assert confirm_view.is_finished() is True
    assert accepted_cancel.response.edit_message.await_args.kwargs["embed"].title == "Reset Cancelled"

    timeout_confirm = DailyLevelupResetConfirmView(view_ctx=_make_view_ctx(guild=guild))
    await timeout_confirm.on_timeout()
    assert timeout_confirm.confirm_button.disabled is True

    timeout_confirm_msg = DailyLevelupResetConfirmView(view_ctx=_make_view_ctx(guild=guild))
    timeout_confirm_msg.message = MagicMock(spec=discord.Message)
    timeout_confirm_msg.message.edit = AsyncMock()
    await timeout_confirm_msg.on_timeout()
    assert timeout_confirm_msg.message.edit.await_args.kwargs["embed"].title == "Reset Timed Out"

    not_found = discord.NotFound(response=MagicMock(status=404, reason="Not Found"), message="gone")
    timeout_confirm_msg.message.edit = AsyncMock(side_effect=not_found)
    await timeout_confirm_msg.on_timeout()


async def test_toggle_streaks_button_updates_config_label_errors_and_disable_all() -> None:
    guild = _make_guild(guild_id=111)
    view = DailyLevelupConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=None)
    assert view.toggle_streaks_button.label == "Disable Streaks"
    assert "Enabled" in _rendered_texts(view=view)

    # Toggle off from default enabled state.
    disable_ix = _make_interaction(guild=guild, is_done=True)
    disabled_cfg = make_daily_levelup_config(server_id=111, show_streaks=False)
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(
            controls_mod,
            "update_daily_levelup_show_streaks",
            new=AsyncMock(return_value=disabled_cfg),
        ) as mock_update,
    ):
        await view.toggle_streaks_button.callback(disable_ix)

    assert mock_update.await_args is not None
    assert mock_update.await_args.kwargs["show_streaks"] is False
    assert view.toggle_streaks_button.label == "Enable Streaks"
    assert "Disabled level-up streaks on daily announcements." in _rendered_texts(view=view)
    disable_ix.edit_original_response.assert_awaited_once()

    # Toggle back on from disabled state.
    enable_ix = _make_interaction(guild=guild, is_done=True)
    enabled_cfg = make_daily_levelup_config(server_id=111, show_streaks=True)
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(
            controls_mod,
            "update_daily_levelup_show_streaks",
            new=AsyncMock(return_value=enabled_cfg),
        ) as mock_enable,
    ):
        await view.toggle_streaks_button.callback(enable_ix)

    assert mock_enable.await_args is not None
    assert mock_enable.await_args.kwargs["show_streaks"] is True
    assert view.toggle_streaks_button.label == "Disable Streaks"
    assert "Enabled level-up streaks on daily announcements." in _rendered_texts(view=view)

    # Failure surfaces fallback notice without altering button state.
    notice_mock = AsyncMock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "update_daily_levelup_show_streaks",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await view.toggle_streaks_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(notice_mock) == DAILY_LEVELUP_SAVE_ERROR

    # Reset restores default enabled state, and disable_all disables the toggle button.
    view.sync_from_config(config=disabled_cfg, guild=guild)
    assert view.toggle_streaks_button.label == "Enable Streaks"
    view.sync_from_config(config=None, guild=guild)
    assert view.toggle_streaks_button.label == "Disable Streaks"
    view.disable_all()
    assert view.toggle_streaks_button.disabled is True
