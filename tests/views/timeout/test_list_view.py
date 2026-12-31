from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from data.timeout.models import UserTimeout
from tests.factories import make_user_timeout
from tests.views.helpers import make_mock_message, make_view_interaction
from views.context import ViewContext
from views.timeout import list_view as timeout_list_module
from views.timeout.list_view import TimeoutListView


def _make_timeouts(count: int) -> list[UserTimeout]:
    base = datetime(2025, 5, 1, 12, 0, tzinfo=UTC)
    return [
        make_user_timeout(server_id=1, user_id=100 + idx, moderator_id=999, expires_at=base + timedelta(hours=idx + 1))
        for idx in range(count)
    ]


async def test_timeout_list_view_validates_page_size_and_tracks_page_state() -> None:
    with pytest.raises(ValueError, match="page_size must be positive"):
        TimeoutListView(
            view_ctx=ViewContext(author_id=10, embed_color=0x112233),
            timeouts=[],
            page_size=0,
        )

    view = TimeoutListView(
        view_ctx=ViewContext(author_id=10, embed_color=0x112233),
        timeouts=_make_timeouts(5),
        page_size=2,
    )
    assert view.total_pages == 3
    assert view.page == 0
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False

    view.set_page(page=99)
    assert view.page == 2
    assert view.prev_button.disabled is False
    assert view.next_button.disabled is True

    embed = view.build_current_embed()
    assert embed.footer.text == "Page 3 of 3 • 5 active timeouts"

    view.set_page(page=-1)
    assert view.page == 0
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False


async def test_pagination_buttons_require_authorization_and_update_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    view = TimeoutListView(
        view_ctx=ViewContext(author_id=10, embed_color=0x112233),
        timeouts=_make_timeouts(4),
        page_size=2,
    )

    monkeypatch.setattr(timeout_list_module, "authorize_admin_interaction", AsyncMock(return_value=False))
    denied_interaction = make_view_interaction()
    await view.next_button.callback(denied_interaction)
    assert view.page == 0
    denied_interaction.response.edit_message.assert_not_awaited()

    monkeypatch.setattr(timeout_list_module, "authorize_admin_interaction", AsyncMock(return_value=True))
    next_interaction = make_view_interaction()
    await view.next_button.callback(next_interaction)
    assert view.page == 1
    assert view.prev_button.disabled is False
    assert view.next_button.disabled is True
    next_interaction.response.edit_message.assert_awaited_once()
    assert next_interaction.response.edit_message.call_args.kwargs["view"] is view

    # Edge click where page would stay unchanged defers cleanly.
    edge_interaction = make_view_interaction()
    await view.next_button.callback(edge_interaction)
    edge_interaction.response.defer.assert_awaited_once_with()
    edge_interaction.response.edit_message.assert_not_awaited()

    prev_interaction = make_view_interaction()
    await view.prev_button.callback(prev_interaction)
    assert view.page == 0
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False
    prev_interaction.response.edit_message.assert_awaited_once()

    # Timeout disables all buttons and updates bound message, swallowing NotFound.
    message = make_mock_message(message_id=555)
    view.message = message
    await view.on_timeout()
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True
    message.edit.assert_awaited_once_with(view=view)

    message.edit = AsyncMock(
        side_effect=discord.NotFound(response=MagicMock(status=404, reason="Not Found"), message="gone")
    )
    await view.on_timeout()
