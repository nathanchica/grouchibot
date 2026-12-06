from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from pymongo.errors import ServerSelectionTimeoutError

from db.constants import EmbedColor
from db.models import ServerConfig
from services.config.errors import ConfigError
from services.context import GuildContext
from utils.constants import GENERIC_ERROR
from views.common import ViewContext
from views.config import reset as reset_module
from views.config.formatting import CONFIG_SAVE_ERROR, SELF_LOCKOUT_ERROR
from views.config.reset import ConfigResetConfirmView


def _make_interaction(*, guild_id: int = 1, user_id: int = 10) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, get_role=MagicMock(return_value=None), get_emoji=MagicMock(return_value=None))
    user = SimpleNamespace(id=user_id)
    response = SimpleNamespace(
        is_done=MagicMock(return_value=False),
        edit_message=AsyncMock(),
        send_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(guild=guild, user=user, response=response, followup=followup)


async def test_confirm_reset_button_handles_unauthorized_and_config_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    config = ServerConfig(server_id="1", embed_color=EmbedColor.RED)
    on_confirmed = AsyncMock()
    view = ConfigResetConfirmView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
        on_confirmed=on_confirmed,
    )

    monkeypatch.setattr(reset_module, "authorize_admin_interaction", AsyncMock(return_value=False))
    reset_mock = AsyncMock()
    monkeypatch.setattr(reset_module, "reset_server_config", reset_mock)

    await view.confirm_button.callback(_make_interaction())  # type: ignore[arg-type]
    reset_mock.assert_not_awaited()
    assert not view.is_finished()

    monkeypatch.setattr(reset_module, "authorize_admin_interaction", AsyncMock(return_value=True))
    monkeypatch.setattr(
        reset_module,
        "reset_server_config",
        AsyncMock(side_effect=ConfigError.self_lockout()),
    )
    notice_mock = AsyncMock()
    monkeypatch.setattr(reset_module, "send_ephemeral_notice", notice_mock)

    lockout_ix = _make_interaction()
    await view.confirm_button.callback(lockout_ix)  # type: ignore[arg-type]

    notice_mock.assert_awaited_once_with(interaction=lockout_ix, message=SELF_LOCKOUT_ERROR)
    lockout_ix.response.edit_message.assert_not_awaited()
    assert view.confirm_button.disabled is False
    assert not view.is_finished()
    on_confirmed.assert_not_awaited()

    notice_mock.reset_mock()
    monkeypatch.setattr(
        reset_module,
        "reset_server_config",
        AsyncMock(side_effect=ServerSelectionTimeoutError("down")),
    )
    db_err_ix = _make_interaction()
    await view.confirm_button.callback(db_err_ix)  # type: ignore[arg-type]

    notice_mock.assert_awaited_once_with(interaction=db_err_ix, message=GENERIC_ERROR)
    db_err_ix.response.edit_message.assert_not_awaited()
    assert view.confirm_button.disabled is False
    assert not view.is_finished()
    on_confirmed.assert_not_awaited()

    notice_mock.reset_mock()
    monkeypatch.setattr(
        reset_module,
        "reset_server_config",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    other_err_ix = _make_interaction()
    await view.confirm_button.callback(other_err_ix)  # type: ignore[arg-type]

    notice_mock.assert_awaited_once_with(interaction=other_err_ix, message=CONFIG_SAVE_ERROR)
    other_err_ix.response.edit_message.assert_not_awaited()
    assert view.confirm_button.disabled is False
    assert not view.is_finished()
    on_confirmed.assert_not_awaited()


async def test_confirm_reset_button_resets_stops_view_and_invokes_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    config = ServerConfig(server_id="1", embed_color=EmbedColor.RED, admin_role_ids=["111"], fame_emoji_id="⭐")
    updated = ServerConfig(server_id="1")
    on_confirmed = AsyncMock()
    view = ConfigResetConfirmView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
        on_confirmed=on_confirmed,
    )

    monkeypatch.setattr(reset_module, "authorize_admin_interaction", AsyncMock(return_value=True))
    reset_mock = AsyncMock(return_value=updated)
    monkeypatch.setattr(reset_module, "reset_server_config", reset_mock)

    interaction = _make_interaction()
    await view.confirm_button.callback(interaction)  # type: ignore[arg-type]

    reset_mock.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(db=db, interaction=interaction),
        actor=interaction.user,
    )
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert view.is_finished() is True
    interaction.response.edit_message.assert_awaited_once()
    edited_embed = interaction.response.edit_message.call_args.kwargs["embed"]
    assert edited_embed.title == "Server Configuration Reset"
    on_confirmed.assert_awaited_once_with(updated)


async def test_cancel_reset_button_requires_caller_then_cancels_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    config = ServerConfig(server_id="1", embed_color=EmbedColor.GREEN)
    view = ConfigResetConfirmView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
    )

    monkeypatch.setattr(reset_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    denied = _make_interaction()
    await view.cancel_button.callback(denied)  # type: ignore[arg-type]
    denied.response.edit_message.assert_not_awaited()
    assert not view.is_finished()

    monkeypatch.setattr(reset_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    accepted = _make_interaction()
    await view.cancel_button.callback(accepted)  # type: ignore[arg-type]

    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert view.is_finished() is True
    embed = accepted.response.edit_message.call_args.kwargs["embed"]
    assert embed.title == "Reset Cancelled"
    assert embed.color.value == EmbedColor.GREEN.hex_value


async def test_reset_view_on_timeout_edits_message_and_ignores_discord_errors() -> None:
    db = MagicMock()
    config = ServerConfig(server_id="1", embed_color=EmbedColor.PURPLE)
    view = ConfigResetConfirmView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
    )

    await view.on_timeout()
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True

    message = SimpleNamespace(id=999, edit=AsyncMock())
    view2 = ConfigResetConfirmView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
    )
    view2.message = message  # type: ignore[assignment]
    await view2.on_timeout()

    message.edit.assert_awaited_once()
    timeout_embed = message.edit.call_args.kwargs["embed"]
    assert timeout_embed.title == "Reset Timed Out"
    assert timeout_embed.color.value == EmbedColor.PURPLE.hex_value

    not_found = discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    message.edit = AsyncMock(side_effect=not_found)
    await view2.on_timeout()
