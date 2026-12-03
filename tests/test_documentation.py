from unittest.mock import MagicMock

import discord
import pytest

from cogs.fame import DEFAME_COMMAND_DOCS, FAME_COMMAND_DOCS
from utils import (
    CommandDoc,
    build_command_usage_embed,
    format_command_tree,
    get_bot_mention_label,
)


def test_documentation_helpers_reexported_from_utils():
    assert CommandDoc is not None
    assert callable(build_command_usage_embed)
    assert callable(format_command_tree)
    assert callable(get_bot_mention_label)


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


def test_format_command_tree_supports_arbitrary_nesting_depth():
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

    rendered = format_command_tree(doc=deep_doc)
    assert rendered == ("```\ndaycare\n├─ add\n├─ eggs\n│  └─ remove\n│     └─ all\n└─ info\n```")


def test_format_command_tree_uses_custom_root_label_and_last_branch_spacing():
    doc = CommandDoc(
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

    assert format_command_tree(doc=doc, root_label="profile set") == (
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


def test_fame_and_defame_command_docs_build_usage_embeds():
    fame_embed = build_command_usage_embed(
        doc=FAME_COMMAND_DOCS,
        bot_label="@grouchibot",
        command_path="fame",
        color=0x00FFFF,
    )
    assert fame_embed.title == "fame"
    assert fame_embed.fields[0].name == "@grouchibot fame"
    assert fame_embed.fields[0].value == "```\nfame\n├─ @user... [message]\n└─ check\n```"
    assert fame_embed.fields[1].name == "@grouchibot fame @user... [message]"
    assert fame_embed.fields[2].name == "@grouchibot fame check @user"

    defame_embed = build_command_usage_embed(
        doc=DEFAME_COMMAND_DOCS,
        bot_label="@grouchibot",
        command_path="defame",
        color=0x00FFFF,
    )
    assert defame_embed.title == "defame"
    assert defame_embed.fields[0].name == "@grouchibot defame"
    assert defame_embed.fields[0].value == "```\ndefame\n└─ @user... [message]\n```"
    assert defame_embed.fields[1].name == "@grouchibot defame @user... [message]"
