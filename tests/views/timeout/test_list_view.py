from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from db.models import UserTimeout
from views.common import ViewContext
from views.timeout import list_view as timeout_list_module
from views.timeout.list_view import TimeoutListView


def _make_timeouts(count: int) -> list[UserTimeout]:
    base = datetime(2025, 5, 1, 12, 0, tzinfo=UTC)
    return [
        UserTimeout(
            server_id="1", user_id=str(100 + idx), moderator_id="999", expires_at=base + timedelta(hours=idx + 1)
        )
        for idx in range(count)
    ]


def _make_interaction() -> SimpleNamespace:
    return SimpleNamespace(
        response=SimpleNamespace(
            edit_message=AsyncMock(),
            defer=AsyncMock(),
        )
    )


async def test_timeout_list_view_validates_page_size_and_tracks_page_state() -> None:
    db = MagicMock()
    with pytest.raises(ValueError, match="page_size must be positive"):
        TimeoutListView(
            view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
            timeouts=[],
            page_size=0,
        )

    view = TimeoutListView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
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
    db = MagicMock()
    view = TimeoutListView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
        timeouts=_make_timeouts(4),
        page_size=2,
    )

    monkeypatch.setattr(timeout_list_module, "authorize_admin_interaction", AsyncMock(return_value=False))
    denied_interaction = _make_interaction()
    await view.next_button.callback(denied_interaction)  # type: ignore[arg-type]
    assert view.page == 0
    denied_interaction.response.edit_message.assert_not_awaited()

    monkeypatch.setattr(timeout_list_module, "authorize_admin_interaction", AsyncMock(return_value=True))
    next_interaction = _make_interaction()
    await view.next_button.callback(next_interaction)  # type: ignore[arg-type]
    assert view.page == 1
    assert view.prev_button.disabled is False
    assert view.next_button.disabled is True
    next_interaction.response.edit_message.assert_awaited_once()
    assert next_interaction.response.edit_message.call_args.kwargs["view"] is view

    # Edge click where page would stay unchanged defers cleanly.
    edge_interaction = _make_interaction()
    await view.next_button.callback(edge_interaction)  # type: ignore[arg-type]
    edge_interaction.response.defer.assert_awaited_once_with()
    edge_interaction.response.edit_message.assert_not_awaited()

    prev_interaction = _make_interaction()
    await view.prev_button.callback(prev_interaction)  # type: ignore[arg-type]
    assert view.page == 0
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False
    prev_interaction.response.edit_message.assert_awaited_once()


async def test_on_timeout_disables_buttons_and_tolerates_discord_edit_errors() -> None:
    db = MagicMock()
    view = TimeoutListView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
        timeouts=_make_timeouts(3),
        page_size=2,
    )
    await view.on_timeout()
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True

    message = SimpleNamespace(id=555, edit=AsyncMock())
    view2 = TimeoutListView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
        timeouts=_make_timeouts(3),
        page_size=2,
    )
    view2.message = message  # type: ignore[assignment]
    await view2.on_timeout()
    assert view2.prev_button.disabled is True
    assert view2.next_button.disabled is True
    message.edit.assert_awaited_once_with(view=view2)

    not_found = discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    message.edit = AsyncMock(side_effect=not_found)
    await view2.on_timeout()
