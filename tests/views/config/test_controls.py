from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from db.constants import EmbedColor
from db.models import ServerConfig
from services.config.errors import (
    AdminBlockedRoleOverlapError,
    BlockedRoleSelfLockoutError,
    ConfigSaveError,
    SelfLockoutError,
)
from views.config import controls as controls_module
from views.config.controls import _build_default_role_values
from views.config.editor import ConfigEditView
from views.config.formatting import MAX_ROLE_SELECT_VALUES, ROLE_OVERLAP_ERROR_PREFIX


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
    return SimpleNamespace(
        guild=guild or _make_guild(),
        user=SimpleNamespace(id=user_id),
        message=message,
        client=None,
        response=SimpleNamespace(
            is_done=MagicMock(return_value=False),
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
        ),
        followup=SimpleNamespace(send=AsyncMock()),
        original_response=AsyncMock(return_value=SimpleNamespace(id=777)),
    )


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
    db = MagicMock()
    config = ServerConfig(server_id="1", embed_color=EmbedColor.BLUE)
    view = ConfigEditView(db=db, author_id=10, config=config)

    assert [opt.value for opt in view.color_select.options if opt.default] == ["blue"]

    monkeypatch.setattr(controls_module, "authorize_admin_interaction", AsyncMock(return_value=False))
    update_color_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "update_embed_color", update_color_mock)
    view.color_select._values = ["red"]
    await view.color_select.callback(_make_interaction())  # type: ignore[arg-type]
    update_color_mock.assert_not_awaited()

    monkeypatch.setattr(controls_module, "authorize_admin_interaction", AsyncMock(return_value=True))
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)
    monkeypatch.setattr(
        controls_module,
        "update_embed_color",
        AsyncMock(side_effect=ConfigSaveError(action="embed_color", is_db_error=False)),
    )
    await view.color_select.callback(_make_interaction())  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()

    updated = ServerConfig(server_id="1", embed_color=EmbedColor.RED)
    monkeypatch.setattr(controls_module, "update_embed_color", AsyncMock(return_value=updated))
    interaction = _make_interaction()
    await view.color_select.callback(interaction)  # type: ignore[arg-type]

    assert view.config is updated
    assert [opt.value for opt in view.color_select.options if opt.default] == ["red"]
    assert any("Updated embed color to `red`." in text for text in _collect_text(view.container))
    interaction.response.edit_message.assert_awaited_once_with(view=view)


async def test_admin_roles_select_filters_everyone_and_updates_or_handles_lockout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    guild = _make_guild(guild_id=1, valid_role_ids={222})
    initial = ServerConfig(server_id="1", admin_role_ids=["222"])
    view = ConfigEditView(db=db, author_id=10, config=initial, guild=guild)
    view.render_editor_layout(guild=guild, note="Previous note.")

    monkeypatch.setattr(controls_module, "authorize_admin_config", AsyncMock(return_value=None))
    admin_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "update_admin_roles", admin_mock)
    await view.roles_select.callback(_make_interaction(guild=guild))  # type: ignore[arg-type]
    admin_mock.assert_not_awaited()

    fresh_config = ServerConfig(server_id="1", admin_role_ids=["222"])
    monkeypatch.setattr(controls_module, "authorize_admin_config", AsyncMock(return_value=fresh_config))
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)
    load_config_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "load_server_config", load_config_mock)
    monkeypatch.setattr(controls_module, "update_admin_roles", AsyncMock(side_effect=SelfLockoutError()))

    # Guild ID 1 (@everyone) should be stripped before passing proposed_role_ids, and lockout syncs & refreshes.
    msg = SimpleNamespace(id=900, edit=AsyncMock())
    view.roles_select._values = [  # type: ignore[assignment]
        SimpleNamespace(id=1, is_default=lambda: True),
        SimpleNamespace(id=222, is_default=lambda: False),
    ]
    await view.roles_select.callback(_make_interaction(guild=guild, message=msg))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    load_config_mock.assert_not_awaited()
    assert view.config is fresh_config
    assert [dv.id for dv in view.roles_select.default_values] == [222]
    assert not any("Previous note." in text for text in _collect_text(view.container))
    msg.edit.assert_awaited_once_with(view=view)

    # AdminBlockedRoleOverlapError reloads latest config so concurrent changes in Blocked Roles appear in the card.
    msg.edit.reset_mock()
    notice_mock.reset_mock()
    reloaded_after_overlap = ServerConfig(server_id="1", admin_role_ids=["222"], blocked_role_ids=["333"])
    load_config_mock = AsyncMock(return_value=reloaded_after_overlap)
    monkeypatch.setattr(controls_module, "load_server_config", load_config_mock)
    monkeypatch.setattr(
        controls_module,
        "update_admin_roles",
        AsyncMock(side_effect=AdminBlockedRoleOverlapError(overlapping_role_ids=["333"])),
    )
    await view.roles_select.callback(_make_interaction(guild=guild, message=msg))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    assert notice_mock.call_args.kwargs["message"] == f"{ROLE_OVERLAP_ERROR_PREFIX}: Deleted role (`333`)."
    load_config_mock.assert_awaited_once_with(db=db, guild_id=1)
    assert view.config is reloaded_after_overlap
    assert [dv.id for dv in view.roles_select.default_values] == [222]
    assert any("Deleted role (`333`)" in text for text in _collect_text(view.container))
    msg.edit.assert_awaited_once_with(view=view)

    # Failed reload on AdminBlockedRoleOverlapError falls back cleanly to latest_config.
    msg.edit.reset_mock()
    notice_mock.reset_mock()
    load_config_mock = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(controls_module, "load_server_config", load_config_mock)
    await view.roles_select.callback(_make_interaction(guild=guild, message=msg))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    load_config_mock.assert_awaited_once_with(db=db, guild_id=1)
    assert view.config is fresh_config
    assert [dv.id for dv in view.roles_select.default_values] == [222]
    msg.edit.assert_awaited_once_with(view=view)

    # ConfigSaveError also reverts UI state via sync_from_config + refresh_message without reloading.
    msg.edit.reset_mock()
    notice_mock.reset_mock()
    load_config_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "load_server_config", load_config_mock)
    monkeypatch.setattr(
        controls_module,
        "update_admin_roles",
        AsyncMock(side_effect=ConfigSaveError(action="admin_roles", is_db_error=True)),
    )
    await view.roles_select.callback(_make_interaction(guild=guild, message=msg))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    load_config_mock.assert_not_awaited()
    assert view.config is fresh_config
    assert [dv.id for dv in view.roles_select.default_values] == [222]
    msg.edit.assert_awaited_once_with(view=view)

    updated = ServerConfig(server_id="1", admin_role_ids=["222"])
    update_roles_mock = AsyncMock(return_value=updated)
    monkeypatch.setattr(controls_module, "update_admin_roles", update_roles_mock)

    interaction = _make_interaction(guild=guild)
    await view.roles_select.callback(interaction)  # type: ignore[arg-type]

    update_roles_mock.assert_awaited_once_with(
        db=db,
        guild_id=1,
        actor=interaction.user,
        proposed_role_ids=["222"],
    )
    assert [dv.id for dv in view.roles_select.default_values] == [222]
    assert any("Updated admin roles. (`@everyone` was ignored.)" in text for text in _collect_text(view.container))
    interaction.response.edit_message.assert_awaited_once_with(view=view)

    view.roles_select._values = [SimpleNamespace(id=222, is_default=lambda: False)]  # type: ignore[assignment]
    clean_interaction = _make_interaction(guild=guild)
    await view.roles_select.callback(clean_interaction)  # type: ignore[arg-type]
    assert any("Updated admin roles." in text for text in _collect_text(view.container))
    assert not any("`@everyone` was ignored" in text for text in _collect_text(view.container))


async def test_blocked_roles_select_filters_everyone_and_updates_or_handles_self_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    guild = _make_guild(guild_id=1, valid_role_ids={333})
    initial = ServerConfig(server_id="1", blocked_role_ids=["333"])
    view = ConfigEditView(db=db, author_id=10, config=initial, guild=guild)
    view.render_editor_layout(guild=guild, note="Previous note.")

    monkeypatch.setattr(controls_module, "authorize_admin_config", AsyncMock(return_value=None))
    blocked_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "update_blocked_roles", blocked_mock)
    await view.blocked_roles_select.callback(_make_interaction(guild=guild))  # type: ignore[arg-type]
    blocked_mock.assert_not_awaited()

    fresh_config = ServerConfig(server_id="1", blocked_role_ids=["333"])
    monkeypatch.setattr(controls_module, "authorize_admin_config", AsyncMock(return_value=fresh_config))
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)
    load_config_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "load_server_config", load_config_mock)
    monkeypatch.setattr(
        controls_module,
        "update_blocked_roles",
        AsyncMock(side_effect=BlockedRoleSelfLockoutError()),
    )

    msg = SimpleNamespace(id=901, edit=AsyncMock())
    view.blocked_roles_select._values = [  # type: ignore[assignment]
        SimpleNamespace(id=1, is_default=lambda: True),
        SimpleNamespace(id=333, is_default=lambda: False),
    ]
    await view.blocked_roles_select.callback(_make_interaction(guild=guild, message=msg))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    load_config_mock.assert_not_awaited()
    assert view.config is fresh_config
    assert [dv.id for dv in view.blocked_roles_select.default_values] == [333]
    assert not any("Previous note." in text for text in _collect_text(view.container))
    msg.edit.assert_awaited_once_with(view=view)

    # AdminBlockedRoleOverlapError reloads latest config so concurrent changes in Admin Roles appear in the card.
    msg.edit.reset_mock()
    notice_mock.reset_mock()
    reloaded_after_overlap = ServerConfig(server_id="1", admin_role_ids=["333"], blocked_role_ids=["444"])
    load_config_mock = AsyncMock(return_value=reloaded_after_overlap)
    monkeypatch.setattr(controls_module, "load_server_config", load_config_mock)
    monkeypatch.setattr(
        controls_module,
        "update_blocked_roles",
        AsyncMock(side_effect=AdminBlockedRoleOverlapError(overlapping_role_ids=["333"])),
    )
    await view.blocked_roles_select.callback(_make_interaction(guild=guild, message=msg))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    assert notice_mock.call_args.kwargs["message"] == f"{ROLE_OVERLAP_ERROR_PREFIX}: <@&333>."
    load_config_mock.assert_awaited_once_with(db=db, guild_id=1)
    assert view.config is reloaded_after_overlap
    assert [dv.id for dv in view.blocked_roles_select.default_values] == []
    assert any("**Admin Roles**\n<@&333>" in text for text in _collect_text(view.container))
    msg.edit.assert_awaited_once_with(view=view)

    # Failed reload on AdminBlockedRoleOverlapError falls back cleanly to latest_config.
    msg.edit.reset_mock()
    notice_mock.reset_mock()
    load_config_mock = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(controls_module, "load_server_config", load_config_mock)
    await view.blocked_roles_select.callback(_make_interaction(guild=guild, message=msg))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    load_config_mock.assert_awaited_once_with(db=db, guild_id=1)
    assert view.config is fresh_config
    assert [dv.id for dv in view.blocked_roles_select.default_values] == [333]
    msg.edit.assert_awaited_once_with(view=view)

    # ConfigSaveError also reverts UI state via sync_from_config + refresh_message without reloading.
    msg.edit.reset_mock()
    notice_mock.reset_mock()
    load_config_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "load_server_config", load_config_mock)
    monkeypatch.setattr(
        controls_module,
        "update_blocked_roles",
        AsyncMock(side_effect=ConfigSaveError(action="blocked_roles", is_db_error=True)),
    )
    await view.blocked_roles_select.callback(_make_interaction(guild=guild, message=msg))  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()
    load_config_mock.assert_not_awaited()
    assert view.config is fresh_config
    assert [dv.id for dv in view.blocked_roles_select.default_values] == [333]
    msg.edit.assert_awaited_once_with(view=view)

    updated = ServerConfig(server_id="1", blocked_role_ids=["333"])
    update_blocked_mock = AsyncMock(return_value=updated)
    monkeypatch.setattr(controls_module, "update_blocked_roles", update_blocked_mock)

    interaction = _make_interaction(guild=guild)
    await view.blocked_roles_select.callback(interaction)  # type: ignore[arg-type]

    update_blocked_mock.assert_awaited_once_with(
        db=db,
        guild_id=1,
        actor=interaction.user,
        proposed_role_ids=["333"],
    )
    assert [dv.id for dv in view.blocked_roles_select.default_values] == [333]
    assert any("Updated blocked roles. (`@everyone` was ignored.)" in text for text in _collect_text(view.container))
    interaction.response.edit_message.assert_awaited_once_with(view=view)

    view.blocked_roles_select._values = [SimpleNamespace(id=333, is_default=lambda: False)]  # type: ignore[assignment]
    clean_interaction = _make_interaction(guild=guild)
    await view.blocked_roles_select.callback(clean_interaction)  # type: ignore[arg-type]
    assert any("Updated blocked roles." in text for text in _collect_text(view.container))
    assert not any("`@everyone` was ignored" in text for text in _collect_text(view.container))


async def test_pick_clear_and_cancel_emoji_buttons_drive_picker_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    latest = ServerConfig(server_id="1", fame_emoji_id="⭐")
    view = ConfigEditView(db=db, author_id=10, config=latest)
    enter_mock = AsyncMock()
    monkeypatch.setattr(view, "enter_emoji_picker", enter_mock)

    monkeypatch.setattr(controls_module, "authorize_admin_config", AsyncMock(return_value=latest))
    msg = SimpleNamespace(id=555)
    pick_interaction = _make_interaction(message=msg)
    await view.fame_emoji_button.callback(pick_interaction)  # type: ignore[arg-type]

    assert view.message is msg
    enter_mock.assert_awaited_once_with(field="fame", interaction=pick_interaction)

    # ClearPendingEmojiButton no-ops if no pending field (when mounted in picker layout).
    clear_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "clear_fame_emoji", clear_mock)
    view.render_picker_layout(field="fame", guild=None)
    await view.clear_emoji_button.callback(_make_interaction())  # type: ignore[arg-type]
    clear_mock.assert_not_awaited()

    view.pending_emoji_field = "fame"
    view.render_picker_layout(field="fame", guild=None)
    cleared = ServerConfig(server_id="1", fame_emoji_id=None)
    monkeypatch.setattr(controls_module, "clear_fame_emoji", AsyncMock(return_value=cleared))
    clear_interaction = _make_interaction()
    await view.clear_emoji_button.callback(clear_interaction)  # type: ignore[arg-type]

    assert view.pending_emoji_field is None
    assert view.config.fame_emoji_id is None
    assert any("Cleared the **fame** reaction emoji." in text for text in _collect_text(view.container))
    clear_interaction.response.edit_message.assert_awaited_once_with(view=view)

    view.pending_emoji_field = "defame"
    view.render_picker_layout(field="defame", guild=None)
    monkeypatch.setattr(controls_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    cancel_interaction = _make_interaction()
    await view.cancel_emoji_button.callback(cancel_interaction)  # type: ignore[arg-type]

    assert view.pending_emoji_field is None
    assert any("Cancelled emoji selection." in text for text in _collect_text(view.container))
    cancel_interaction.response.edit_message.assert_awaited_once_with(view=view)


async def test_reset_all_and_done_editing_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    db = MagicMock()
    config = ServerConfig(server_id="1", fame_emoji_id="⭐")
    view = ConfigEditView(db=db, author_id=10, config=config)

    monkeypatch.setattr(controls_module, "authorize_admin_config", AsyncMock(return_value=config))
    monkeypatch.setattr(controls_module, "ensure_not_self_lockout", MagicMock(side_effect=SelfLockoutError()))
    notice_mock = AsyncMock()
    monkeypatch.setattr(controls_module, "send_ephemeral_notice", notice_mock)

    await view.reset_button.callback(_make_interaction())  # type: ignore[arg-type]
    notice_mock.assert_awaited_once()

    monkeypatch.setattr(controls_module, "ensure_not_self_lockout", MagicMock())
    reset_interaction = _make_interaction()
    await view.reset_button.callback(reset_interaction)  # type: ignore[arg-type]

    reset_interaction.response.send_message.assert_awaited_once()
    send_kwargs = reset_interaction.response.send_message.call_args.kwargs
    assert send_kwargs["ephemeral"] is True
    assert send_kwargs["view"].message.id == 777

    view.pending_emoji_field = "fame"
    monkeypatch.setattr(controls_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    done_interaction = _make_interaction()
    await view.done_button.callback(done_interaction)  # type: ignore[arg-type]

    assert view.pending_emoji_field is None
    assert view.is_finished() is True
    assert view.done_button.disabled is True
    assert view.color_select.disabled is True
    texts = _collect_text(view.container)
    assert any("Server Configuration (Closed)" in text for text in texts)
    assert any("Finished editing server configuration." in text for text in texts)
    done_interaction.response.edit_message.assert_awaited_once_with(view=view)
