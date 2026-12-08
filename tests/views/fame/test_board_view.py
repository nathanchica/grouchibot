from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from db.errors import DatabaseUnavailableError
from db.fame import FameBoardEntry, FameBoardPage
from utils.constants import GENERIC_ERROR
from views.common import ViewContext
from views.fame import board_view as board_view_module
from views.fame.board_view import FameBoardView


def _make_board_page(*, page: int = 0, page_size: int = 2, total_count: int = 4) -> FameBoardPage:
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    entries = tuple(
        FameBoardEntry(user_id=str(100 + page * page_size + idx), total_fame=10 - idx, delta_7d=2)
        for idx in range(page_size)
    )
    return FameBoardPage(
        entries=entries,
        page=page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


def _make_interaction(*, guild_id: int = 1) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, name="Test Guild", icon=None)
    return SimpleNamespace(
        guild=guild,
        client=SimpleNamespace(),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


async def test_fame_board_view_validates_page_size_and_renders_embed() -> None:
    db = MagicMock()
    with pytest.raises(ValueError, match="page_size must be positive"):
        FameBoardView(
            view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
            board_page=FameBoardPage(entries=(), page=0, page_size=0, total_count=0, total_pages=1),
        )

    view = FameBoardView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
        board_page=_make_board_page(page=0, page_size=2, total_count=3),
        display_names={"100": "Alice"},
    )
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False
    embed = view.build_current_embed()
    assert embed.footer.text == "Page 1 of 2 • 3 users"


async def test_fame_board_pagination_requires_caller_and_loads_next_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    page0 = _make_board_page(page=0, page_size=2, total_count=4)
    page1 = _make_board_page(page=1, page_size=2, total_count=4)
    view = FameBoardView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
        board_page=page0,
        display_names={"100": "Alice", "101": "Bob"},
    )

    monkeypatch.setattr(board_view_module, "authorize_caller_interaction", AsyncMock(return_value=False))
    get_page_mock = AsyncMock(return_value=page1)
    monkeypatch.setattr(board_view_module, "get_server_fame_board_page", get_page_mock)

    denied = _make_interaction()
    await view.next_button.callback(denied)  # type: ignore[arg-type]
    denied.response.defer.assert_not_awaited()
    get_page_mock.assert_not_awaited()

    monkeypatch.setattr(board_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    resolve_names_mock = AsyncMock(return_value={"102": "Carol", "103": "Dave"})
    monkeypatch.setattr(board_view_module, "resolve_display_names", resolve_names_mock)

    next_interaction = _make_interaction()
    await view.next_button.callback(next_interaction)  # type: ignore[arg-type]

    assert view.page == 1
    assert view.guild is next_interaction.guild
    assert view.prev_button.disabled is False
    assert view.next_button.disabled is True
    assert view.display_names == {"100": "Alice", "101": "Bob", "102": "Carol", "103": "Dave"}
    get_page_mock.assert_awaited_once_with(db=db, server_id="1", page=1, page_size=2)
    next_interaction.response.defer.assert_awaited_once_with()
    next_interaction.edit_original_response.assert_awaited_once()

    # Clicking next while already on the last page defers cleanly without fetching.
    edge_interaction = _make_interaction()
    await view.next_button.callback(edge_interaction)  # type: ignore[arg-type]
    edge_interaction.response.defer.assert_awaited_once_with()
    assert get_page_mock.await_count == 1


async def test_fame_board_pagination_handles_db_error_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    page0 = _make_board_page(page=0, page_size=2, total_count=4)
    view = FameBoardView(
        view_ctx=ViewContext(db=db, author_id=10, embed_color=0x112233),
        board_page=page0,
    )

    monkeypatch.setattr(board_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    monkeypatch.setattr(
        board_view_module,
        "get_server_fame_board_page",
        AsyncMock(side_effect=DatabaseUnavailableError("down")),
    )
    notice_mock = AsyncMock()
    monkeypatch.setattr(board_view_module, "send_ephemeral_notice", notice_mock)

    interaction = _make_interaction()
    await view.next_button.callback(interaction)  # type: ignore[arg-type]

    assert view.page == 0
    notice_mock.assert_awaited_once_with(interaction=interaction, message=GENERIC_ERROR)
    interaction.edit_original_response.assert_not_awaited()

    message = SimpleNamespace(id=555, edit=AsyncMock())
    view.message = message  # type: ignore[assignment]
    await view.on_timeout()
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True
    message.edit.assert_awaited_once_with(view=view)

    message.edit = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    await view.on_timeout()


async def test_fame_board_pagination_uses_postgres_loader_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data.common.errors import DatabaseUnavailableError as PgDatabaseUnavailableError
    from utils.experimentation import FeatureFlag

    monkeypatch.setenv(FeatureFlag.USE_POSTGRES.value, "true")

    page0 = _make_board_page(page=0, page_size=2, total_count=4)
    page1 = _make_board_page(page=1, page_size=2, total_count=4)
    view = FameBoardView(
        view_ctx=ViewContext(db=None, author_id=10, embed_color=0x112233),
        board_page=page0,
    )

    monkeypatch.setattr(board_view_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    load_page_mock = AsyncMock(return_value=page1)
    monkeypatch.setattr(board_view_module, "load_server_fame_board_page", load_page_mock)
    monkeypatch.setattr(
        board_view_module,
        "resolve_display_names",
        AsyncMock(return_value={"102": "Carol", "103": "Dave"}),
    )

    interaction = _make_interaction()
    await view.next_button.callback(interaction)  # type: ignore[arg-type]
    assert view.page == 1
    load_page_mock.assert_awaited_once()

    monkeypatch.setattr(
        board_view_module,
        "load_server_fame_board_page",
        AsyncMock(side_effect=PgDatabaseUnavailableError("pg down")),
    )
    notice_mock = AsyncMock()
    monkeypatch.setattr(board_view_module, "send_ephemeral_notice", notice_mock)
    err_interaction = _make_interaction()
    await view.prev_button.callback(err_interaction)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=err_interaction, message=GENERIC_ERROR)
