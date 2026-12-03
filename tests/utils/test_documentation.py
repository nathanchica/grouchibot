from unittest.mock import MagicMock

import discord
import pytest

from utils.documentation import (
    CommandDoc,
    build_command_usage_embed,
    format_command_tree,
    get_bot_mention_label,
)


def test_command_doc_get_child_finds_or_raises():
    doc = CommandDoc(
        name="profile",
        summary="Manage profile",
        children=(
            CommandDoc(name="set", summary="Set field"),
            CommandDoc(name="reset", summary="Reset field"),
        ),
    )

    assert doc.get_child(name="set").summary == "Set field"
    assert doc.get_child(name="reset").summary == "Reset field"
    with pytest.raises(KeyError, match="Unknown child command 'missing'"):
        doc.get_child(name="missing")


def test_format_command_tree_supports_nesting_empty_children_and_custom_root_label():
    empty_doc = CommandDoc(name="ping", summary="Ping bot")
    assert format_command_tree(doc=empty_doc) == "```\nping\n```"

    deep_doc = CommandDoc(
        name="daycare",
        summary="View breeding main menu.",
        children=(
            CommandDoc(name="add", summary="Add item"),
            CommandDoc(
                name="eggs",
                summary="Eggs menu",
                children=(
                    CommandDoc(
                        name="remove",
                        summary="Remove eggs",
                        children=(CommandDoc(name="all", summary="Remove all eggs"),),
                    ),
                ),
            ),
            CommandDoc(name="info", summary="View info"),
        ),
    )
    assert format_command_tree(doc=deep_doc) == (
        "```\ndaycare\n├─ add\n├─ eggs\n│  └─ remove\n│     └─ all\n└─ info\n```"
    )

    sub_doc = CommandDoc(
        name="set",
        summary="Set field",
        children=(
            CommandDoc(name="avatar", summary="Set avatar"),
            CommandDoc(
                name="extra",
                summary="Extra",
                children=(CommandDoc(name="sub", summary="Sub"),),
            ),
        ),
    )
    assert format_command_tree(doc=sub_doc, root_label="profile set") == (
        "```\nprofile set\n├─ avatar\n└─ extra\n   └─ sub\n```"
    )


def test_get_bot_mention_label_preference_order():
    bot = MagicMock(spec=discord.Client)
    bot.user = MagicMock(display_name="GlobalBot")

    guild_with_me = MagicMock(spec=discord.Guild)
    guild_with_me.me = MagicMock(display_name="ServerNick")
    assert get_bot_mention_label(bot=bot, guild=guild_with_me) == "@ServerNick"

    guild_without_me = MagicMock(spec=discord.Guild)
    guild_without_me.me = None
    assert get_bot_mention_label(bot=bot, guild=guild_without_me) == "@GlobalBot"

    bot.user = None
    assert get_bot_mention_label(bot=bot, guild=None) == "@grouchibot"
    assert get_bot_mention_label(bot=bot, guild=None, fallback="@custom") == "@custom"


def test_build_command_usage_embed_formats_aliases_tree_and_children():
    doc = CommandDoc(
        name="timezone",
        summary="Manage your local timezone.",
        aliases=("tz", "t"),
        children=(
            CommandDoc(name="set", args="<zone>", aliases=("s",), summary="Set your timezone."),
            CommandDoc(name="reset", aliases=("clear", "r"), summary="Clear your saved timezone."),
        ),
    )

    embed = build_command_usage_embed(
        doc=doc,
        bot_label="@groucho",
        command_path="timezone",
        color=0x00FFFF,
    )

    assert embed.title == "timezone [tz/t]"
    assert embed.description == "Manage your local timezone."
    assert embed.color is not None and embed.color.value == 0x00FFFF
    assert embed.footer.text is None
    assert all(not field.inline for field in embed.fields)
    assert [(field.name, field.value) for field in embed.fields] == [
        ("@groucho timezone", "```\ntimezone\n├─ set\n└─ reset\n```"),
        ("@groucho timezone set [s] <zone>", "Set your timezone."),
        ("@groucho timezone reset [clear/r]", "Clear your saved timezone."),
    ]

    plain_doc = CommandDoc(
        name="fame",
        summary="Manage fame.",
        children=(CommandDoc(name="@user...", summary="Give fame."),),
    )
    plain_embed = build_command_usage_embed(
        doc=plain_doc,
        bot_label="@grouchibot",
        command_path="fame",
        color=0x5865F2,
    )
    assert plain_embed.title == "fame"
    assert [(field.name, field.value) for field in plain_embed.fields] == [
        ("@grouchibot fame", "```\nfame\n└─ @user...\n```"),
        ("@grouchibot fame @user...", "Give fame."),
    ]


@pytest.mark.parametrize("command_path", [None, "", "   "])
def test_build_command_usage_embed_top_level_without_command_path(command_path: str | None):
    doc = CommandDoc(
        name="help",
        summary="Available mention commands.",
        aliases=("commands",),
        children=(
            CommandDoc(name="fame", summary="Manage fame."),
            CommandDoc(name="config", aliases=("settings",), summary="Configure server."),
            CommandDoc(name="echo", args="<text>", summary="Repeat text."),
        ),
    )

    embed = build_command_usage_embed(
        doc=doc,
        bot_label="@ServerNick",
        command_path=command_path,
        color=0x00FFFF,
    )

    assert embed.title == "help [commands]"
    assert embed.description == "Available mention commands."
    assert embed.color is not None and embed.color.value == 0x00FFFF
    assert [(field.name, field.value) for field in embed.fields] == [
        ("@ServerNick", "```\n@ServerNick\n├─ fame\n├─ config\n└─ echo\n```"),
        ("@ServerNick fame", "Manage fame."),
        ("@ServerNick config [settings]", "Configure server."),
        ("@ServerNick echo <text>", "Repeat text."),
    ]
