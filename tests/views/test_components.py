import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from pydantic import ValidationError

from tests.views.helpers import make_view_interaction
from utils.constants import GENERIC_ERROR
from utils.interactions import DeferredNoticeMode
from views import components as components_views
from views.components import (
    MAX_DISCORD_ALLOWED_USER_MENTIONS,
    build_default_channel_values,
    build_default_role_values,
    build_paginated_card_items,
    build_user_allowed_mentions,
    edit_view_from_interaction,
    safe_edit_layout_view,
    send_modal_validation_error_notice,
)
from views.formatting import format_validation_error_messages


def test_build_default_channel_and_role_values() -> None:
    assert build_default_channel_values(channel_id=None) == []
    channel_defaults = build_default_channel_values(channel_id=777)
    assert len(channel_defaults) == 1
    assert channel_defaults[0].id == 777
    assert channel_defaults[0].type is discord.SelectDefaultValueType.channel

    guild = MagicMock(spec=discord.Guild)
    guild.get_role = MagicMock(side_effect=lambda rid: SimpleNamespace(id=rid) if rid in {100, 200, 300} else None)
    role_defaults = build_default_role_values(
        role_ids=[True, "bad", "999", 100, "200", 300],
        guild=guild,
        limit=2,
    )
    assert [item.id for item in role_defaults] == [100, 200]
    assert all(item.type is discord.SelectDefaultValueType.role for item in role_defaults)
    assert [item.id for item in build_default_role_values(role_ids=["999", 100], guild=None)] == [
        999,
        100,
    ]


def test_build_paginated_card_items() -> None:
    items_no_footer = build_paginated_card_items(
        header_text="## Header",
        body_text="No items",
        page=0,
        total_pages=1,
        total_count=0,
        singular="item",
        plural="items",
    )
    assert len(items_no_footer) == 3

    items_with_footer = build_paginated_card_items(
        header_text="## Header",
        body_text="No items",
        page=0,
        total_pages=1,
        total_count=0,
        singular="item",
        plural="items",
        show_footer_when_empty=True,
    )
    assert len(items_with_footer) == 4
    assert "\u2014" not in items_with_footer[3].content  # type: ignore[attr-defined]

    action_row = discord.ui.ActionRow(discord.ui.Button(label="Prev"))
    items_with_row = build_paginated_card_items(
        header_text="## Header",
        body_text="Body",
        page=0,
        total_pages=2,
        total_count=20,
        singular="item",
        plural="items",
        action_row=action_row,
    )
    assert len(items_with_row) == 6
    assert isinstance(items_with_row[4], discord.ui.Separator)
    assert items_with_row[5] is action_row

    select_row = discord.ui.ActionRow(discord.ui.Select(options=[discord.SelectOption(label="A", value="a")]))
    button_row = discord.ui.ActionRow(discord.ui.Button(label="Next"))
    items_with_rows = build_paginated_card_items(
        header_text="## Header",
        body_text="Body",
        page=0,
        total_pages=2,
        total_count=20,
        singular="item",
        plural="items",
        action_rows=(select_row, button_row),
    )
    assert len(items_with_rows) == 7
    assert isinstance(items_with_rows[4], discord.ui.Separator)
    assert items_with_rows[5] is select_row
    assert items_with_rows[6] is button_row

    with pytest.raises(ValueError, match="Cannot specify both action_row and action_rows"):
        build_paginated_card_items(
            header_text="## Header",
            body_text="Body",
            page=0,
            total_pages=2,
            total_count=20,
            singular="item",
            plural="items",
            action_row=action_row,
            action_rows=(select_row,),
        )

    items_extra_footer = build_paginated_card_items(
        header_text="## Header",
        body_text="Body",
        page=0,
        total_pages=2,
        total_count=20,
        singular="item",
        plural="items",
        extra_footer_lines=("   ", "  -# Source: [ClassicRank](https://classicrank.com)  "),
    )
    assert len(items_extra_footer) == 4
    assert items_extra_footer[3].content == (  # type: ignore[attr-defined]
        "-# Page 1 of 2 • 20 items\n-# Source: [ClassicRank](https://classicrank.com)"
    )

    items_empty_with_extra_footer = build_paginated_card_items(
        header_text="## Header",
        body_text="Empty",
        page=0,
        total_pages=1,
        total_count=0,
        singular="item",
        plural="items",
        show_footer_when_empty=False,
        extra_footer_lines=("-# Extra line",),
    )
    assert len(items_empty_with_extra_footer) == 4
    assert items_empty_with_extra_footer[3].content == "-# Extra line"  # type: ignore[attr-defined]

    for bad_extra in ("-# single string", b"-# bytes"):
        with pytest.raises(ValueError, match="extra_footer_lines"):
            build_paginated_card_items(
                header_text="## Header",
                body_text="Body",
                page=0,
                total_pages=1,
                total_count=1,
                singular="item",
                plural="items",
                extra_footer_lines=bad_extra,  # type: ignore[arg-type]
            )


def test_build_user_allowed_mentions() -> None:
    empty_mentions = build_user_allowed_mentions(user_ids=())
    assert empty_mentions.users is False
    assert empty_mentions.roles is False
    assert empty_mentions.everyone is False
    assert empty_mentions.replied_user is False

    deduped = build_user_allowed_mentions(user_ids=(202, 101, 202, 303))
    assert deduped.roles is False
    assert deduped.everyone is False
    assert deduped.replied_user is False
    assert isinstance(deduped.users, list)
    assert [obj.id for obj in deduped.users] == [202, 101, 303]

    capped = build_user_allowed_mentions(user_ids=tuple(range(1, 150)))
    assert isinstance(capped.users, list)
    assert len(capped.users) == MAX_DISCORD_ALLOWED_USER_MENTIONS
    assert [obj.id for obj in capped.users[:3]] == [1, 2, 3]
    assert capped.users[-1].id == MAX_DISCORD_ALLOWED_USER_MENTIONS

    custom_capped = build_user_allowed_mentions(user_ids=(101, 202, 303), max_mentions=2)
    assert isinstance(custom_capped.users, list)
    assert [obj.id for obj in custom_capped.users] == [101, 202]

    for bad_max in (0, -1, True):
        with pytest.raises(ValueError, match="max_mentions must be a positive integer"):
            build_user_allowed_mentions(user_ids=(101,), max_mentions=bad_max)

    with pytest.raises(ValueError, match="cannot exceed"):
        build_user_allowed_mentions(user_ids=(101,), max_mentions=MAX_DISCORD_ALLOWED_USER_MENTIONS + 1)


async def test_send_modal_validation_error_notice(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    notice_mock = AsyncMock()
    monkeypatch.setattr(components_views, "send_deferred_ephemeral_notice", notice_mock)
    ix = make_view_interaction(guild_id=42, user_id=10)
    val_err = ValidationError.from_exception_data("test_modal", [])

    # Single mapped error.
    await send_modal_validation_error_notice(
        interaction=ix,
        modal_name="DemoModal",
        error=val_err,
        map_error=lambda _e: ("bad_name",),
        format_errors=lambda errs: format_validation_error_messages(errors=errs, format_error=lambda x: f"Fix {x}"),
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )
    notice_mock.assert_awaited_once_with(
        interaction=ix,
        message="Fix bad_name",
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )

    # Multiple mapped errors.
    notice_mock.reset_mock()
    await send_modal_validation_error_notice(
        interaction=ix,
        modal_name="DemoModal",
        error=val_err,
        map_error=lambda _e: ("bad_name", "bad_alias"),
        format_errors=lambda errs: format_validation_error_messages(errors=errs, format_error=lambda x: f"Fix {x}"),
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )
    notice_mock.assert_awaited_once_with(
        interaction=ix,
        message="Please fix the following issues:\n• Fix bad_name\n• Fix bad_alias",
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )

    # Unmapped / empty mapped result logs ERROR and falls back to GENERIC_ERROR.
    for empty_result in (None, ()):
        notice_mock.reset_mock()
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="views.components"):
            await send_modal_validation_error_notice(
                interaction=ix,
                modal_name="DemoModal",
                error=val_err,
                map_error=lambda _e, res=empty_result: res,
                format_errors=lambda errs: format_validation_error_messages(errors=errs, format_error=str),
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
        notice_mock.assert_awaited_once_with(
            interaction=ix,
            message=GENERIC_ERROR,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        assert any(
            rec.levelno == logging.ERROR and "Unexpected validation error submitting modal DemoModal" in rec.message
            for rec in caplog.records
        )


async def test_edit_view_and_safe_edit_layout_view_support_optional_attachments() -> None:
    view = discord.ui.LayoutView()
    sample_file = MagicMock(spec=discord.File)

    # 1. edit_view_from_interaction omits attachments when None and forwards them when specified.
    open_ix = make_view_interaction()
    await edit_view_from_interaction(interaction=open_ix, view=view)
    assert open_ix.response.edit_message.await_count == 1
    assert open_ix.response.edit_message.await_args is not None
    assert set(open_ix.response.edit_message.await_args.kwargs) == {"view", "allowed_mentions"}
    assert open_ix.response.edit_message.await_args.kwargs["view"] is view
    assert open_ix.response.edit_message.await_args.kwargs["allowed_mentions"].users is False

    open_ix.response.edit_message.reset_mock()
    await edit_view_from_interaction(interaction=open_ix, view=view, attachments=[])
    assert open_ix.response.edit_message.await_count == 1
    assert open_ix.response.edit_message.await_args is not None
    assert set(open_ix.response.edit_message.await_args.kwargs) == {"view", "attachments", "allowed_mentions"}
    assert open_ix.response.edit_message.await_args.kwargs["view"] is view
    assert open_ix.response.edit_message.await_args.kwargs["attachments"] == []
    assert open_ix.response.edit_message.await_args.kwargs["allowed_mentions"].users is False

    done_ix = make_view_interaction(response_done=True)
    await edit_view_from_interaction(interaction=done_ix, view=view)
    assert done_ix.edit_original_response.await_count == 1
    assert set(done_ix.edit_original_response.await_args.kwargs) == {"view", "allowed_mentions"}
    assert done_ix.edit_original_response.await_args.kwargs["view"] is view

    done_ix.edit_original_response.reset_mock()
    await edit_view_from_interaction(interaction=done_ix, view=view, attachments=[sample_file])
    assert done_ix.edit_original_response.await_count == 1
    assert set(done_ix.edit_original_response.await_args.kwargs) == {"view", "attachments", "allowed_mentions"}
    assert done_ix.edit_original_response.await_args.kwargs["attachments"] == [sample_file]

    # 2. safe_edit_layout_view omits attachments when None, forwards when provided, and ignores HTTP errors.
    msg = MagicMock(spec=discord.Message)
    msg.id = 555
    msg.edit = AsyncMock()
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=False,
        message=msg,
        interaction=None,
        context_label="test",
    )
    assert msg.edit.await_count == 1
    assert set(msg.edit.await_args.kwargs) == {"view", "allowed_mentions"}
    assert msg.edit.await_args.kwargs["view"] is view

    msg.edit.reset_mock()
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=False,
        message=msg,
        interaction=None,
        context_label="test",
        attachments=[],
    )
    assert msg.edit.await_count == 1
    assert set(msg.edit.await_args.kwargs) == {"view", "attachments", "allowed_mentions"}
    assert msg.edit.await_args.kwargs["attachments"] == []

    msg.edit = AsyncMock(
        side_effect=discord.NotFound(response=MagicMock(status=404, reason="Not Found"), message="Gone")
    )
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=False,
        message=msg,
        interaction=None,
        context_label="test",
        attachments=[],
    )

    eph_ix = make_view_interaction()
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=True,
        message=None,
        interaction=eph_ix,
        context_label="test",
        attachments=[],
    )
    assert eph_ix.edit_original_response.await_count == 1
    assert set(eph_ix.edit_original_response.await_args.kwargs) == {"view", "attachments", "allowed_mentions"}
    assert eph_ix.edit_original_response.await_args.kwargs["attachments"] == []

    eph_ix.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(response=MagicMock(status=500, reason="Error"), message="Boom")
    )
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=True,
        message=None,
        interaction=eph_ix,
        context_label="test",
        attachments=[sample_file],
    )

    # Ephemeral edit with no interaction is a no-op.
    await safe_edit_layout_view(
        view=view,
        is_ephemeral=True,
        message=None,
        interaction=None,
        context_label="test",
        attachments=[],
    )
