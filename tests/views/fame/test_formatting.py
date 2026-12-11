from types import SimpleNamespace

import pytest

from data.fame.constants import FameSource
from data.fame.types import UserFameTotalEntry
from services.errors import AdminPermissionError, CommonErrorCode
from services.fame.errors import FameCode, FameError, FameErrorCode, FameErrorContext
from utils.constants import GUILD_ONLY_ERROR
from views.fame.formatting import (
    MAX_EMBED_FIELD_VALUE_LENGTH,
    build_fame_action_embed,
    build_fame_board_table_embed,
    build_fame_check_embed,
    format_action_headline,
    format_fame_delta,
    format_fame_error_message,
    format_fame_profile_link,
    format_fame_reply_message,
    format_target_mentions,
)


def _make_user(*, user_id: int, name: str = "User", avatar_url: str = "https://cdn.example/a.png") -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        mention=f"<@{user_id}>",
        display_name=name,
        display_avatar=SimpleNamespace(url=avatar_url),
    )


def test_action_headline_and_reply_message_helpers() -> None:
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

    with pytest.raises(ValueError, match="at least one target user ID"):
        format_fame_reply_message(actor_id=1, target_ids=[], action_past="raised")
    with pytest.raises(ValueError, match="non-negative"):
        format_fame_reply_message(actor_id=1, target_ids=[2], action_past="raised", join_count=-1)

    assert format_fame_reply_message(actor_id=1, target_ids=[2], action_past="raised", emoji_display="👍") == (
        "<@1> has raised <@2>'s level of fame. React to <@1>'s message with 👍 to also raise their level of fame."
    )
    assert (
        format_fame_reply_message(
            actor_id=1,
            target_ids=[2, "2", 3],
            action_past="raised",
            emoji_display="<:fame:999>",
            join_count=1,
        )
        == "<@1> and 1 other member have raised <@2> and <@3>'s level of fame. "
        "React to <@1>'s message with <:fame:999> to also raise their level of fame."
    )
    assert (
        format_fame_reply_message(
            actor_id=1,
            target_ids=[2, 3, 4],
            action_past="raised",
            emoji_display="👍",
            join_count=5,
        )
        == "<@1> and 5 other members have raised <@2>, <@3>, and <@4>'s level of fame. "
        "React to <@1>'s message with 👍 to also raise their level of fame."
    )
    assert format_fame_reply_message(actor_id=1, target_ids=[2], action_past="dropped") == (
        "<@1> has dropped <@2>'s level of fame."
    )


def test_format_fame_error_message_covers_all_error_variants() -> None:
    seen_codes: set[FameCode] = set()

    def _format(error: FameError) -> str:
        seen_codes.add(error.code)
        return format_fame_error_message(error=error)

    assert _format(FameError.guild_only()) == GUILD_ONLY_ERROR
    assert _format(FameError.member_not_found(user_id=42)) == "Could not find server member <@42>."
    assert _format(FameError.self_fame(action="drop")) == "You cannot drop your own fame!"
    assert _format(FameError.bot_target(action="raise", is_system=False)) == "You cannot raise fame for a bot!"
    assert (
        _format(FameError.bot_target(action="raise", is_system=True)) == "You cannot raise fame for a system account!"
    )
    assert (
        _format(FameError.duplicate_action(source=FameSource.FAME_MENTION_COMMAND, target_ids=["123"]))
        == "You have already performed this fame action for <@123>!"
    )
    assert (
        _format(FameError.duplicate_action(source=FameSource.FAME_MENTION_COMMAND, target_ids=[]))
        == "You have already performed this fame action!"
    )

    assert "mention at least one user" in _format(
        FameError.parse(code=FameErrorCode.PARSE_MISSING_TARGETS, action="raise")
    )
    assert "up to 5 users" in _format(
        FameError.parse(code=FameErrorCode.PARSE_TOO_MANY_TARGETS, action="raise", max_targets=5)
    )
    with pytest.raises(ValueError, match="max_targets is required"):
        format_fame_error_message(
            error=FameError(
                code=FameErrorCode.PARSE_TOO_MANY_TARGETS,
                context=FameErrorContext(action="raise", max_targets=None),
            )
        )

    assert "Please mention a user instead." in _format(
        FameError.parse(code=FameErrorCode.PARSE_ROLE_TARGET, action="check")
    )
    assert "individual users instead." in _format(
        FameError.parse(code=FameErrorCode.PARSE_MASS_MENTION_TARGET, action="drop")
    )
    assert _format(FameError.parse(code=FameErrorCode.PARSE_INVALID_CHECK_USAGE, action="check")) == (
        "Usage: `fame check @user`"
    )
    assert _format(FameError.parse(code=FameErrorCode.PARSE_INVALID_BOARD_USAGE, action="board")) == (
        "Usage: `fame board`"
    )
    assert "mention only one user" in _format(
        FameError.parse(code=FameErrorCode.PARSE_MULTIPLE_CHECK_TARGETS, action="check")
    )
    assert "mention a user to check" in _format(
        FameError.parse(code=FameErrorCode.PARSE_MISSING_CHECK_TARGET, action="check")
    )
    assert seen_codes == set(FameErrorCode) | {CommonErrorCode.GUILD_ONLY}

    with pytest.raises(TypeError, match="Unsupported fame error"):
        format_fame_error_message(error=AdminPermissionError())  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="Unsupported fame error"):
        format_fame_error_message(error=FameError(code=CommonErrorCode.GUILD_ONLY, context=FameErrorContext()))

    with pytest.raises(TypeError, match="Unsupported fame error"):
        format_fame_error_message(error=FameError(code="other", context=None))  # type: ignore[arg-type]


def test_fame_error_parse_guards() -> None:
    with pytest.raises(ValueError, match="Unsupported fame parse error code"):
        FameError.parse(code=FameErrorCode.SELF_FAME)

    with pytest.raises(ValueError, match="max_targets is required for PARSE_TOO_MANY_TARGETS"):
        FameError.parse(code=FameErrorCode.PARSE_TOO_MANY_TARGETS)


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

    assert format_fame_delta(delta=5) == "+5"
    assert format_fame_delta(delta=0) == "0"
    assert format_fame_delta(delta=-2) == "-2"

    with pytest.raises(ValueError, match="max_length must be positive"):
        format_fame_profile_link(user_id=1, display_name="Alice", max_length=0)

    assert format_fame_profile_link(user_id=42, display_name="   ") == "[User 42](https://discord.com/users/42)"
    assert (
        format_fame_profile_link(user_id=42, display_name="Alice | Bob")
        == "[Alice | Bob](https://discord.com/users/42)"
    )
    assert (
        format_fame_profile_link(user_id=42, display_name="||secret||")
        == "[|\u200b|secret|\u200b|](https://discord.com/users/42)"
    )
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

    entries = [UserFameTotalEntry(user_id=100 + i, total_fame=50 - i, delta=5 if i == 0 else -1) for i in range(3)]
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
    dense_entries = [UserFameTotalEntry(user_id=10**17 + i, total_fame=i, delta=i) for i in range(30)]
    dense_names = {str(entry.user_id): "VeryLongDisplayName" for entry in dense_entries}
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
