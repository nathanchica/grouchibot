import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from domain.server_config.constants import EmbedColor
from domain.server_config.errors import ServerConfigError
from services.common import BlockedRoleRestriction, TimeoutRestriction
from services.server_config.actions import EmojiPickerReactionOutcome
from tests.factories import make_server_config
from tests.views.helpers import make_mock_message, make_view_interaction
from utils.constants import ADMIN_PERMISSION_ERROR, BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR, SERVER_CONFIG_LOAD_ERROR
from views.context import ViewContext
from views.formatting import format_timeout_notice
from views.server_config import editor as editor_module
from views.server_config.editor import ServerConfigEditView
from views.server_config.formatting import SERVER_CONFIG_SAVE_ERROR


def _make_payload(
    *,
    message_id: int = 500,
    user_id: int = 10,
    emoji: object | None = None,
    member: object | None = None,
) -> MagicMock:
    payload = MagicMock(spec=discord.RawReactionActionEvent)
    payload.message_id = message_id
    payload.user_id = user_id
    payload.emoji = emoji or SimpleNamespace(id=None, name="⭐", is_custom_emoji=lambda: False)
    payload.member = member
    return payload


def _make_bot(*, wait_for: AsyncMock) -> MagicMock:
    bot = MagicMock(spec=discord.Client)
    bot.wait_for = wait_for
    return bot


def _collect_text(item: object) -> list[str]:
    if isinstance(item, discord.ui.TextDisplay):
        return [item.content]
    texts: list[str] = []
    for child in getattr(item, "children", ()):
        texts.extend(_collect_text(child))
    return texts


async def test_enter_emoji_picker_requires_message_and_wait_for_capable_bot() -> None:
    config = make_server_config(server_id=1)
    view = ServerConfigEditView(
        view_ctx=ViewContext(author_id=10, embed_color=config.embed_color.hex_value),
        config=config,
    )
    interaction = make_view_interaction(guild=None, client=SimpleNamespace())

    await view.enter_emoji_picker(field="fame", interaction=interaction)

    assert view.is_picking_emoji is False
    interaction.response.send_message.assert_awaited_once()
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True


async def test_emoji_picker_handles_retry_then_saved_reaction_and_cleans_up_reaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_role.return_value = None
    guild.get_emoji.return_value = None
    member = SimpleNamespace(id=10)
    message = make_mock_message(guild=guild, remove_reaction=AsyncMock())
    bad_payload = _make_payload(message_id=500, user_id=10, member=member)
    good_payload = _make_payload(message_id=500, user_id=10, member=member)
    wait_for_mock = AsyncMock(side_effect=[bad_payload, good_payload])
    bot = _make_bot(wait_for=wait_for_mock)

    initial = make_server_config(server_id=1, fame_emoji_id=None)
    saved = make_server_config(server_id=1, fame_emoji_id="⭐")
    process_mock = AsyncMock(
        side_effect=[
            EmojiPickerReactionOutcome(
                status="retry",
                config=initial,
                error=ServerConfigError.emoji_external(raw_value="999"),
            ),
            EmojiPickerReactionOutcome(status="saved", config=saved),
        ]
    )
    monkeypatch.setattr(editor_module, "process_emoji_picker_reaction", process_mock)

    view = ServerConfigEditView(
        view_ctx=ViewContext(
            author_id=10,
            guild=guild,
            bot=bot,
            embed_color=initial.embed_color.hex_value,
        ),
        config=initial,
        reaction_timeout=15,
    )
    view.message = message
    interaction = make_view_interaction(guild=guild, client=bot)

    await view.enter_emoji_picker(field="fame", interaction=interaction)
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
        (EmojiPickerReactionOutcome(status="load_error", is_db_error=False), SERVER_CONFIG_LOAD_ERROR),
        (
            EmojiPickerReactionOutcome(
                status="restricted",
                restriction=TimeoutRestriction(expires_at=datetime(2025, 8, 1, 12, 0, tzinfo=UTC)),
            ),
            format_timeout_notice(expires_at=datetime(2025, 8, 1, 12, 0, tzinfo=UTC)),
        ),
        (
            EmojiPickerReactionOutcome(
                status="restricted",
                restriction=BlockedRoleRestriction(),
            ),
            BOT_ACCESS_DENIED_ERROR,
        ),
        (EmojiPickerReactionOutcome(status="unauthorized"), ADMIN_PERMISSION_ERROR),
        (EmojiPickerReactionOutcome(status="save_error", is_db_error=True), GENERIC_ERROR),
        (EmojiPickerReactionOutcome(status="save_error", is_db_error=False), SERVER_CONFIG_SAVE_ERROR),
    ],
)
async def test_emoji_picker_exits_with_expected_note_for_terminal_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    outcome: EmojiPickerReactionOutcome,
    expected_note: str,
) -> None:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_role.return_value = None
    guild.get_emoji.return_value = None
    message = make_mock_message(
        guild=guild,
        remove_reaction=AsyncMock(
            side_effect=discord.Forbidden(
                response=MagicMock(status=403, reason="Forbidden"),
                message="missing perms",
            )
        ),
    )
    bot = _make_bot(wait_for=AsyncMock(return_value=_make_payload(member=SimpleNamespace(id=10))))
    monkeypatch.setattr(editor_module, "process_emoji_picker_reaction", AsyncMock(return_value=outcome))

    config = make_server_config(server_id=1)
    view = ServerConfigEditView(
        view_ctx=ViewContext(
            author_id=10,
            guild=guild,
            bot=bot,
            embed_color=config.embed_color.hex_value,
        ),
        config=config,
    )
    view.message = message
    await view.enter_emoji_picker(field="defame", interaction=make_view_interaction(guild=guild, client=bot))
    assert view._reaction_task is not None
    await view._reaction_task

    assert view.is_picking_emoji is False
    assert any(expected_note in text for text in _collect_text(view.container))
    assert message.edit.await_count == 1
    assert message.edit.call_args.kwargs["view"] is view
    assert message.edit.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}


async def test_emoji_picker_handles_timeout_and_resolves_member_fallbacks() -> None:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_role.return_value = None
    guild.get_emoji.return_value = None
    fetched_member = MagicMock(spec=discord.Member)
    fetched_member.id = 10
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(return_value=fetched_member)

    message = make_mock_message(guild=guild)
    bot = _make_bot(wait_for=AsyncMock(side_effect=TimeoutError()))
    config = make_server_config(server_id=1)
    view = ServerConfigEditView(
        view_ctx=ViewContext(
            author_id=10,
            guild=guild,
            bot=bot,
            embed_color=config.embed_color.hex_value,
        ),
        config=config,
    )
    view.message = message

    resolved = await view._resolve_reaction_member(guild=guild, payload=_make_payload(member=None))
    assert resolved is fetched_member

    await view.enter_emoji_picker(field="fame", interaction=make_view_interaction(guild=guild, client=bot))
    assert view._reaction_task is not None
    await view._reaction_task

    assert view.is_picking_emoji is False
    assert any("Timed out waiting for a reaction." in text for text in _collect_text(view.container))
    assert message.edit.await_count == 1
    assert message.edit.call_args.kwargs["view"] is view
    assert message.edit.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}


async def test_handle_reset_confirmed_and_on_timeout_clean_up_and_edit_message() -> None:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_role.return_value = None
    guild.get_emoji.return_value = None
    message = make_mock_message(guild=guild)
    bot = _make_bot(wait_for=AsyncMock(side_effect=lambda *args, **kwargs: asyncio.Future()))

    initial = make_server_config(server_id=1, embed_color=EmbedColor.RED, fame_emoji_id="⭐")
    view = ServerConfigEditView(
        view_ctx=ViewContext(
            author_id=10,
            guild=guild,
            bot=bot,
            embed_color=initial.embed_color.hex_value,
        ),
        config=initial,
    )
    view.message = message

    defaults = make_server_config(server_id=1)
    await view.handle_reset_confirmed(defaults)
    assert view.config is defaults
    assert any("All settings reset to defaults." in text for text in _collect_text(view.container))
    assert message.edit.await_count == 1
    assert message.edit.call_args.kwargs["view"] is view
    assert message.edit.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []}

    await view.enter_emoji_picker(field="defame", interaction=make_view_interaction(guild=guild, client=bot))
    reaction_task = view._reaction_task
    assert reaction_task is not None

    await view.on_timeout()
    await asyncio.sleep(0)

    assert reaction_task.cancelled()
    assert view.is_picking_emoji is False
    assert view.color_select.disabled is True
    assert view.roles_select.disabled is True
    assert view.blocked_roles_select.disabled is True
    assert view.party_divider_role_select.disabled is True
    assert view.done_button.disabled is True
    assert view.cancel_emoji_button.disabled is True
    assert any("Server Configuration Editor (Timed Out)" in text for text in _collect_text(view.container))
