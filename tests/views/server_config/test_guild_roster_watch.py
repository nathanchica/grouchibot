from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from sqlalchemy.exc import OperationalError

from domain.classicrank.constants import CLASSICRANK_SITE_URL
from domain.classicrank.errors import ClassicRankErrorCode
from domain.classicrank.models import ClassicRankGuild, ClassicRankGuildRosterMember
from domain.guild_roster_watch.constants import GUILD_ROSTER_WATCH_MAX_GUILDS
from domain.guild_roster_watch.models import (
    FoundWatchedGuildRegistration,
    NotFoundWatchedGuildRegistration,
    UnavailableWatchedGuildRegistration,
)
from domain.server_config.constants import EmbedColor
from domain.server_config.errors import ServerConfigError
from services.server_config.guild_roster_watch import (
    GuildRosterWatchChannelUpdateResult,
    RegisterWatchedGuildResult,
    RemoveWatchedGuildResult,
)
from tests.factories import make_guild_roster_watch_config, make_server_config, make_watched_guild
from utils.constants import GENERIC_ERROR, SERVER_CONFIG_LOAD_ERROR
from views.context import ViewContext
from views.server_config import guild_roster_watch_controls as controls_mod
from views.server_config import reset as reset_mod
from views.server_config.guild_roster_watch_controls import (
    GuildRegisterConfirmView,
    RegisterWatchedGuildModal,
)
from views.server_config.guild_roster_watch_editor import GuildRosterWatchConfigEditView
from views.server_config.guild_roster_watch_formatting import (
    GUILD_ROSTER_WATCH_LOOKUP_ERROR,
    GUILD_ROSTER_WATCH_SAVE_ERROR,
    build_guild_register_confirm_embed,
    build_guild_register_confirmed_embed,
    build_guild_roster_watch_config_embed,
    build_guild_roster_watch_reset_prompt_embed,
    format_guild_roster_watch_compact_status,
    format_guild_roster_watch_status_display,
    format_guild_roster_watch_status_warning,
    format_watched_guild_not_found_message,
    format_watched_guild_unavailable_message,
)
from views.server_config.reset import GuildRosterWatchResetConfirmView

_FETCHED_AT = datetime(2026, 12, 24, 15, 30, tzinfo=UTC)


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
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


def _make_cr_guild(
    *,
    name: str = "ChaneI",
    display_name: str | None = None,
    guild_masters: tuple[str, ...] = ("LeaderA",),
    members: int = 42,
    url: str | None = "https://classicrank.com/guilds/windia/ChaneI",
    emblem_image_url: str | None = "https://classicrank.com/emblems/1.png",
    roster: tuple[ClassicRankGuildRosterMember, ...] = (),
) -> ClassicRankGuild:
    return ClassicRankGuild(
        world="windia",
        name=name,
        display_name=display_name,
        guild_masters=guild_masters,
        members=members,
        url=url,
        emblem_image_url=emblem_image_url,
        roster=roster,
    )


def _awaited_message(mock: AsyncMock) -> str:
    assert mock.await_args is not None
    msg = mock.await_args.kwargs["message"]
    assert isinstance(msg, str)
    return msg


def _rendered_texts(*, view: GuildRosterWatchConfigEditView) -> str:
    parts: list[str] = []
    for child in view.container.children:
        if isinstance(child, discord.ui.TextDisplay):
            parts.append(child.content)
        elif isinstance(child, discord.ui.Section):
            for item in child.children:
                if isinstance(item, discord.ui.TextDisplay):
                    parts.append(item.content)
    return "\n".join(parts)


def test_guild_roster_watch_formatting_helpers_and_embeds() -> None:
    assert format_guild_roster_watch_compact_status(config=None, enabled=False) == "Currently disabled."
    assert "Disabled." in format_guild_roster_watch_compact_status(config=None, enabled=True)

    missing_guilds_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777)
    assert "Incomplete (<#777>, no registered guilds)" in format_guild_roster_watch_compact_status(
        config=missing_guilds_cfg
    )
    warning = format_guild_roster_watch_status_warning(
        config=missing_guilds_cfg,
        missing_permissions=("view_channel", "send_messages_in_threads", "embed_links"),
    )
    assert warning is not None
    assert "register at least one Windia guild" in warning
    assert "View Channel, Send Messages in Threads, Embed Links" in warning
    assert "\u2014" not in warning

    missing_channel_cfg = make_guild_roster_watch_config(server_id=111, guild_names=("ChaneI",))
    assert "Incomplete (no channel, 1 guild)" in format_guild_roster_watch_compact_status(config=missing_channel_cfg)
    assert "select an announcement channel" in (
        format_guild_roster_watch_status_warning(config=missing_channel_cfg) or ""
    )

    active_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=("ChaneI", "*Stars*"))
    assert "Active (<#777>, 2 guilds)" in format_guild_roster_watch_compact_status(config=active_cfg)
    assert "Active" in format_guild_roster_watch_status_display(config=active_cfg)
    assert "Incomplete" in format_guild_roster_watch_status_display(config=missing_guilds_cfg)
    assert "Incomplete" in format_guild_roster_watch_status_display(config=missing_channel_cfg)
    assert "Disabled" in format_guild_roster_watch_status_display(config=None)

    summary_embed = build_guild_roster_watch_config_embed(
        config=active_cfg,
        embed_color=EmbedColor.GOLD.hex_value,
        missing_permissions=("embed_links",),
    )
    fields = {field.name: field.value or "" for field in summary_embed.fields}
    assert "Active" in fields["Status"]
    assert fields["Announcement Channel"] == "<#777>"
    assert "1. ChaneI" in fields["Registered Guilds (2/10)"]
    assert r"2. \*Stars\*" in fields["Registered Guilds (2/10)"]
    assert "Embed Links" in fields["Channel Permissions Warning"]

    reset_embed = build_guild_roster_watch_reset_prompt_embed(
        config=active_cfg,
        embed_color=EmbedColor.RED.hex_value,
    )
    assert reset_embed.description is not None
    assert "Core server settings and Daily Level-Up settings are not affected." in reset_embed.description
    assert r"ChaneI, \*Stars\*" in reset_embed.description
    assert "\u2014" not in reset_embed.description

    # Not-found message caps close matches at 5 and handles empty matches cleanly.
    not_found_empty = format_watched_guild_not_found_message(
        result=NotFoundWatchedGuildRegistration(query_name="Ghost", close_matches=())
    )
    assert "Check the exact in-game spelling" in not_found_empty

    not_found_many = format_watched_guild_not_found_message(
        result=NotFoundWatchedGuildRegistration(
            query_name="Chan`el",
            close_matches=("One", "Two", "Three", "Four", "Five", "Six"),
        )
    )
    assert "Chan'el" in not_found_many
    assert "`Five`" in not_found_many
    assert "`Six`" not in not_found_many

    assert "authentication" in format_watched_guild_unavailable_message(
        result=UnavailableWatchedGuildRegistration(query_name="X", error_code=ClassicRankErrorCode.AUTH_FAILED)
    )
    assert "rate-limiting" in format_watched_guild_unavailable_message(
        result=UnavailableWatchedGuildRegistration(query_name="X", error_code=ClassicRankErrorCode.RATE_LIMITED)
    )
    assert (
        format_watched_guild_unavailable_message(
            result=UnavailableWatchedGuildRegistration(
                query_name="X",
                error_code=ClassicRankErrorCode.UPSTREAM_UNAVAILABLE,
            )
        )
        == GUILD_ROSTER_WATCH_LOOKUP_ERROR
    )

    # Confirm embed displays banner display_name only when different, falls back to roster GMs & encoded URL.
    confirm_diff = build_guild_register_confirm_embed(
        guild=_make_cr_guild(
            name="ChaneI",
            display_name="Chanel*",
            guild_masters=(),
            url=None,
            emblem_image_url="https://classicrank.com/emblem.png",
            roster=(ClassicRankGuildRosterMember(name="RosterGM", guild_master=True),),
        ),
        fetched_at=_FETCHED_AT,
        embed_color=EmbedColor.TEAL.hex_value,
    )
    assert confirm_diff.description is not None
    assert r"**Display Name:** Chanel\*" in confirm_diff.description
    assert f"{CLASSICRANK_SITE_URL}/guilds/windia/ChaneI" in confirm_diff.description
    assert f"[ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-24 15:30 UTC)" in confirm_diff.description
    assert confirm_diff.thumbnail.url == "https://classicrank.com/emblem.png"
    confirm_fields = {f.name: f.value for f in confirm_diff.fields}
    assert confirm_fields["Guild Master(s)"] == "RosterGM"
    assert confirm_fields["Members"] == "42"

    confirm_same = build_guild_register_confirm_embed(
        guild=_make_cr_guild(name="ChaneI", display_name="ChaneI", guild_masters=(), roster=()),
        fetched_at=_FETCHED_AT,
        embed_color=EmbedColor.TEAL.hex_value,
    )
    assert confirm_same.description is not None
    assert "Display Name:" not in confirm_same.description
    assert {f.name: f.value for f in confirm_same.fields}["Guild Master(s)"] == "Unknown"

    confirmed = build_guild_register_confirmed_embed(
        guild=_make_cr_guild(name="ChaneI"),
        fetched_at=_FETCHED_AT,
        embed_color=EmbedColor.GREEN.hex_value,
    )
    assert confirmed.title == "Registered Guild: ChaneI"
    assert confirmed.description is not None
    assert "as the baseline." in confirmed.description
    assert f"[ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-24 15:30 UTC)" in confirmed.description
    assert "\u2014" not in confirmed.description


def test_editor_respects_discord_40_component_limit_at_max_guilds() -> None:
    guild = _make_guild(guild_id=111)
    guild_names = tuple(f"Guild{i}" for i in range(1, GUILD_ROSTER_WATCH_MAX_GUILDS + 1))
    full_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=guild_names)

    view = GuildRosterWatchConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=full_cfg)

    assert view.total_children_count <= 40
    assert view.register_button.disabled is True
    assert len(view.remove_buttons) == GUILD_ROSTER_WATCH_MAX_GUILDS
    assert all(btn.label == "Remove" and not btn.disabled for btn in view.remove_buttons)
    rendered = _rendered_texts(view=view)
    assert "Registered Guilds (10/10)" in rendered
    assert "10. Guild10" in rendered


async def test_channel_select_updates_clears_preserves_uncached_warnings_and_handles_errors() -> None:
    guild = _make_guild(guild_id=111)
    view = GuildRosterWatchConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=None)
    assert "Disabled" in _rendered_texts(view=view)

    # Select channel -> shows incomplete guild warning and missing permission warning.
    selected_ch = MagicMock(id=777)
    view.channel_select._values = [selected_ch]
    updated_ch_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777)
    ch_ix = _make_interaction(guild=guild, is_done=True)

    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(
            controls_mod,
            "update_guild_roster_watch_channel",
            new=AsyncMock(
                return_value=GuildRosterWatchChannelUpdateResult(
                    config=updated_ch_cfg,
                    missing_permissions=("embed_links",),
                )
            ),
        ),
    ):
        await view.channel_select.callback(ch_ix)

    rendered = _rendered_texts(view=view)
    assert "register at least one Windia guild" in rendered
    assert "Embed Links" in rendered
    ch_ix.edit_original_response.assert_awaited_once()

    # Syncing unchanged uncached thread preserves REST-resolved missing_permissions.
    view.sync_from_config(config=updated_ch_cfg, guild=guild, note="refreshed")
    assert view.missing_permissions == ("embed_links",)

    # Clearing channel resets missing_permissions and default_values.
    view.channel_select._values = []
    cleared_cfg = make_guild_roster_watch_config(server_id=111, channel_id=None)
    clear_ix = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(
            controls_mod,
            "update_guild_roster_watch_channel",
            new=AsyncMock(return_value=GuildRosterWatchChannelUpdateResult(config=cleared_cfg, missing_permissions=())),
        ),
    ):
        await view.channel_select.callback(clear_ix)

    assert view.missing_permissions == ()
    assert view.channel_select.default_values == []
    assert "Cleared the guild roster watch announcement channel." in _rendered_texts(view=view)

    # Error handling for ServerConfigError, OperationalError, and unexpected errors.
    notice_mock = AsyncMock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "update_guild_roster_watch_channel",
            new=AsyncMock(side_effect=ServerConfigError.guild_roster_watch_channel_invalid(channel_id="123")),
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
            "update_guild_roster_watch_channel",
            new=AsyncMock(side_effect=OperationalError("UPDATE", {}, Exception("down"))),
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
            "update_guild_roster_watch_channel",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await view.channel_select.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(notice_mock) == GUILD_ROSTER_WATCH_SAVE_ERROR


async def test_remove_button_immediately_removes_and_reenables_register_button() -> None:
    guild = _make_guild(guild_id=111)
    guild_names = tuple(f"Guild{i}" for i in range(1, GUILD_ROSTER_WATCH_MAX_GUILDS + 1))
    full_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=guild_names)
    view = GuildRosterWatchConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=full_cfg)
    assert view.register_button.disabled is True

    remaining_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=guild_names[1:])
    removed_row = make_watched_guild(server_id=111, guild_name="Guild1")
    remove_ix = _make_interaction(guild=guild, is_done=True)

    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(
            controls_mod,
            "remove_watched_guild",
            new=AsyncMock(return_value=RemoveWatchedGuildResult(config=remaining_cfg, removed_guild=removed_row)),
        ),
    ):
        await view.remove_buttons[0].callback(remove_ix)

    assert view.register_button.disabled is False
    assert "Removed **Guild1** from watched guilds." in _rendered_texts(view=view)
    assert "Registered Guilds (9/10)" in _rendered_texts(view=view)
    remove_ix.edit_original_response.assert_awaited_once()

    # Already-removed guild reports cleanly without failing.
    already_ix = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(
            controls_mod,
            "remove_watched_guild",
            new=AsyncMock(return_value=RemoveWatchedGuildResult(config=remaining_cfg, removed_guild=None)),
        ),
    ):
        await view.remove_buttons[0].callback(already_ix)
    assert "was already removed." in _rendered_texts(view=view)

    # Error handling for ServerConfigError and DB failure.
    notice_mock = AsyncMock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "remove_watched_guild",
            new=AsyncMock(side_effect=OperationalError("DELETE", {}, Exception("down"))),
        ),
    ):
        await view.remove_buttons[0].callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(notice_mock) == GENERIC_ERROR


async def test_register_guild_two_step_flow_and_error_paths() -> None:
    guild = _make_guild(guild_id=111)
    view = GuildRosterWatchConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=None)
    server_cfg = make_server_config(server_id=111, embed_color=EmbedColor.BLURPLE)

    # Disabled API key gate blocks modal opening.
    notice_mock = AsyncMock()
    btn_ix_disabled = _make_interaction(guild=guild)
    with (
        patch.object(controls_mod, "authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "is_guild_roster_watch_enabled", return_value=False),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
    ):
        await view.register_button.callback(btn_ix_disabled)
    assert _awaited_message(notice_mock) == "This feature is currently disabled."
    btn_ix_disabled.response.send_modal.assert_not_awaited()

    # Clicking Register Guild when enabled opens modal without deferring first.
    btn_ix = _make_interaction(guild=guild)
    view.message = None
    with (
        patch.object(controls_mod, "authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "is_guild_roster_watch_enabled", return_value=True),
    ):
        await view.register_button.callback(btn_ix)

    btn_ix.response.defer.assert_not_awaited()
    btn_ix.response.send_modal.assert_awaited_once()
    modal = btn_ix.response.send_modal.await_args.args[0]
    assert isinstance(modal, RegisterWatchedGuildModal)
    assert view.message is btn_ix.message

    # Modal submit: Found -> spawns GuildRegisterConfirmView with attribution.
    cr_guild = _make_cr_guild(name="ChaneI")
    modal.guild_name_input._value = "ChaneI"
    found_ix = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(
            controls_mod,
            "prepare_register_watched_guild",
            new=AsyncMock(return_value=FoundWatchedGuildRegistration(guild=cr_guild, fetched_at=_FETCHED_AT)),
        ),
    ):
        await modal.on_submit(found_ix)

    found_ix.edit_original_response.assert_awaited_once()
    confirm_view = found_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(confirm_view, GuildRegisterConfirmView)
    assert confirm_view.target_guild == cr_guild
    assert confirm_view.guild is guild

    # Confirming registration persists guild, updates confirm card, and refreshes editor panel.
    registered_cfg = make_guild_roster_watch_config(server_id=111, channel_id=None, guild_names=("ChaneI",))
    reg_result = RegisterWatchedGuildResult(
        config=registered_cfg,
        registered_guild=registered_cfg.guilds[0],
    )
    btn_ix.message.edit = AsyncMock()
    confirm_ix = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "confirm_register_watched_guild", new=AsyncMock(return_value=reg_result)),
    ):
        await confirm_view.register_button.callback(confirm_ix)

    assert confirm_view.is_finished() is True
    assert confirm_view.register_button.disabled is True
    assert confirm_view.cancel_button.disabled is True
    assert confirm_ix.edit_original_response.await_args.kwargs["embed"].title == "Registered Guild: ChaneI"
    btn_ix.message.edit.assert_awaited_once()
    assert "Registered **ChaneI**" in _rendered_texts(view=view)

    # Confirm callback skips editor refresh if the main editor already closed or timed out.
    btn_ix.message.edit.reset_mock()
    view.stop()
    await view.handle_guild_registered(reg_result)
    btn_ix.message.edit.assert_not_awaited()

    # Modal submit: NotFound, Unavailable, ServerConfigError, and unexpected errors.
    deferred_notice = AsyncMock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice),
        patch.object(
            controls_mod,
            "prepare_register_watched_guild",
            new=AsyncMock(
                return_value=NotFoundWatchedGuildRegistration(query_name="Chanel", close_matches=("ChaneI",))
            ),
        ),
    ):
        await modal.on_submit(_make_interaction(guild=guild, is_done=True))
    assert "ChaneI" in _awaited_message(deferred_notice)

    deferred_notice.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice),
        patch.object(
            controls_mod,
            "prepare_register_watched_guild",
            new=AsyncMock(
                return_value=UnavailableWatchedGuildRegistration(
                    query_name="ChaneI",
                    error_code=ClassicRankErrorCode.RATE_LIMITED,
                )
            ),
        ),
    ):
        await modal.on_submit(_make_interaction(guild=guild, is_done=True))
    assert "rate-limiting" in _awaited_message(deferred_notice)

    deferred_notice.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice),
        patch.object(
            controls_mod,
            "prepare_register_watched_guild",
            new=AsyncMock(side_effect=ServerConfigError.guild_roster_watch_too_many_guilds(max_guilds=10)),
        ),
    ):
        await modal.on_submit(_make_interaction(guild=guild, is_done=True))
    assert "at most 10 guilds" in _awaited_message(deferred_notice)

    deferred_notice.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice),
        patch.object(
            controls_mod,
            "prepare_register_watched_guild",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await modal.on_submit(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(deferred_notice) == GUILD_ROSTER_WATCH_LOOKUP_ERROR

    # Confirm view cancel, timeout, and DB error paths.
    cancel_view = GuildRegisterConfirmView(
        view_ctx=_make_view_ctx(guild=guild),
        target_guild=cr_guild,
        fetched_at=_FETCHED_AT,
    )
    notice_mock.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "confirm_register_watched_guild",
            new=AsyncMock(side_effect=OperationalError("INSERT", {}, Exception("down"))),
        ),
    ):
        await cancel_view.register_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(notice_mock) == GENERIC_ERROR
    assert not cancel_view.is_finished()

    cancel_ix = _make_interaction(guild=guild)
    with patch.object(controls_mod, "authorize_caller_interaction", new=AsyncMock(return_value=True)):
        await cancel_view.cancel_button.callback(cancel_ix)
    assert cancel_view.is_finished() is True
    assert cancel_ix.response.edit_message.await_args.kwargs["embed"].title == "Registration Cancelled"

    timeout_view = GuildRegisterConfirmView(
        view_ctx=_make_view_ctx(guild=guild),
        target_guild=cr_guild,
        fetched_at=_FETCHED_AT,
    )
    timeout_view.message = MagicMock(spec=discord.Message)
    timeout_view.message.edit = AsyncMock()
    await timeout_view.on_timeout()
    assert timeout_view.register_button.disabled is True
    assert timeout_view.message.edit.await_args.kwargs["embed"].title == "Registration Timed Out"


async def test_reset_done_and_timeout_flows_keep_all_controls_disabled() -> None:
    guild = _make_guild(guild_id=111)
    cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=("ChaneI",))
    view = GuildRosterWatchConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=cfg)
    server_cfg = make_server_config(server_id=111, embed_color=EmbedColor.BLURPLE)

    # Reset button -> disabled gate and load error paths.
    deferred_notice = AsyncMock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "is_guild_roster_watch_enabled", return_value=False),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice),
    ):
        await view.reset_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(deferred_notice) == "This feature is currently disabled."

    deferred_notice.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "is_guild_roster_watch_enabled", return_value=True),
        patch.object(controls_mod, "send_deferred_ephemeral_notice", new=deferred_notice),
        patch.object(
            controls_mod,
            "get_server_guild_roster_watch_config",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await view.reset_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(deferred_notice) == SERVER_CONFIG_LOAD_ERROR

    # Reset button -> GuildRosterWatchResetConfirmView confirm refreshes main editor.
    reset_ix = _make_interaction(guild=guild, is_done=True)
    reset_ix.message.edit = AsyncMock()
    view.message = None
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "is_guild_roster_watch_enabled", return_value=True),
        patch.object(controls_mod, "get_server_guild_roster_watch_config", new=AsyncMock(return_value=cfg)),
    ):
        await view.reset_button.callback(reset_ix)

    confirm_view = reset_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(confirm_view, GuildRosterWatchResetConfirmView)

    confirm_ix = _make_interaction(guild=guild, is_done=True)
    with (
        patch.object(reset_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(reset_mod, "reset_guild_roster_watch_config", new=AsyncMock(return_value=cfg)) as mock_reset,
    ):
        await confirm_view.confirm_button.callback(confirm_ix)

    mock_reset.assert_awaited_once()
    assert view.config is None
    assert "Disabled" in _rendered_texts(view=view)
    reset_ix.message.edit.assert_awaited_once()

    # Done button disables every control including rebuilt per-row Remove buttons.
    done_view = GuildRosterWatchConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=cfg)
    done_ix = _make_interaction(guild=guild)
    with patch.object(controls_mod, "authorize_caller_interaction", new=AsyncMock(return_value=True)):
        await done_view.done_button.callback(done_ix)

    assert done_view.is_finished() is True
    assert done_view.channel_select.disabled is True
    assert done_view.register_button.disabled is True
    assert done_view.reset_button.disabled is True
    assert done_view.done_button.disabled is True
    assert all(btn.disabled for btn in done_view.remove_buttons)
    assert "Closed" in _rendered_texts(view=done_view)

    # Timeout also keeps every control including per-row Remove buttons disabled after re-render.
    timeout_view = GuildRosterWatchConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=cfg)
    timeout_view.message = MagicMock(spec=discord.Message)
    timeout_view.message.edit = AsyncMock()
    await timeout_view.on_timeout()
    assert timeout_view.channel_select.disabled is True
    assert timeout_view.register_button.disabled is True
    assert timeout_view.reset_button.disabled is True
    assert timeout_view.done_button.disabled is True
    assert all(btn.disabled for btn in timeout_view.remove_buttons)
    assert "Timed Out" in _rendered_texts(view=timeout_view)
    timeout_view.message.edit.assert_awaited_once()


async def test_confirm_embed_bounds_gm_field_and_encodes_url_parens() -> None:
    many_gms = tuple(f"GuildMasterName{i:03d}" for i in range(100))
    embed = build_guild_register_confirm_embed(
        guild=_make_cr_guild(
            name="ChaneI",
            guild_masters=many_gms,
            url="https://classicrank.com/guilds/windia/Foo(Bar)",
        ),
        fetched_at=_FETCHED_AT,
        embed_color=EmbedColor.TEAL.hex_value,
    )
    assert embed.description is not None
    assert "https://classicrank.com/guilds/windia/Foo%28Bar%29" in embed.description
    gm_value = {f.name: f.value for f in embed.fields}["Guild Master(s)"]
    assert gm_value is not None
    assert len(gm_value) <= 1024
    assert "more)" in gm_value


async def test_controls_and_confirm_view_enforce_auth_capacity_and_error_paths() -> None:
    guild = _make_guild(guild_id=111)
    guild_names = tuple(f"Guild{i}" for i in range(1, GUILD_ROSTER_WATCH_MAX_GUILDS + 1))
    full_cfg = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=guild_names)
    view = GuildRosterWatchConfigEditView(view_ctx=_make_view_ctx(guild=guild), config=full_cfg)
    server_cfg = make_server_config(server_id=111, embed_color=EmbedColor.AQUA)

    # Unauthorized / non-caller interactions return early without mutating state or sending modals.
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=False)),
        patch.object(controls_mod, "update_guild_roster_watch_channel", new=AsyncMock()) as mock_update_ch,
        patch.object(controls_mod, "remove_watched_guild", new=AsyncMock()) as mock_remove,
    ):
        await view.channel_select.callback(_make_interaction(guild=guild))
        await view.remove_buttons[0].callback(_make_interaction(guild=guild))
    mock_update_ch.assert_not_awaited()
    mock_remove.assert_not_awaited()

    unauth_reg_ix = _make_interaction(guild=guild)
    with patch.object(controls_mod, "authorize_admin_server_config", new=AsyncMock(return_value=None)):
        await view.register_button.callback(unauth_reg_ix)
    unauth_reg_ix.response.send_modal.assert_not_awaited()

    unauth_done_ix = _make_interaction(guild=guild)
    with patch.object(controls_mod, "authorize_caller_interaction", new=AsyncMock(return_value=False)):
        await view.done_button.callback(unauth_done_ix)
    assert not view.is_finished()

    # Local 10-guild capacity guard on RegisterWatchedGuildButton blocks modal opening.
    notice_mock = AsyncMock()
    cap_ix = _make_interaction(guild=guild)
    with (
        patch.object(controls_mod, "authorize_admin_server_config", new=AsyncMock(return_value=server_cfg)),
        patch.object(controls_mod, "is_guild_roster_watch_enabled", return_value=True),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
    ):
        await view.register_button.callback(cap_ix)
    assert "at most 10 guilds" in _awaited_message(notice_mock)
    cap_ix.response.send_modal.assert_not_awaited()

    # GuildRegisterConfirmView rejects unauthorized register/cancel and handles ServerConfigError / RuntimeError.
    confirm_view = GuildRegisterConfirmView(
        view_ctx=_make_view_ctx(guild=guild),
        target_guild=_make_cr_guild(name="ChaneI"),
        fetched_at=_FETCHED_AT,
    )
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=False)),
        patch.object(controls_mod, "confirm_register_watched_guild", new=AsyncMock()) as mock_confirm,
    ):
        await confirm_view.register_button.callback(_make_interaction(guild=guild))
    mock_confirm.assert_not_awaited()

    unauth_cancel_ix = _make_interaction(guild=guild)
    with patch.object(controls_mod, "authorize_caller_interaction", new=AsyncMock(return_value=False)):
        await confirm_view.cancel_button.callback(unauth_cancel_ix)
    unauth_cancel_ix.response.edit_message.assert_not_awaited()
    assert not confirm_view.is_finished()

    notice_mock.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "confirm_register_watched_guild",
            new=AsyncMock(
                side_effect=ServerConfigError.guild_roster_watch_guild_already_registered(guild_name="ChaneI")
            ),
        ),
    ):
        await confirm_view.register_button.callback(_make_interaction(guild=guild, is_done=True))
    assert "already registered" in _awaited_message(notice_mock)
    assert not confirm_view.is_finished()

    notice_mock.reset_mock()
    with (
        patch.object(controls_mod, "defer_and_authorize_admin_interaction", new=AsyncMock(return_value=True)),
        patch.object(controls_mod, "send_ephemeral_notice", new=notice_mock),
        patch.object(
            controls_mod,
            "confirm_register_watched_guild",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        await confirm_view.register_button.callback(_make_interaction(guild=guild, is_done=True))
    assert _awaited_message(notice_mock) == GUILD_ROSTER_WATCH_SAVE_ERROR
    assert not confirm_view.is_finished()
