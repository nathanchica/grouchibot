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
from views.server_config import controls as controls_module
from views.server_config.controls import _build_default_role_values
from views.server_config.editor import ServerConfigEditView
from views.server_config.formatting import MAX_ROLE_SELECT_VALUES, SERVER_CONFIG_SAVE_ERROR


def _make_guild(*, guild_id: int = 1, valid_role_ids: set[int] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    valid = valid_role_ids or set()
    guild.get_role.side_effect = lambda rid: SimpleNamespace(id=rid) if rid in valid else None
    guild.get_emoji.return_value = None
    return guild


def _make_interaction(
    *, guild: object | None = None, user_id: int = 10, message: object | None = None
) -> SimpleNamespace:
    is_done = MagicMock(return_value=False)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    return SimpleNamespace(
        guild=guild or _make_guild(),
        user=SimpleNamespace(id=user_id),
        message=message,
        client=None,
        response=SimpleNamespace(
            is_done=is_done,
            defer=AsyncMock(side_effect=_defer),
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        original_response=AsyncMock(return_value=SimpleNamespace(id=777)),
    )


async def _defer_auth_ok(*, interaction: object, **_kwargs: object) -> bool:
    await interaction.response.defer()  # type: ignore[attr-defined]
    return True


def _make_defer_config_ok(config: object) -> AsyncMock:
    async def _authorize(*, interaction: object, **_kwargs: object) -> object:
        await interaction.response.defer()  # type: ignore[attr-defined]
        return config

    return AsyncMock(side_effect=_authorize)


def _collect_text(item: object) -> list[str]:
    if isinstance(item, discord.ui.TextDisplay):
        return [item.content]
    texts: list[str] = []
    for child in getattr(item, "children", ()):
        texts.extend(_collect_text(child))
    return texts


def test_build_default_role_values_filters_missing_non_digits_and_caps_at_25() -> None:
    valid_ids = set(range(100, 140))
    guild = _make_guild(valid_role_ids=valid_ids)
    role_ids = ["bad", "999", *[str(i) for i in range(100, 135)]]

    defaults = _build_default_role_values(role_ids=role_ids, guild=guild)

    assert len(defaults) == MAX_ROLE_SELECT_VALUES
    assert defaults[0].id == 100
    assert defaults[-1].id == 100 + MAX_ROLE_SELECT_VALUES - 1
    assert all(item.type == discord.SelectDefaultValueType.role for item in defaults)


async def test_embed_color_select_updates_config_or_surfaces_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_server_config(server_id=1, embed_color=EmbedColor.BLUE)
    view = ServerConfigEditView(
        view_ctx=ViewContext(author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
    )

    assert [opt.value for opt in view.color_select.options if opt.default] == ["blue"]

    monkeypatch.setattr(controls_module, "defer_and_authorize_admin_interaction", AsyncMock(return_value=False))
    update_color_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "update_embed_color", update_color_mock)
    view.color_select._values = ["red"]
    await view.color_select.callback(_make_interaction())  # type: ignore[arg-type]
    update_color_mock.assert_not_awaited()

    monkeypatch.setattr(controls_module, "defer_and_authorize_admin_interaction", AsyncMock(side_effect=_defer_auth_ok))
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)
    monkeypatch.setattr(
        controls_module,
        "update_embed_color",
        AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
    )
    db_err_ix = _make_interaction()
    await view.color_select.callback(db_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=db_err_ix, message=GENERIC_ERROR)
    db_err_ix.response.edit_message.assert_not_awaited()

    notice_mock.reset_mock()
    monkeypatch.setattr(
        controls_module,
        "update_embed_color",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    other_err_ix = _make_interaction()
    await view.color_select.callback(other_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=other_err_ix, message=SERVER_CONFIG_SAVE_ERROR)
    other_err_ix.response.edit_message.assert_not_awaited()

    updated = make_server_config(server_id=1, embed_color=EmbedColor.RED)
    monkeypatch.setattr(controls_module, "update_embed_color", AsyncMock(return_value=updated))
    interaction = _make_interaction()
    await view.color_select.callback(interaction)  # type: ignore[arg-type]

    assert view.config is updated
    assert [opt.value for opt in view.color_select.options if opt.default] == ["red"]
    assert any("Updated embed color to `red`." in text for text in _collect_text(view.container))
    interaction.edit_original_response.assert_awaited_once()
    assert interaction.edit_original_response.call_args.kwargs["view"] is view
    assert interaction.edit_original_response.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}


async def test_admin_roles_select_filters_everyone_and_updates_or_handles_lockout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = _make_guild(guild_id=1, valid_role_ids={222})
    config = make_server_config(server_id=1)
    view = ServerConfigEditView(
        view_ctx=ViewContext(author_id=10, guild=guild, embed_color=config.embed_color.hex_value),
        config=config,
    )

    monkeypatch.setattr(controls_module, "defer_and_authorize_admin_interaction", AsyncMock(side_effect=_defer_auth_ok))
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)
    monkeypatch.setattr(controls_module, "update_admin_roles", AsyncMock(side_effect=ServerConfigError.self_lockout()))

    # Guild ID 1 (@everyone) should be stripped before passing proposed_role_ids.
    view.roles_select._values = [  # type: ignore[assignment]
        SimpleNamespace(id=1, is_default=lambda: True),
        SimpleNamespace(id=222, is_default=lambda: False),
    ]
    await view.roles_select.callback(_make_interaction(guild=guild))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()

    notice_mock.reset_mock()
    monkeypatch.setattr(
        controls_module,
        "update_admin_roles",
        AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
    )
    db_err_ix = _make_interaction(guild=guild)
    await view.roles_select.callback(db_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=db_err_ix, message=GENERIC_ERROR)
    db_err_ix.response.edit_message.assert_not_awaited()

    notice_mock.reset_mock()
    monkeypatch.setattr(
        controls_module,
        "update_admin_roles",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    other_err_ix = _make_interaction(guild=guild)
    await view.roles_select.callback(other_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=other_err_ix, message=SERVER_CONFIG_SAVE_ERROR)
    other_err_ix.response.edit_message.assert_not_awaited()

    updated = make_server_config(server_id=1, admin_role_ids=[222])
    update_roles_mock = AsyncMock(return_value=updated)
    monkeypatch.setattr(controls_module, "update_admin_roles", update_roles_mock)

    interaction = _make_interaction(guild=guild)
    await view.roles_select.callback(interaction)  # type: ignore[arg-type]

    update_roles_mock.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=interaction),
        actor=interaction.user,
        proposed_role_ids=[222],
    )
    assert [dv.id for dv in view.roles_select.default_values] == [222]
    assert any("Updated admin roles." in text for text in _collect_text(view.container))
    interaction.edit_original_response.assert_awaited_once()
    assert interaction.edit_original_response.call_args.kwargs["view"] is view
    assert interaction.edit_original_response.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}


async def test_blocked_roles_select_validates_updates_clears_and_surfaces_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = _make_guild(guild_id=1, valid_role_ids={333, 444})
    config = make_server_config(server_id=1, blocked_role_ids=[333])
    view = ServerConfigEditView(
        view_ctx=ViewContext(author_id=10, guild=guild, embed_color=config.embed_color.hex_value),
        config=config,
    )
    assert [dv.id for dv in view.blocked_roles_select.default_values] == [333]

    monkeypatch.setattr(controls_module, "defer_and_authorize_admin_interaction", AsyncMock(return_value=False))
    update_blocked_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "update_blocked_roles", update_blocked_mock)
    await view.blocked_roles_select.callback(_make_interaction(guild=guild))  # type: ignore[arg-type]
    update_blocked_mock.assert_not_awaited()

    monkeypatch.setattr(controls_module, "defer_and_authorize_admin_interaction", AsyncMock(side_effect=_defer_auth_ok))
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)

    # @everyone selected -> ServerConfigError surfaced ephemerally before update_blocked_roles
    view.blocked_roles_select._values = [  # type: ignore[assignment]
        SimpleNamespace(id=1, is_default=lambda: True),
        SimpleNamespace(id=333, is_default=lambda: False),
    ]
    everyone_ix = _make_interaction(guild=guild)
    await view.blocked_roles_select.callback(everyone_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    assert "@everyone" in notice_mock.call_args.kwargs["message"]

    notice_mock.reset_mock()
    view.blocked_roles_select._values = [SimpleNamespace(id=444, is_default=lambda: False)]  # type: ignore[assignment]
    monkeypatch.setattr(
        controls_module,
        "update_blocked_roles",
        AsyncMock(side_effect=ServerConfigError.admin_blocked_role_overlap(role_ids=["444"], overlap_target="blocked")),
    )
    overlap_ix = _make_interaction(guild=guild)
    await view.blocked_roles_select.callback(overlap_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    assert "Admin Roles" in notice_mock.call_args.kwargs["message"]

    notice_mock.reset_mock()
    monkeypatch.setattr(
        controls_module,
        "update_blocked_roles",
        AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
    )
    db_err_ix = _make_interaction(guild=guild)
    await view.blocked_roles_select.callback(db_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=db_err_ix, message=GENERIC_ERROR)
    db_err_ix.response.edit_message.assert_not_awaited()

    notice_mock.reset_mock()
    monkeypatch.setattr(
        controls_module,
        "update_blocked_roles",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    other_err_ix = _make_interaction(guild=guild)
    await view.blocked_roles_select.callback(other_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=other_err_ix, message=SERVER_CONFIG_SAVE_ERROR)
    other_err_ix.response.edit_message.assert_not_awaited()

    updated = make_server_config(server_id=1, blocked_role_ids=[444])
    update_blocked_mock = AsyncMock(return_value=updated)
    monkeypatch.setattr(controls_module, "update_blocked_roles", update_blocked_mock)
    set_ix = _make_interaction(guild=guild)
    await view.blocked_roles_select.callback(set_ix)  # type: ignore[arg-type]
    update_blocked_mock.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=set_ix),
        actor=set_ix.user,
        proposed_role_ids=[444],
    )
    assert [dv.id for dv in view.blocked_roles_select.default_values] == [444]
    assert any("Updated blocked roles." in text for text in _collect_text(view.container))
    assert set_ix.edit_original_response.call_args.kwargs["view"] is view
    assert set_ix.edit_original_response.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}

    cleared = make_server_config(server_id=1, blocked_role_ids=[])
    clear_blocked_mock = AsyncMock(return_value=cleared)
    monkeypatch.setattr(controls_module, "update_blocked_roles", clear_blocked_mock)
    view.blocked_roles_select._values = []
    clear_ix = _make_interaction(guild=guild)
    await view.blocked_roles_select.callback(clear_ix)  # type: ignore[arg-type]
    clear_blocked_mock.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=clear_ix),
        actor=clear_ix.user,
        proposed_role_ids=[],
    )
    assert view.blocked_roles_select.default_values == []
    assert any("Cleared blocked roles." in text for text in _collect_text(view.container))


async def test_party_divider_role_select_updates_clears_and_surfaces_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = _make_guild(guild_id=1, valid_role_ids={555})
    config = make_server_config(server_id=1, party_divider_role_id=555)
    view = ServerConfigEditView(
        view_ctx=ViewContext(author_id=10, guild=guild, embed_color=config.embed_color.hex_value),
        config=config,
    )
    assert [dv.id for dv in view.party_divider_role_select.default_values] == [555]

    monkeypatch.setattr(controls_module, "defer_and_authorize_admin_interaction", AsyncMock(side_effect=_defer_auth_ok))
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)
    monkeypatch.setattr(
        controls_module,
        "update_party_divider_role",
        AsyncMock(side_effect=ServerConfigError.divider_everyone_role(role_id="1")),
    )
    view.party_divider_role_select._values = [SimpleNamespace(id=1)]  # type: ignore[assignment]
    await view.party_divider_role_select.callback(_make_interaction(guild=guild))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()

    notice_mock.reset_mock()
    monkeypatch.setattr(
        controls_module,
        "update_party_divider_role",
        AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
    )
    db_err_ix = _make_interaction(guild=guild)
    await view.party_divider_role_select.callback(db_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=db_err_ix, message=GENERIC_ERROR)
    db_err_ix.response.edit_message.assert_not_awaited()

    notice_mock.reset_mock()
    monkeypatch.setattr(
        controls_module,
        "update_party_divider_role",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    other_err_ix = _make_interaction(guild=guild)
    await view.party_divider_role_select.callback(other_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=other_err_ix, message=SERVER_CONFIG_SAVE_ERROR)
    other_err_ix.response.edit_message.assert_not_awaited()

    updated = make_server_config(server_id=1, party_divider_role_id=555)
    update_divider_mock = AsyncMock(return_value=updated)
    monkeypatch.setattr(controls_module, "update_party_divider_role", update_divider_mock)
    role_555 = SimpleNamespace(id=555)
    view.party_divider_role_select._values = [role_555]  # type: ignore[assignment]
    set_ix = _make_interaction(guild=guild)
    await view.party_divider_role_select.callback(set_ix)  # type: ignore[arg-type]
    update_divider_mock.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=set_ix),
        role=role_555,
    )
    assert any("Updated party divider role." in text for text in _collect_text(view.container))
    assert set_ix.edit_original_response.call_args.kwargs["view"] is view
    assert set_ix.edit_original_response.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}

    cleared = make_server_config(server_id=1, party_divider_role_id=None)
    clear_divider_mock = AsyncMock(return_value=cleared)
    monkeypatch.setattr(controls_module, "update_party_divider_role", clear_divider_mock)
    view.party_divider_role_select._values = []
    clear_ix = _make_interaction(guild=guild)
    await view.party_divider_role_select.callback(clear_ix)  # type: ignore[arg-type]
    clear_divider_mock.assert_awaited_once_with(
        ctx=GuildContext.from_interaction(interaction=clear_ix),
        role=None,
    )
    assert view.party_divider_role_select.default_values == []
    assert any("Cleared party divider role." in text for text in _collect_text(view.container))


async def test_pick_clear_and_cancel_emoji_buttons_drive_picker_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest = make_server_config(server_id=1, fame_emoji_id="⭐")
    view = ServerConfigEditView(
        view_ctx=ViewContext(author_id=10, embed_color=latest.embed_color.hex_value),
        config=latest,
    )
    enter_mock = AsyncMock()
    monkeypatch.setattr(view, "enter_emoji_picker", enter_mock)

    monkeypatch.setattr(controls_module, "authorize_admin_server_config", AsyncMock(return_value=latest))
    msg = SimpleNamespace(id=555)
    pick_interaction = _make_interaction(message=msg)
    await view.fame_emoji_button.callback(pick_interaction)  # type: ignore[arg-type]

    assert view.message is msg
    enter_mock.assert_awaited_once_with(field="fame", interaction=pick_interaction)

    # ClearPendingEmojiButton no-ops if no pending field (when mounted in picker layout).
    monkeypatch.setattr(controls_module, "defer_and_authorize_admin_server_config", _make_defer_config_ok(latest))
    clear_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "clear_fame_emoji", clear_mock)
    view.render_picker_layout(field="fame", guild=None)
    await view.clear_emoji_button.callback(_make_interaction())  # type: ignore[arg-type]
    clear_mock.assert_not_awaited()

    view.pending_emoji_field = "fame"
    view.render_picker_layout(field="fame", guild=None)
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)
    monkeypatch.setattr(
        controls_module,
        "clear_fame_emoji",
        AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("down"))),
    )
    clear_db_err_ix = _make_interaction()
    await view.clear_emoji_button.callback(clear_db_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=clear_db_err_ix, message=GENERIC_ERROR)
    clear_db_err_ix.response.edit_message.assert_not_awaited()
    assert view.pending_emoji_field == "fame"

    notice_mock.reset_mock()
    monkeypatch.setattr(
        controls_module,
        "clear_fame_emoji",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    clear_other_err_ix = _make_interaction()
    await view.clear_emoji_button.callback(clear_other_err_ix)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=clear_other_err_ix, message=SERVER_CONFIG_SAVE_ERROR)
    clear_other_err_ix.response.edit_message.assert_not_awaited()
    assert view.pending_emoji_field == "fame"

    cleared = make_server_config(server_id=1, fame_emoji_id=None)
    monkeypatch.setattr(controls_module, "clear_fame_emoji", AsyncMock(return_value=cleared))
    clear_interaction = _make_interaction()
    await view.clear_emoji_button.callback(clear_interaction)  # type: ignore[arg-type]

    assert view.pending_emoji_field is None
    assert view.config.fame_emoji_id is None
    assert any("Cleared the **fame** reaction emoji." in text for text in _collect_text(view.container))
    assert clear_interaction.edit_original_response.call_args.kwargs["view"] is view
    assert clear_interaction.edit_original_response.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}

    view.pending_emoji_field = "defame"
    view.render_picker_layout(field="defame", guild=None)
    monkeypatch.setattr(controls_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    cancel_interaction = _make_interaction()
    await view.cancel_emoji_button.callback(cancel_interaction)  # type: ignore[arg-type]

    assert view.pending_emoji_field is None
    assert any("Cancelled emoji selection." in text for text in _collect_text(view.container))
    assert cancel_interaction.response.edit_message.call_args.kwargs["view"] is view
    assert cancel_interaction.response.edit_message.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}


async def test_reset_all_and_done_editing_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    config = make_server_config(server_id=1, fame_emoji_id="⭐")
    view = ServerConfigEditView(
        view_ctx=ViewContext(author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
    )

    monkeypatch.setattr(controls_module, "authorize_admin_server_config", AsyncMock(return_value=config))
    monkeypatch.setattr(
        controls_module, "ensure_not_self_lockout", MagicMock(side_effect=ServerConfigError.self_lockout())
    )
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)

    await view.reset_button.callback(_make_interaction())  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()

    assert view.guild is None
    monkeypatch.setattr(controls_module, "ensure_not_self_lockout", MagicMock())
    reset_interaction = _make_interaction()
    await view.reset_button.callback(reset_interaction)  # type: ignore[arg-type]

    assert view.guild is reset_interaction.guild
    reset_interaction.response.send_message.assert_awaited_once()
    send_kwargs = reset_interaction.response.send_message.call_args.kwargs
    assert send_kwargs["ephemeral"] is True
    assert send_kwargs["view"].guild is reset_interaction.guild
    assert send_kwargs["view"].message.id == 777

    view.pending_emoji_field = "fame"
    monkeypatch.setattr(controls_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    done_interaction = _make_interaction()
    await view.done_button.callback(done_interaction)  # type: ignore[arg-type]

    assert view.pending_emoji_field is None
    assert view.is_finished() is True
    assert view.done_button.disabled is True
    assert view.color_select.disabled is True
    assert view.roles_select.disabled is True
    assert view.blocked_roles_select.disabled is True
    assert view.party_divider_role_select.disabled is True
    texts = _collect_text(view.container)
    assert any("Server Configuration (Closed)" in text for text in texts)
    assert any("Finished editing server configuration." in text for text in texts)
    assert done_interaction.response.edit_message.call_args.kwargs["view"] is view
    assert done_interaction.response.edit_message.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}
