import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from data.fame.types import UserFameTotalEntry, UserFameTotalsPage
from services.errors import DatabaseUnavailableError
from utils.constants import GENERIC_ERROR
from utils.user import ResolvedUserProfile
from views.common import ViewContext
from views.fame import board_view as board_view_module
from views.fame.board_image import FameBoardPayload
from views.fame.board_view import FameBoardView
from views.fame.formatting import build_fame_board_table_embed


def _make_board_page(*, page: int = 0, page_size: int = 2, total_count: int = 4) -> UserFameTotalsPage:
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    entries = tuple(
        UserFameTotalEntry(user_id=100 + page * page_size + idx, total_fame=10 - idx, delta=2)
        for idx in range(page_size)
    )
    return UserFameTotalsPage(
        entries=entries,
        page=page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
    )


def _make_interaction(*, guild_id: int = 1) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id, name="Test Guild", icon=None)
    response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        client=SimpleNamespace(),
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


async def _defer_auth_ok(*, interaction: object, **_kwargs: object) -> bool:
    await interaction.response.defer()  # type: ignore[attr-defined]
    return True


async def test_fame_board_view_validates_page_size_and_builds_current_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="page_size must be positive"):
        FameBoardView(
            view_ctx=ViewContext(author_id=10, embed_color=0x112233),
            board_page=UserFameTotalsPage(entries=(), page=0, page_size=0, total_count=0, total_pages=1),
        )

    profiles = {"100": ResolvedUserProfile(display_name="Alice")}
    view = FameBoardView(
        view_ctx=ViewContext(author_id=10, embed_color=0x112233),
        board_page=_make_board_page(page=0, page_size=2, total_count=3),
        profiles=profiles,
    )
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is False

    fake_file = discord.File(io.BytesIO(b"png"), filename="fame_board_p1.png")
    build_payload_mock = AsyncMock(return_value=FameBoardPayload(embed=None, file=fake_file))
    monkeypatch.setattr(board_view_module, "build_fame_board_payload", build_payload_mock)

    payload = await view.build_current_payload()
    assert payload.embed is None
    assert payload.file is fake_file
    build_payload_mock.assert_awaited_once_with(
        board_page=view.board_page,
        profiles=profiles,
        embed_color=0x112233,
        guild=None,
        render_seq=0,
    )


async def test_fame_board_pagination_requires_caller_and_loads_next_page_with_cache_busting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page0 = _make_board_page(page=0, page_size=2, total_count=4)
    page1 = _make_board_page(page=1, page_size=2, total_count=4)
    alice = ResolvedUserProfile(display_name="Alice")
    bob = ResolvedUserProfile(display_name="Bob")
    carol = ResolvedUserProfile(display_name="Carol")
    dave = ResolvedUserProfile(display_name="Dave")

    view = FameBoardView(
        view_ctx=ViewContext(author_id=10, embed_color=0x112233),
        board_page=page0,
        profiles={"100": alice, "101": bob},
    )

    monkeypatch.setattr(board_view_module, "defer_and_authorize_caller_interaction", AsyncMock(return_value=False))
    load_page_mock = AsyncMock(return_value=page1)
    monkeypatch.setattr(board_view_module, "load_server_fame_board_page", load_page_mock)

    denied = _make_interaction()
    await view.next_button.callback(denied)  # type: ignore[arg-type]
    denied.response.defer.assert_not_awaited()
    load_page_mock.assert_not_awaited()

    monkeypatch.setattr(
        board_view_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok)
    )
    resolve_profiles_mock = AsyncMock(return_value={"102": carol, "103": dave})
    monkeypatch.setattr(board_view_module, "resolve_user_profiles", resolve_profiles_mock)

    next_file = discord.File(io.BytesIO(b"png2"), filename="fame_board_p2_1.png")
    fallback_embed = build_fame_board_table_embed(
        entries=page0.entries,
        display_names={"100": "Alice", "101": "Bob"},
        embed_color=0x112233,
        page=0,
        page_size=2,
        total_count=4,
    )
    payload_mock = AsyncMock(
        side_effect=[
            FameBoardPayload(embed=None, file=next_file),
            FameBoardPayload(embed=fallback_embed, file=None),
        ]
    )
    monkeypatch.setattr(board_view_module, "build_fame_board_payload", payload_mock)

    next_interaction = _make_interaction()
    await view.next_button.callback(next_interaction)  # type: ignore[arg-type]

    assert view.page == 1
    assert view.guild is next_interaction.guild
    assert view.prev_button.disabled is False
    assert view.next_button.disabled is True
    assert view.profiles == {"100": alice, "101": bob, "102": carol, "103": dave}
    load_page_mock.assert_awaited_once_with(server_id=1, page=1, page_size=2, curr_time=None)
    next_interaction.response.defer.assert_awaited_once_with()
    assert payload_mock.await_args_list[0].kwargs["render_seq"] == 1
    next_interaction.edit_original_response.assert_awaited_once_with(
        embed=None,
        attachments=[next_file],
        view=view,
    )

    # Clicking next while already on the last page defers cleanly without fetching.
    edge_interaction = _make_interaction()
    await view.next_button.callback(edge_interaction)  # type: ignore[arg-type]
    edge_interaction.response.defer.assert_awaited_once_with()
    assert load_page_mock.await_count == 1

    # Clicking prev on fallback (file=None) passes attachments=[] to clear old image
    load_page_mock.return_value = page0
    resolve_profiles_mock.return_value = {"100": alice, "101": bob}
    prev_interaction = _make_interaction()
    await view.prev_button.callback(prev_interaction)  # type: ignore[arg-type]
    assert payload_mock.await_args_list[1].kwargs["render_seq"] == 2
    prev_interaction.edit_original_response.assert_awaited_once_with(
        embed=fallback_embed,
        attachments=[],
        view=view,
    )


async def test_fame_board_pagination_handles_db_error_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page0 = _make_board_page(page=0, page_size=2, total_count=4)
    view = FameBoardView(
        view_ctx=ViewContext(author_id=10, embed_color=0x112233),
        board_page=page0,
    )

    monkeypatch.setattr(
        board_view_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok)
    )
    monkeypatch.setattr(
        board_view_module,
        "load_server_fame_board_page",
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


async def test_fame_board_on_timeout_serializes_with_inflight_pagination_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page0 = _make_board_page(page=0, page_size=2, total_count=4)
    page1 = _make_board_page(page=1, page_size=2, total_count=4)
    view = FameBoardView(
        view_ctx=ViewContext(author_id=10, embed_color=0x112233),
        board_page=page0,
    )

    events: list[str] = []
    edit_started = asyncio.Event()
    allow_edit_finish = asyncio.Event()

    async def slow_edit_original_response(**kwargs: object) -> None:
        del kwargs
        events.append("pagination_edit_start")
        edit_started.set()
        await allow_edit_finish.wait()
        events.append("pagination_edit_end")

    async def record_timeout_edit(**kwargs: object) -> None:
        del kwargs
        events.append("timeout_edit")

    interaction = _make_interaction()
    interaction.edit_original_response = AsyncMock(side_effect=slow_edit_original_response)
    message = SimpleNamespace(id=555, edit=AsyncMock(side_effect=record_timeout_edit))
    view.message = message  # type: ignore[assignment]

    monkeypatch.setattr(
        board_view_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok)
    )
    monkeypatch.setattr(board_view_module, "load_server_fame_board_page", AsyncMock(return_value=page1))
    monkeypatch.setattr(
        board_view_module,
        "resolve_user_profiles",
        AsyncMock(return_value={"102": ResolvedUserProfile(display_name="Carol")}),
    )
    next_file = discord.File(io.BytesIO(b"png2"), filename="fame_board_p2_1.png")
    monkeypatch.setattr(
        board_view_module,
        "build_fame_board_payload",
        AsyncMock(return_value=FameBoardPayload(embed=None, file=next_file)),
    )

    page_task = asyncio.create_task(view.next_button.callback(interaction))  # type: ignore[arg-type]
    await edit_started.wait()
    timeout_task = asyncio.create_task(view.on_timeout())
    await asyncio.sleep(0)

    # Timeout edit is blocked on _page_lock until the in-flight pagination edit finishes.
    assert events == ["pagination_edit_start"]
    allow_edit_finish.set()
    await asyncio.gather(page_task, timeout_task)

    assert events == ["pagination_edit_start", "pagination_edit_end", "timeout_edit"]
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True
