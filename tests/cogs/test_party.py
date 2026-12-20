from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from cogs.party import PartyCog, setup
from services.party.scheduler import PartyExpirationScheduler, get_party_expiration_scheduler
from tests.cogs.helpers import invoke_cog_command


def _make_bot(*, connect_db: bool = False) -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.connect_db = connect_db
    bot.wait_until_ready = AsyncMock()
    return bot


async def test_setup_registers_party_cog_slash_group_autocomplete_and_mention_group():
    bot = commands.Bot(command_prefix=commands.when_mentioned, intents=discord.Intents.none(), help_command=None)

    await setup(bot)

    cog = bot.get_cog("PartyCog")
    assert isinstance(cog, PartyCog)
    assert cog.bot is bot
    assert isinstance(cog.expiration_scheduler, PartyExpirationScheduler)
    assert cog.expiration_scheduler.is_running is False

    # Slash group & all 15 subcommands
    slash_group = bot.tree.get_command("party")
    assert isinstance(slash_group, app_commands.Group)
    assert slash_group.guild_only is True
    expected_subcommands = {
        "create",
        "list",
        "view",
        "availability",
        "join",
        "leave",
        "self",
        "add",
        "remove",
        "move",
        "edit",
        "channel",
        "promote",
        "demote",
        "delete",
    }
    assert {cmd.name for cmd in slash_group.commands} == expected_subcommands

    for no_param_cmd in ("create", "list"):
        cmd = slash_group.get_command(no_param_cmd)
        assert isinstance(cmd, app_commands.Command)
        assert cmd.parameters == []

    expected_autocomplete = {
        "view": cog._autocomplete_all_parties.__func__,
        "availability": cog._autocomplete_all_parties.__func__,
        "join": cog._autocomplete_all_parties.__func__,
        "leave": cog._autocomplete_member_parties.__func__,
        "self": cog._autocomplete_member_parties.__func__,
        "add": cog._autocomplete_leader_or_admin_parties.__func__,
        "remove": cog._autocomplete_leader_or_admin_parties.__func__,
        "edit": cog._autocomplete_leader_or_admin_parties.__func__,
        "channel": cog._autocomplete_leader_or_admin_parties.__func__,
        "promote": cog._autocomplete_leader_or_admin_parties.__func__,
        "demote": cog._autocomplete_leader_or_admin_parties.__func__,
        "delete": cog._autocomplete_leader_or_admin_parties.__func__,
    }
    for cmd_name, expected_ac in expected_autocomplete.items():
        cmd = slash_group.get_command(cmd_name)
        assert isinstance(cmd, app_commands.Command)
        assert cmd._params["alias"].required is True
        assert cmd._params["alias"].autocomplete is expected_ac

    add_cmd = slash_group.get_command("add")
    assert isinstance(add_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in add_cmd.parameters] == [
        ("alias", True, discord.AppCommandOptionType.string),
        ("user", False, discord.AppCommandOptionType.user),
    ]
    assert isinstance(add_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)

    promote_cmd = slash_group.get_command("promote")
    assert isinstance(promote_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in promote_cmd.parameters] == [
        ("alias", True, discord.AppCommandOptionType.string),
        ("user", True, discord.AppCommandOptionType.user),
    ]
    assert isinstance(promote_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)

    for user_cmd_name in ("remove", "demote"):
        user_cmd = slash_group.get_command(user_cmd_name)
        assert isinstance(user_cmd, app_commands.Command)
        assert [(p.name, p.required, p.type) for p in user_cmd.parameters] == [
            ("alias", True, discord.AppCommandOptionType.string),
            ("user", True, discord.AppCommandOptionType.user),
        ]
        assert isinstance(user_cmd._params["user"]._annotation, app_commands.transformers.IdentityTransformer)

    avail_cmd = slash_group.get_command("availability")
    assert isinstance(avail_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in avail_cmd.parameters] == [
        ("alias", True, discord.AppCommandOptionType.string),
        ("when", False, discord.AppCommandOptionType.string),
    ]

    move_cmd = slash_group.get_command("move")
    assert isinstance(move_cmd, app_commands.Command)
    assert [(p.name, p.required, p.type) for p in move_cmd.parameters] == [
        ("user", True, discord.AppCommandOptionType.user),
        ("from_party", True, discord.AppCommandOptionType.string),
        ("to_party", True, discord.AppCommandOptionType.string),
    ]
    assert isinstance(move_cmd._params["user"]._annotation, app_commands.transformers.MemberTransformer)
    assert move_cmd._params["from_party"].autocomplete is cog._autocomplete_move_from_parties.__func__
    assert move_cmd._params["to_party"].autocomplete is cog._autocomplete_move_to_parties.__func__

    # Mention command group
    party_cmd = bot.get_command("party")
    assert isinstance(party_cmd, commands.Group)
    assert party_cmd.aliases == ["p"]
    assert bot.get_command("p") is party_cmd
    assert party_cmd.invoke_without_command is True
    assert party_cmd.case_insensitive is True
    assert party_cmd.commands == set()


@pytest.mark.parametrize(
    ("method_name", "expected_scope"),
    [
        ("_autocomplete_all_parties", "all"),
        ("_autocomplete_member_parties", "member"),
        ("_autocomplete_leader_or_admin_parties", "leader_or_admin"),
    ],
)
async def test_autocomplete_callbacks_delegate_to_handler(method_name: str, expected_scope: str):
    bot = _make_bot()
    cog = PartyCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    sentinel = [app_commands.Choice(name="zak - Zakum", value="zak")]

    with patch("cogs.party.handle_slash_party_alias_autocomplete", new=AsyncMock(return_value=sentinel)) as mock_ac:
        result = await getattr(cog, method_name)(interaction, "za")

    assert result == sentinel
    mock_ac.assert_awaited_once_with(
        interaction=interaction,
        current="za",
        scope=expected_scope,
    )


async def test_move_from_autocomplete_callback_delegates_to_handler():
    bot = _make_bot()
    cog = PartyCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    sentinel = [app_commands.Choice(name="zak - Zakum", value="zak")]

    with patch(
        "cogs.party.handle_slash_party_move_from_autocomplete",
        new=AsyncMock(return_value=sentinel),
    ) as mock_ac:
        result = await cog._autocomplete_move_from_parties(interaction, "za")

    assert result == sentinel
    mock_ac.assert_awaited_once_with(
        interaction=interaction,
        current="za",
    )


async def test_move_to_autocomplete_callback_delegates_to_handler():
    bot = _make_bot()
    cog = PartyCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    sentinel = [app_commands.Choice(name="ht - Horntail", value="ht")]

    with patch(
        "cogs.party.handle_slash_party_move_to_autocomplete",
        new=AsyncMock(return_value=sentinel),
    ) as mock_ac:
        result = await cog._autocomplete_move_to_parties(interaction, "ht")

    assert result == sentinel
    mock_ac.assert_awaited_once_with(
        interaction=interaction,
        current="ht",
    )


async def test_slash_and_mention_callbacks_delegate_to_handlers():
    bot = _make_bot()
    cog = PartyCog(bot)
    interaction = MagicMock(spec=discord.Interaction)
    member = MagicMock(spec=discord.Member)
    user = MagicMock(spec=discord.User)

    with patch("cogs.party.handle_slash_party_create", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.create_party_slash, cog, interaction)
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction)

    with patch("cogs.party.handle_slash_party_list", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.list_parties_slash, cog, interaction)
    mock_h.assert_awaited_once_with(interaction=interaction)

    with patch("cogs.party.handle_slash_party_view", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.view_party_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction, alias="zak")

    with patch("cogs.party.handle_slash_party_availability", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.party_availability_slash, cog, interaction, alias="zak", when="in 2hrs")
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction, alias="zak", when="in 2hrs")

    with patch("cogs.party.handle_slash_party_availability", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.party_availability_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(bot=bot, interaction=interaction, alias="zak", when=None)

    with patch("cogs.party.handle_slash_party_join", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.join_party_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak")

    with patch("cogs.party.handle_slash_party_leave", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.leave_party_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak")

    with patch("cogs.party.handle_slash_party_self", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.self_party_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak")

    with patch("cogs.party.handle_slash_party_add", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.add_party_member_slash, cog, interaction, alias="zak", user=member)
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak", user=member)

    with patch("cogs.party.handle_slash_party_add", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.add_party_member_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak", user=None)

    with patch("cogs.party.handle_slash_party_remove", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.remove_party_member_slash, cog, interaction, alias="zak", user=user)
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak", user=user)

    with patch("cogs.party.handle_slash_party_move", new=AsyncMock()) as mock_h:
        await invoke_cog_command(
            cog.move_party_member_slash,
            cog,
            interaction,
            user=member,
            from_party="src",
            to_party="dst",
        )
    mock_h.assert_awaited_once_with(
        interaction=interaction,
        user=member,
        from_party="src",
        to_party="dst",
    )

    with patch("cogs.party.handle_slash_party_edit", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.edit_party_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak")

    with patch("cogs.party.handle_slash_party_channel", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.channel_party_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak")

    with patch("cogs.party.handle_slash_party_promote", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.promote_party_leader_slash, cog, interaction, alias="zak", user=member)
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak", user=member)

    with patch("cogs.party.handle_slash_party_demote", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.demote_party_leader_slash, cog, interaction, alias="zak", user=user)
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak", user=user)

    with patch("cogs.party.handle_slash_party_delete", new=AsyncMock()) as mock_h:
        await invoke_cog_command(cog.delete_party_slash, cog, interaction, alias="zak")
    mock_h.assert_awaited_once_with(interaction=interaction, alias="zak")

    context = MagicMock(spec=commands.Context)
    with patch("cogs.party.handle_mention_party", new=AsyncMock()) as mock_m:
        await invoke_cog_command(cog.party_group, cog, context, args="list")
    mock_m.assert_awaited_once_with(bot=bot, context=context, args="list")


async def test_background_scheduler_lifecycle_and_callbacks():
    # Does not start or register when connect_db=False or attribute missing
    bot_no_db = _make_bot(connect_db=False)
    cog_no_db = PartyCog(bot_no_db)
    await cog_no_db.cog_load()
    assert cog_no_db.expiration_scheduler.is_running is False
    assert get_party_expiration_scheduler() is None

    bot_no_attr = MagicMock(spec=commands.Bot)
    cog_no_attr = PartyCog(bot_no_attr)
    await cog_no_attr.cog_load()
    assert cog_no_attr.expiration_scheduler.is_running is False
    assert get_party_expiration_scheduler() is None

    # Starts and registers global scheduler when connect_db=True, and unregisters/closes on cog_unload
    bot_with_db = _make_bot(connect_db=True)
    cog = PartyCog(bot_with_db)
    with patch.object(cog.expiration_scheduler, "start") as mock_start:
        await cog.cog_load()
    mock_start.assert_called_once_with()
    assert get_party_expiration_scheduler() is cog.expiration_scheduler

    with patch.object(cog.expiration_scheduler, "aclose", new=AsyncMock()) as mock_aclose:
        await cog.cog_unload()
    mock_aclose.assert_awaited_once_with()
    assert get_party_expiration_scheduler() is None

    # Wired callbacks delegate cleanly to bot readiness, client check, query, and sweep
    await cog._wait_until_ready()
    bot_with_db.wait_until_ready.assert_awaited_once()

    with patch("cogs.party.is_client_initialized", return_value=False):
        assert cog._is_db_initialized() is False
    with patch("cogs.party.is_client_initialized", return_value=True):
        assert cog._is_db_initialized() is True

    next_ts = datetime(2026, 12, 10, 12, 5, 0, tzinfo=UTC)
    with patch("cogs.party.get_next_party_member_expiration", new=AsyncMock(return_value=next_ts)) as mock_next:
        assert await cog._get_next_expiration() == next_ts
    mock_next.assert_awaited_once_with()

    sweep_ts = datetime(2026, 12, 10, 12, 6, 0, tzinfo=UTC)
    with patch("cogs.party.sweep_expired_party_members", new=AsyncMock()) as mock_sweep:
        await cog._sweep_expired_members(sweep_ts)
    mock_sweep.assert_awaited_once_with(bot=bot_with_db, curr_time=sweep_ts)
