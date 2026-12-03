from types import SimpleNamespace

import pytest

from db.constants import FameSource
from db.fame import FameBoardEntry
from services.fame.errors import (
    AlreadyGaveFameButtonError,
    BotTargetError,
    DuplicateFameActionError,
    FameError,
    FameGuildOnlyError,
    FameMemberNotFoundError,
    FameParseError,
    InvalidFameMessageError,
    SelfFameError,
)
from utils.constants import GUILD_ONLY_ERROR
from views.fame.formatting import (
    FAME_ACTION_PROMPT,
    MAX_EMBED_FIELD_VALUE_LENGTH,
    build_fame_action_embed,
    build_fame_board_embed,
    build_fame_board_table_embed,
    build_fame_check_embed,
    format_action_headline,
    format_action_message,
    format_action_prompt,
    format_fame_delta,
    format_fame_error_message,
    format_fame_profile_link,
    format_give_fame_success_message,
    format_target_mentions,
)


def _make_user(*, user_id: int, name: str = "User", avatar_url: str = "https://cdn.example/a.png") -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        mention=f"<@{user_id}>",
        display_name=name,
        display_avatar=SimpleNamespace(url=avatar_url),
    )


def test_action_headline_prompt_message_and_button_success_helpers() -> None:
    actor = _make_user(user_id=1)
    target_a = _make_user(user_id=2)
    target_b = _make_user(user_id=3)

    with pytest.raises(ValueError, match="at least one target"):
        format_target_mentions(targets=[])

    assert format_target_mentions(targets=[target_a]) == "<@2>"  # type: ignore[list-item]
    assert format_target_mentions(targets=[target_a, target_b]) == "<@2> and <@3>"  # type: ignore[list-item]
    assert format_action_headline(actor=actor, targets=[target_a], action_past="raised") == (  # type: ignore[arg-type,list-item]
        "<@1> has raised <@2>'s level of fame!"
    )

    assert format_action_prompt(actor=actor, include_actor=False) == FAME_ACTION_PROMPT  # type: ignore[arg-type]
    assert format_action_prompt(actor=actor, include_actor=True) == "-# Join in (includes <@1>):"  # type: ignore[arg-type]

    assert format_action_message("   \u200b\n ") == ""
    assert format_action_message("hello\n*world* <:hi:12345678901234567>") == (
        r'### "hello \*world\* <:hi:12345678901234567>"'
    )

    with pytest.raises(ValueError, match="at least one target user ID"):
        format_give_fame_success_message(target_ids=[])

    assert format_give_fame_success_message(target_ids=[10, "10", 20], action_past="raised") == (
        "You have raised <@10> and <@20>'s level of fame."
    )


def test_format_fame_error_message_covers_all_error_variants() -> None:
    assert format_fame_error_message(error=FameGuildOnlyError()) == GUILD_ONLY_ERROR
    assert format_fame_error_message(error=FameMemberNotFoundError(user_id=42)) == "Could not find server member <@42>."
    assert format_fame_error_message(error=SelfFameError(action="drop")) == "You cannot drop your own fame!"
    assert format_fame_error_message(error=BotTargetError(action="raise", is_system=False)) == (
        "You cannot raise fame for a bot!"
    )
    assert format_fame_error_message(error=BotTargetError(action="raise", is_system=True)) == (
        "You cannot raise fame for a system account!"
    )
    assert "already gave fame" in format_fame_error_message(error=AlreadyGaveFameButtonError()).lower()

    assert (
        format_fame_error_message(
            error=DuplicateFameActionError(source=FameSource.GIVE_FAME_BUTTON, target_ids=["123"])
        )
        == "You have already used this button to give fame to <@123>!"
    )
    assert (
        format_fame_error_message(
            error=DuplicateFameActionError(source=FameSource.GIVE_FAME_BUTTON, target_ids=["123", "456"])
        )
        == "You have already used this button to give fame!"
    )
    assert (
        format_fame_error_message(
            error=DuplicateFameActionError(source=FameSource.FAME_MENTION_COMMAND, target_ids=["123"])
        )
        == "You have already performed this fame action for <@123>!"
    )
    assert (
        format_fame_error_message(error=DuplicateFameActionError(source=FameSource.FAME_MENTION_COMMAND, target_ids=[]))
        == "You have already performed this fame action!"
    )

    assert format_fame_error_message(error=InvalidFameMessageError(reason="too_long", max_length=80)) == (
        "Message must be 80 characters or fewer."
    )
    assert "links or server invites" in format_fame_error_message(
        error=InvalidFameMessageError(reason="contains_url_or_invite", max_length=80)
    )
    with pytest.raises(ValueError, match="Unsupported fame message error reason"):
        format_fame_error_message(error=InvalidFameMessageError(reason="other", max_length=10))  # type: ignore[arg-type]

    assert "mention at least one user" in format_fame_error_message(
        error=FameParseError(reason="missing_targets", action="raise")
    )
    assert "up to 5 users" in format_fame_error_message(
        error=FameParseError(reason="too_many_targets", action="raise", max_targets=5)
    )
    with pytest.raises(ValueError, match="max_targets is required"):
        format_fame_error_message(error=FameParseError(reason="too_many_targets", action="raise", max_targets=None))

    assert "Please mention a user instead." in format_fame_error_message(
        error=FameParseError(reason="role_target", action="check")
    )
    assert "individual users instead." in format_fame_error_message(
        error=FameParseError(reason="mass_mention_target", action="drop")
    )
    assert format_fame_error_message(error=FameParseError(reason="invalid_check_usage")) == "Usage: `fame check @user`"
    assert format_fame_error_message(error=FameParseError(reason="invalid_board_usage")) == "Usage: `fame board`"
    assert "mention only one user" in format_fame_error_message(
        error=FameParseError(reason="multiple_check_targets", action="check")
    )
    assert "mention a user to check" in format_fame_error_message(
        error=FameParseError(reason="missing_check_target", action="check")
    )
    with pytest.raises(ValueError, match="Unsupported fame parse error reason"):
        format_fame_error_message(error=FameParseError(reason="other"))  # type: ignore[arg-type]

    class _UnknownFameError(FameError):
        pass

    with pytest.raises(TypeError, match="Unsupported fame error type"):
        format_fame_error_message(error=_UnknownFameError())


def test_build_fame_embeds_and_profile_link_formatting() -> None:
    actor = _make_user(user_id=1)
    target = _make_user(user_id=2, name="Alice", avatar_url="https://cdn.example/alice.png")

    action_embed = build_fame_action_embed(
        actor=actor,  # type: ignore[arg-type]
        target=target,  # type: ignore[arg-type]
        action_past="dropped",
        new_total=-3,
        embed_color=0xABCDEF,
    )
    assert action_embed.description is not None
    assert "<@1> has dropped <@2>'s level of fame!" in action_embed.description
    assert "**Alice**'s fame level is now `-3`." in action_embed.description
    assert action_embed.thumbnail.url == "https://cdn.example/alice.png"

    check_embed = build_fame_check_embed(target=target, total_fame=12, embed_color=0x112233)  # type: ignore[arg-type]
    assert check_embed.title == "Alice"
    assert check_embed.url == "https://discord.com/users/2"
    assert check_embed.fields[0].value == "`12`"
    assert check_embed.thumbnail.url == "https://cdn.example/alice.png"

    board_embed = build_fame_board_embed(embed_color=0x445566)
    assert board_embed.title is not None
    assert board_embed.image.url is not None

    assert format_fame_delta(delta=5) == "+5"
    assert format_fame_delta(delta=0) == "0"
    assert format_fame_delta(delta=-2) == "-2"

    with pytest.raises(ValueError, match="max_length must be positive"):
        format_fame_profile_link(user_id=1, display_name="Alice", max_length=0)

    assert format_fame_profile_link(user_id=42, display_name="   ") == "[User 42](https://discord.com/users/42)"
    assert format_fame_profile_link(user_id=42, display_name="A[B]*C*", max_length=6) == (
        r"[A\[B\]\*…](https://discord.com/users/42)"
    )
    assert format_fame_profile_link(user_id=42, display_name="Alice", max_length=1) == (
        "[…](https://discord.com/users/42)"
    )


def test_build_fame_board_table_embed_empty_paginated_and_chunked_overflow() -> None:
    with pytest.raises(ValueError, match="page_size must be positive"):
        build_fame_board_table_embed(entries=[], page_size=0)
    with pytest.raises(ValueError, match="total_count must be non-negative"):
        build_fame_board_table_embed(entries=[], total_count=-1)

    guild = SimpleNamespace(name="Grouch Guild", icon=SimpleNamespace(url="https://cdn.example/guild.png"))
    empty = build_fame_board_table_embed(entries=[], guild=guild)  # type: ignore[arg-type]
    assert empty.author.name == "Fame Board for Grouch Guild"
    assert empty.author.icon_url == "https://cdn.example/guild.png"
    assert empty.description == "No fame has been recorded in this server yet."

    entries = [FameBoardEntry(user_id=str(100 + i), total_fame=50 - i, delta_7d=5 if i == 0 else -1) for i in range(3)]
    embed = build_fame_board_table_embed(
        entries=entries,
        display_names={"100": "Alice", "101": "Bob"},
        guild=None,
        page=1,
        page_size=2,
        total_count=None,
    )
    assert embed.author.name == "Fame Board"
    assert embed.footer.text == "Page 2 of 2 • 3 users"
    assert len(embed.fields) == 3
    assert embed.fields[0].value == "[User 102](https://discord.com/users/102)"
    assert embed.fields[1].value == "48"
    assert embed.fields[2].value == "-1"

    # Many rows in one page split cleanly across multiple 3-column field chunks under 1024 chars.
    dense_entries = [FameBoardEntry(user_id=str(10**17 + i), total_fame=i, delta_7d=i) for i in range(30)]
    dense_names = {entry.user_id: "VeryLongDisplayName" for entry in dense_entries}
    dense_embed = build_fame_board_table_embed(
        entries=dense_entries,
        display_names=dense_names,
        page=0,
        page_size=30,
        total_count=30,
    )
    assert len(dense_embed.fields) >= 6
    assert all(len(field.value or "") <= MAX_EMBED_FIELD_VALUE_LENGTH for field in dense_embed.fields)
    assert dense_embed.fields[3].name == "\u200b"
    assert dense_embed.footer.text == "30 users"
