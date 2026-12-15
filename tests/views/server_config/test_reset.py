from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from sqlalchemy.exc import OperationalError

from data.server_config.constants import EmbedColor
from services.context import GuildContext
from services.server_config.errors import ServerConfigError
from tests.factories import make_server_config
from utils.constants import GENERIC_ERROR
from views.common import ViewContext
from views.server_config import reset as reset_module
from views.server_config.formatting import SELF_LOCKOUT_ERROR, SERVER_CONFIG_SAVE_ERROR
from views.server_config.reset import ServerConfigResetConfirmView


def _make_interaction(*, guild_id: int = 1, user_id: int = 10) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, get_role=MagicMock(return_value=None), get_emoji=MagicMock(return_value=None))
    user = SimpleNamespace(id=user_id)
    is_done = MagicMock(return_value=False)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    response = SimpleNamespace(
        is_done=is_done,
        defer=AsyncMock(side_effect=_defer),
        edit_message=AsyncMock(),
        send_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        user=user,
        response=response,
        followup=followup,
        edit_original_response=AsyncMock(),
    )


async def _defer_auth_ok(*, interaction: object, **_kwargs: object) -> bool:
    await interaction.response.defer()  # type: ignore[attr-defined]
    return True


async def test_confirm_reset_button_handles_unauthorized_and_config_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_server_config(server_id=1, embed_color=EmbedColor.RED)
    on_confirmed = AsyncMock()
    view = ServerConfigResetConfirmView(
        view_ctx=ViewContext(author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
        on_confirmed=on_confirmed,
    )

    monkeypatch.setattr(reset_module, "defer_and_authorize_admin_interaction", AsyncMock(return_value=False))
    reset_mock = AsyncMock()
    monkeypatch.setattr(reset_module, "reset_server_config", reset_mock)

    await view.confirm_button.callback(_make_interaction())  # type: ignore[arg-type]
    reset_mock.assert_not_awaited()
    assert not view.is_finished()

    monkeypatch.setattr(reset_module, "defer_and_authorize_admin_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(
        reset_module,
        "reset_server_config",
        AsyncMock(side_effect=ServerConfigError.self_lockout()),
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
        AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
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

    notice_mock.assert_awaited_once_with(interaction=other_err_ix, message=SERVER_CONFIG_SAVE_ERROR)
    other_err_ix.response.edit_message.assert_not_awaited()
    assert view.confirm_button.disabled is False
    assert not view.is_finished()
    on_confirmed.assert_not_awaited()


async def test_confirm_reset_button_resets_stops_view_and_invokes_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_server_config(server_id=1, embed_color=EmbedColor.RED, admin_role_ids=[111], fame_emoji_id="⭐")
    updated = make_server_config(server_id=1)
    on_confirmed = AsyncMock()
    view = ServerConfigResetConfirmView(
        view_ctx=ViewContext(author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
        on_confirmed=on_confirmed,
    )

    monkeypatch.setattr(reset_module, "defer_and_authorize_admin_interaction", AsyncMock(side_effect=_defer_auth_ok))
    reset_mock = AsyncMock(return_value=updated)
    monkeypatch.setattr(reset_module, "reset_server_config", reset_mock)

    interaction = _make_interaction()
    await view.confirm_button.callback(interaction)  # type: ignore[arg-type]

    reset_mock.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=interaction),
        actor=interaction.user,
    )
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert view.is_finished() is True
    interaction.edit_original_response.assert_awaited_once()
    edited_embed = interaction.edit_original_response.call_args.kwargs["embed"]
    assert edited_embed.title == "Server Configuration Reset"
    on_confirmed.assert_awaited_once_with(updated)


async def test_cancel_reset_button_requires_caller_then_cancels_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_server_config(server_id=1, embed_color=EmbedColor.GREEN)
    view = ServerConfigResetConfirmView(
        view_ctx=ViewContext(author_id=10, embed_color=config.embed_color.hex_value),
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
    config = make_server_config(server_id=1, embed_color=EmbedColor.PURPLE)
    view = ServerConfigResetConfirmView(
        view_ctx=ViewContext(author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
    )

    await view.on_timeout()
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True

    message = SimpleNamespace(id=999, edit=AsyncMock())
    view2 = ServerConfigResetConfirmView(
        view_ctx=ViewContext(author_id=10, embed_color=config.embed_color.hex_value),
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
