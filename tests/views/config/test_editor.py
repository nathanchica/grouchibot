import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from db.constants import EmbedColor
from db.models import ServerConfig
from services.common import UserAccessRestriction
from services.config.actions import EmojiPickerReactionOutcome
from services.config.errors import ConfigSaveError, InvalidEmojiInputError
from utils.constants import ADMIN_PERMISSION_ERROR, CONFIG_LOAD_ERROR, GENERIC_ERROR
from views.common import BLOCKED_ROLE_NOTICE, format_timeout_notice
from views.config import editor as editor_module
from views.config.editor import ConfigEditView
from views.config.formatting import CONFIG_SAVE_ERROR


def _make_interaction(*, guild: object | None = None, client: object | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        guild=guild,
        client=client,
        response=SimpleNamespace(
            edit_message=AsyncMock(),
            send_message=AsyncMock(),
        ),
    )


def _make_payload(
    *,
    message_id: int = 500,
    user_id: int = 10,
    emoji: object | None = None,
    member: object | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        message_id=message_id,
        user_id=user_id,
        emoji=emoji or SimpleNamespace(id=None, name="⭐", is_custom_emoji=lambda: False),
        member=member,
    )


def _collect_text(item: object) -> list[str]:
    if isinstance(item, discord.ui.TextDisplay):
        return [item.content]
    texts: list[str] = []
    for child in getattr(item, "children", ()):
        texts.extend(_collect_text(child))
    return texts


async def test_enter_emoji_picker_requires_message_and_wait_for_capable_bot() -> None:
    db = MagicMock()
    view = ConfigEditView(db=db, author_id=10, config=ServerConfig(server_id="1"))
    interaction = _make_interaction(client=SimpleNamespace())

    await view.enter_emoji_picker(field="fame", interaction=interaction)  # type: ignore[arg-type]

    assert view.is_picking_emoji is False
    interaction.response.send_message.assert_awaited_once()
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True


async def test_emoji_picker_handles_retry_then_saved_reaction_and_cleans_up_reaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_role.return_value = None
    guild.get_emoji.return_value = None
    member = SimpleNamespace(id=10)
    message = SimpleNamespace(
        id=500,
        guild=guild,
        edit=AsyncMock(),
        remove_reaction=AsyncMock(),
    )
    bad_payload = _make_payload(message_id=500, user_id=10, member=member)
    good_payload = _make_payload(message_id=500, user_id=10, member=member)
    wait_for_mock = AsyncMock(side_effect=[bad_payload, good_payload])
    bot = SimpleNamespace(wait_for=wait_for_mock)

    initial = ServerConfig(server_id="1", fame_emoji_id=None)
    saved = ServerConfig(server_id="1", fame_emoji_id="⭐")
    process_mock = AsyncMock(
        side_effect=[
            EmojiPickerReactionOutcome(
                status="retry",
                config=initial,
                error=InvalidEmojiInputError(reason="external_emoji", raw_value="999"),
            ),
            EmojiPickerReactionOutcome(status="saved", config=saved),
        ]
    )
    monkeypatch.setattr(editor_module, "process_emoji_picker_reaction", process_mock)

    view = ConfigEditView(db=db, author_id=10, config=initial, guild=guild, bot=bot, reaction_timeout=15)  # type: ignore[arg-type]
    view.message = message  # type: ignore[assignment]
    interaction = _make_interaction(guild=guild, client=bot)

    await view.enter_emoji_picker(field="fame", interaction=interaction)  # type: ignore[arg-type]
    assert view.pending_emoji_field == "fame"
    assert view.clear_emoji_button.disabled is True
    assert view._reaction_task is not None
    await view._reaction_task

    assert view.is_picking_emoji is False
    assert view.config is saved
    assert message.remove_reaction.await_count == 2
    assert message.edit.await_count == 2
    assert any("Updated the **fame** reaction emoji." in text for text in _collect_text(view.container))

    check = wait_for_mock.call_args_list[0].kwargs["check"]
    assert check(_make_payload(message_id=500, user_id=10)) is True
    assert check(_make_payload(message_id=500, user_id=99)) is False
    assert check(_make_payload(message_id=501, user_id=10)) is False


@pytest.mark.parametrize(
    ("outcome", "expected_note"),
    [
        (EmojiPickerReactionOutcome(status="load_error", is_db_error=True), GENERIC_ERROR),
        (EmojiPickerReactionOutcome(status="load_error", is_db_error=False), CONFIG_LOAD_ERROR),
        (
            EmojiPickerReactionOutcome(
                status="restricted",
                restriction=UserAccessRestriction(reason="timeout", expires_at=datetime(2025, 8, 1, 12, 0, tzinfo=UTC)),
            ),
            format_timeout_notice(expires_at=datetime(2025, 8, 1, 12, 0, tzinfo=UTC)),
        ),
        (
            EmojiPickerReactionOutcome(
                status="restricted",
                restriction=UserAccessRestriction(reason="blocked_role"),
            ),
            BLOCKED_ROLE_NOTICE,
        ),
        (EmojiPickerReactionOutcome(status="unauthorized"), ADMIN_PERMISSION_ERROR),
        (
            EmojiPickerReactionOutcome(
                status="save_error",
                is_db_error=True,
                error=ConfigSaveError(action="emoji", is_db_error=True),
            ),
            GENERIC_ERROR,
        ),
        (
            EmojiPickerReactionOutcome(
                status="save_error",
                is_db_error=False,
                error=ConfigSaveError(action="emoji", is_db_error=False),
            ),
            CONFIG_SAVE_ERROR,
        ),
    ],
)
async def test_emoji_picker_exits_with_expected_note_for_terminal_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    outcome: EmojiPickerReactionOutcome,
    expected_note: str,
) -> None:
    db = MagicMock()
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_role.return_value = None
    guild.get_emoji.return_value = None
    message = SimpleNamespace(
        id=500,
        guild=guild,
        edit=AsyncMock(),
        remove_reaction=AsyncMock(
            side_effect=discord.Forbidden(
                response=SimpleNamespace(status=403, reason="Forbidden"),  # type: ignore[arg-type]
                message="missing perms",
            )
        ),
    )
    bot = SimpleNamespace(wait_for=AsyncMock(return_value=_make_payload(member=SimpleNamespace(id=10))))
    monkeypatch.setattr(editor_module, "process_emoji_picker_reaction", AsyncMock(return_value=outcome))

    view = ConfigEditView(db=db, author_id=10, config=ServerConfig(server_id="1"), guild=guild, bot=bot)  # type: ignore[arg-type]
    view.message = message  # type: ignore[assignment]
    await view.enter_emoji_picker(field="defame", interaction=_make_interaction(guild=guild, client=bot))  # type: ignore[arg-type]
    assert view._reaction_task is not None
    await view._reaction_task

    assert view.is_picking_emoji is False
    assert any(expected_note in text for text in _collect_text(view.container))
    message.edit.assert_awaited_once_with(view=view)


async def test_emoji_picker_handles_timeout_and_resolves_member_fallbacks() -> None:
    db = MagicMock()
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild._state = MagicMock()
    guild._state.intents = discord.Intents.default()
    guild.get_role.return_value = None
    guild.get_emoji.return_value = None
    stale_member = SimpleNamespace(id=10)
    fetched_member = SimpleNamespace(id=10)
    guild.get_member.return_value = stale_member
    guild.fetch_member = AsyncMock(return_value=fetched_member)

    message = SimpleNamespace(id=500, guild=guild, edit=AsyncMock())
    bot = SimpleNamespace(wait_for=AsyncMock(side_effect=TimeoutError()))
    view = ConfigEditView(db=db, author_id=10, config=ServerConfig(server_id="1"), guild=guild, bot=bot)  # type: ignore[arg-type]
    view.message = message  # type: ignore[assignment]

    # Without Server Members intent, ignores stale guild.get_member cache and fetches fresh member.
    resolved = await view._resolve_reaction_member(guild=guild, payload=_make_payload(member=None))  # type: ignore[arg-type]
    assert resolved is fetched_member
    guild.get_member.assert_not_called()
    guild.fetch_member.assert_awaited_once_with(10)

    # With Server Members intent enabled, uses live guild.get_member without REST fetch.
    guild._state.intents = discord.Intents(members=True)
    guild.fetch_member.reset_mock()
    resolved_cached = await view._resolve_reaction_member(guild=guild, payload=_make_payload(member=None))  # type: ignore[arg-type]
    assert resolved_cached is stale_member
    guild.get_member.assert_called_once_with(10)
    guild.fetch_member.assert_not_awaited()

    await view.enter_emoji_picker(field="fame", interaction=_make_interaction(guild=guild, client=bot))  # type: ignore[arg-type]
    assert view._reaction_task is not None
    await view._reaction_task

    assert view.is_picking_emoji is False
    assert any("Timed out waiting for a reaction." in text for text in _collect_text(view.container))
    message.edit.assert_awaited_once_with(view=view)


async def test_handle_reset_confirmed_and_on_timeout_clean_up_and_edit_message() -> None:
    db = MagicMock()
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_role.return_value = None
    guild.get_emoji.return_value = None
    message = SimpleNamespace(id=500, guild=guild, edit=AsyncMock())
    bot = SimpleNamespace(wait_for=AsyncMock(side_effect=lambda *args, **kwargs: asyncio.Future()))

    initial = ServerConfig(
        server_id="1",
        embed_color=EmbedColor.RED,
        admin_role_ids=["111"],
        blocked_role_ids=["222"],
        fame_emoji_id="⭐",
    )
    view = ConfigEditView(db=db, author_id=10, config=initial, guild=guild, bot=bot)  # type: ignore[arg-type]
    assert view.total_children_count <= 40
    assert any("**Blocked Roles**" in text for text in _collect_text(view.container))
    view.message = message  # type: ignore[assignment]

    defaults = ServerConfig(server_id="1")
    await view.handle_reset_confirmed(defaults)
    assert view.config is defaults
    assert view.blocked_roles_select.default_values == []
    assert any("All settings reset to defaults." in text for text in _collect_text(view.container))
    message.edit.assert_awaited_once_with(view=view)

    await view.enter_emoji_picker(field="defame", interaction=_make_interaction(guild=guild, client=bot))  # type: ignore[arg-type]
    reaction_task = view._reaction_task
    assert reaction_task is not None

    await view.on_timeout()
    await asyncio.sleep(0)

    assert reaction_task.cancelled()
    assert view.is_picking_emoji is False
    assert view.color_select.disabled is True
    assert view.roles_select.disabled is True
    assert view.blocked_roles_select.disabled is True
    assert view.done_button.disabled is True
    assert view.cancel_emoji_button.disabled is True
    assert any("Server Configuration Editor (Timed Out)" in text for text in _collect_text(view.container))
