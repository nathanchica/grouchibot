import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from db.constants import FameSource
from services.common import UserRestriction
from services.fame.actions import GiveFameButtonPreparation, GiveFameButtonResult, GiveFameClickContext
from services.fame.common import MENTION_RAISE_FAME, SLASH_DROP_FAME, SLASH_RAISE_FAME, FameActionSpec
from services.fame.errors import FameError
from utils.constants import BOT_ACCESS_DENIED_ERROR, GENERIC_ERROR
from views.common import format_timeout_notice
from views.fame import card as card_module
from views.fame.card import FameActionView, GiveFameButton, _get_message_created_at
from views.fame.formatting import FAME_ACTION_PROMPT


def _make_member(*, user_id: int, avatar_url: str = "https://cdn.example/a.png") -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        mention=f"<@{user_id}>",
        display_avatar=SimpleNamespace(url=avatar_url),
    )


def _make_interaction(
    *,
    guild_id: int | None = 1,
    user_id: int = 99,
    message: object | None = None,
) -> SimpleNamespace:
    guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    user = SimpleNamespace(id=user_id)
    response = SimpleNamespace(
        is_done=MagicMock(return_value=False),
        send_message=AsyncMock(),
        defer=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        guild=guild,
        user=user,
        message=message,
        client=SimpleNamespace(db=MagicMock()),
        response=response,
        followup=followup,
    )


def test_get_message_created_at_supports_datetimes_snowflakes_and_missing_values() -> None:
    aware = datetime(2025, 3, 1, 10, 0, tzinfo=UTC)
    naive = datetime(2025, 3, 1, 10, 0)
    snowflake = 1200000000000000000

    assert _get_message_created_at(SimpleNamespace(created_at=aware)) == aware
    assert _get_message_created_at(SimpleNamespace(created_at=naive)) == aware
    assert _get_message_created_at(SimpleNamespace(created_at=None, id=snowflake)) == discord.utils.snowflake_time(
        snowflake
    )
    assert _get_message_created_at(SimpleNamespace(created_at=None, id=True)) is None


async def test_give_fame_button_validation_properties_and_from_custom_id() -> None:
    db = MagicMock()
    card_id = "a" * 32

    with pytest.raises(ValueError, match="Unsupported fame button action"):
        GiveFameButton(db=db, card_id=card_id, action="drop")
    with pytest.raises(ValueError, match="at least one target"):
        GiveFameButton(db=db, card_id=card_id, target_ids=[])

    btn = GiveFameButton(db=db, card_id=card_id.upper(), actor_id=1, target_ids=[2, 2, 3], disabled=False)
    assert btn.card_id == card_id
    assert btn.label == "Give fame"
    assert btn.style == discord.ButtonStyle.success
    assert btn.disabled is False
    assert btn.target_ids == (2, 3)

    btn.disabled = True
    assert btn.disabled is True

    match = re.fullmatch(r"fame:(?P<card_id>[0-9a-f]{32})", f"fame:{card_id}")
    assert match is not None
    interaction = _make_interaction()
    restored = await GiveFameButton.from_custom_id(
        interaction=interaction,  # type: ignore[arg-type]
        item=SimpleNamespace(disabled=True),  # type: ignore[arg-type]
        match=match,
    )
    assert restored.db is interaction.client.db
    assert restored.card_id == card_id
    assert restored.disabled is True

    no_db_interaction = _make_interaction()
    no_db_interaction.client.db = None
    with pytest.raises(RuntimeError, match="Database handle is unavailable"):
        await GiveFameButton.from_custom_id(
            interaction=no_db_interaction,  # type: ignore[arg-type]
            item=SimpleNamespace(disabled=False),  # type: ignore[arg-type]
            match=match,
        )


async def test_give_fame_button_callback_handles_guards_and_prep_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    actor = _make_member(user_id=1)
    target = _make_member(user_id=2)
    card_id = "b" * 32
    view = FameActionView(
        db=db,
        actor=actor,  # type: ignore[arg-type]
        targets=[target],  # type: ignore[list-item]
        spec=SLASH_RAISE_FAME,
        card_id=card_id,
    )
    assert view.action_button is not None
    button = view.action_button

    # Guard: DMs rejected.
    dm_interaction = _make_interaction(guild_id=None)
    await button.callback(dm_interaction)  # type: ignore[arg-type]
    dm_interaction.response.send_message.assert_awaited_once()
    assert dm_interaction.response.send_message.call_args.kwargs["ephemeral"] is True

    # Guard: missing message notifies generically.
    notice_mock = AsyncMock()
    monkeypatch.setattr(card_module, "send_ephemeral_notice", notice_mock)
    no_msg_interaction = _make_interaction(message=None)
    await button.callback(no_msg_interaction)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=no_msg_interaction, message=GENERIC_ERROR)

    msg = SimpleNamespace(id=500, created_at=datetime(2025, 1, 1, tzinfo=UTC), edit=AsyncMock())

    # Preparation error -> generic notice.
    monkeypatch.setattr(
        card_module,
        "prepare_give_fame_button_click",
        AsyncMock(return_value=GiveFameButtonPreparation(status="error")),
    )
    err_interaction = _make_interaction(message=msg)
    await button.callback(err_interaction)  # type: ignore[arg-type]
    notice_mock.assert_awaited_with(interaction=err_interaction, message=GENERIC_ERROR)

    # Active timeout -> timeout notice.
    expires_at = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        card_module,
        "prepare_give_fame_button_click",
        AsyncMock(
            return_value=GiveFameButtonPreparation(
                status="restricted",
                restriction=UserRestriction.timeout(expires_at=expires_at),
            )
        ),
    )
    to_interaction = _make_interaction(message=msg)
    await button.callback(to_interaction)  # type: ignore[arg-type]
    notice_mock.assert_awaited_with(interaction=to_interaction, message=format_timeout_notice(expires_at=expires_at))

    # Blocked role -> generic bot access denied notice.
    monkeypatch.setattr(
        card_module,
        "prepare_give_fame_button_click",
        AsyncMock(
            return_value=GiveFameButtonPreparation(
                status="restricted",
                restriction=UserRestriction.blocked_role(),
            )
        ),
    )
    blocked_interaction = _make_interaction(message=msg)
    await button.callback(blocked_interaction)  # type: ignore[arg-type]
    notice_mock.assert_awaited_with(interaction=blocked_interaction, message=BOT_ACCESS_DENIED_ERROR)

    # Rejected -> formatted error message.
    monkeypatch.setattr(
        card_module,
        "prepare_give_fame_button_click",
        AsyncMock(return_value=GiveFameButtonPreparation(status="rejected", error=FameError.already_gave_button())),
    )
    rejected_interaction = _make_interaction(message=msg)
    await button.callback(rejected_interaction)  # type: ignore[arg-type]
    rejected_interaction.response.send_message.assert_awaited_once()
    assert "already gave fame" in rejected_interaction.response.send_message.call_args.args[0].lower()

    # Expired -> disables button and edits message.
    monkeypatch.setattr(
        card_module,
        "prepare_give_fame_button_click",
        AsyncMock(return_value=GiveFameButtonPreparation(status="expired")),
    )
    expired_interaction = _make_interaction(message=msg)
    await button.callback(expired_interaction)  # type: ignore[arg-type]
    assert button.disabled is True
    expired_interaction.response.send_message.assert_awaited_once_with("This fame button has expired.", ephemeral=True)
    msg.edit.assert_awaited_once_with(view=view)


async def test_give_fame_button_callback_executes_ready_click_and_handles_execution_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = MagicMock()
    card_id = "c" * 32
    button = GiveFameButton(db=db, card_id=card_id)
    msg = SimpleNamespace(id=500, created_at=datetime(2025, 1, 1, tzinfo=UTC))
    click_ctx = GiveFameClickContext(
        server_id="1",
        giver_id="99",
        eligible_target_ids=("2", "3"),
        action="raise",
        delta=1,
        source=FameSource.GIVE_FAME_BUTTON,
        source_id=card_id,
    )
    monkeypatch.setattr(
        card_module,
        "prepare_give_fame_button_click",
        AsyncMock(return_value=GiveFameButtonPreparation(status="ready", context=click_ctx)),
    )

    monkeypatch.setattr(
        card_module,
        "execute_give_fame_button_click",
        AsyncMock(return_value=GiveFameButtonResult(eligible_target_ids=("2", "3"), action_past="raised")),
    )
    ok_interaction = _make_interaction(message=msg)
    await button.callback(ok_interaction)  # type: ignore[arg-type]
    ok_interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    ok_interaction.followup.send.assert_awaited_once_with(
        "You have raised <@2> and <@3>'s level of fame.",
        ephemeral=True,
    )

    monkeypatch.setattr(
        card_module,
        "execute_give_fame_button_click",
        AsyncMock(side_effect=FameError.duplicate_action(source=FameSource.GIVE_FAME_BUTTON, target_ids=["2"])),
    )
    fame_err_interaction = _make_interaction(message=msg)
    await button.callback(fame_err_interaction)  # type: ignore[arg-type]
    fame_err_interaction.followup.send.assert_awaited_once_with(
        "You have already used this button to give fame to <@2>!",
        ephemeral=True,
    )

    monkeypatch.setattr(
        card_module,
        "execute_give_fame_button_click",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    boom_interaction = _make_interaction(message=msg)
    await button.callback(boom_interaction)  # type: ignore[arg-type]
    boom_interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)


async def test_fame_action_view_builds_single_group_and_drop_layouts() -> None:
    db = MagicMock()
    actor = _make_member(user_id=1)
    target1 = _make_member(user_id=2, avatar_url="https://cdn.example/t1.png")
    target2 = _make_member(user_id=3, avatar_url="https://cdn.example/t2.png")

    invalid_spec = FameActionSpec(
        action="invalid",  # type: ignore[arg-type]
        action_past="x",
        delta=1,
        source=FameSource.FAME_RAISE_COMMAND,
    )
    with pytest.raises(ValueError, match="Unsupported fame button action"):
        FameActionView(db=db, actor=actor, targets=[target1], spec=invalid_spec)  # type: ignore[arg-type,list-item]
    with pytest.raises(ValueError, match="at least one target"):
        FameActionView(db=db, actor=actor, targets=[], spec=SLASH_RAISE_FAME)  # type: ignore[arg-type]

    # Single-user raise card: uses Thumbnail Section, optional message display, and GiveFameButton.
    single = FameActionView(
        db=db,
        actor=actor,  # type: ignore[arg-type]
        targets=[target1, target1],  # type: ignore[list-item]
        spec=SLASH_RAISE_FAME,
        card_id="d" * 32,
        message="  nice play  ",
    )
    assert single.target_ids == (2,)
    assert single.header_section is not None
    assert single.thumbnail is not None
    assert single.thumbnail.media.url == "https://cdn.example/t1.png"
    assert single.media_gallery is None
    assert single.message_display is not None
    assert single.message_display.content == '### "nice play"'
    assert single.action_button is not None
    assert single.action_button.target_ids == (2,)
    assert single.prompt_display is not None
    assert single.prompt_display.content == FAME_ACTION_PROMPT

    # Multi-user / include_actor card uses MediaGallery instead of Thumbnail and adds actor to button targets.
    group = FameActionView(
        db=db,
        actor=actor,  # type: ignore[arg-type]
        targets=[target1, target2],  # type: ignore[list-item]
        spec=MENTION_RAISE_FAME,
        include_actor=True,
        card_id="e" * 32,
        avatar_filename="  group.png  ",
        message="   ",
    )
    assert group.header_section is None
    assert group.thumbnail is None
    assert group.media_gallery is not None
    assert group.media_gallery.items[0].media.url == "attachment://group.png"
    assert group.message_display is None
    assert group.action_button is not None
    assert group.action_button.target_ids == (1, 2, 3)
    assert group.prompt_display is not None
    assert "(includes <@1>)" in group.prompt_display.content

    # Drop card: never builds a GiveFameButton even when card_id is provided.
    drop = FameActionView(
        db=db,
        actor=actor,  # type: ignore[arg-type]
        targets=[target1],  # type: ignore[list-item]
        spec=SLASH_DROP_FAME,
        card_id="f" * 32,
    )
    assert drop.action_button is None
    assert drop.prompt_display is None
    assert drop.header_section is not None

    no_button_raise = FameActionView(
        db=db,
        actor=actor,  # type: ignore[arg-type]
        targets=[target1],  # type: ignore[list-item]
        spec=FameActionSpec(
            action="raise",
            action_past="raised",
            delta=1,
            source=FameSource.FAME_RAISE_COMMAND,
            include_join_in_button=False,
        ),
        card_id="f" * 32,
    )
    assert no_button_raise.action_button is None
    assert no_button_raise.prompt_display is None
