from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest
from discord.ext import commands

from command_docs.party import PARTY_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party
from data.party.types import PartyListEntry, PartyListPage, PartySummary
from data.server_config.constants import EmbedColor
from handlers.common import get_command_metric_outcome, get_mention_metric_command, is_mention_command_succeeded
from handlers.party.mention import handle_mention_party
from services.availability.errors import AvailabilityError, AvailabilityFindTimeReason
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.party.errors import PartyError
from services.party.types import (
    AddPartyMembersOutcome,
    AvailablePartyMemberEntry,
    DemotePartyLeadersOutcome,
    LeavePartyResult,
    MovePartyMemberOutcome,
    PartyAddContext,
    PartyAvailabilityResult,
    PartyByAlias,
    PartyDeleteContext,
    PartyEditContext,
    PartyInfoCardData,
    PartyJoinContext,
    PartyListViewData,
    PartySelfInfoResult,
    PromotePartyLeadersOutcome,
    RemovePartyMemberResult,
)
from tests.factories import make_party, make_party_member
from utils.constants import GUILD_ONLY_ERROR
from views.party.availability_view import PartyAvailabilityView
from views.party.delete_view import PartyDeleteConfirmView
from views.party.info_view import PartyInfoView
from views.party.launcher_view import PartyLauncherView
from views.party.list_view import PartyListView
from views.party.self_view import PartySelfView


def _make_bot() -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.user = MagicMock(spec=discord.ClientUser)
    bot.user.display_name = "grouchibot"
    bot.get_user = MagicMock(return_value=None)
    return bot


def _make_member(user_id: int = 222, *, display_name: str = "Alice", bot: bool = False) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = False
    member.display_name = display_name
    member.display_avatar = MagicMock(url=f"https://cdn.example/{user_id}.png")
    member.mention = f"<@{user_id}>"
    member.guild_permissions = discord.Permissions.none()
    member.roles = []
    return member


def _make_context(
    *,
    in_guild: bool = True,
    author_id: int = 222,
    role_mentions: tuple[MagicMock, ...] = (),
) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.author = _make_member(user_id=author_id)
    if in_guild:
        guild = MagicMock(spec=discord.Guild)
        guild.id = 111
        guild.me = _make_member(999, display_name="grouchibot", bot=True)
        guild.get_member = MagicMock(return_value=None)
        guild.get_role = MagicMock(return_value=None)
        context.guild = guild
        context.author.guild = guild
    else:
        context.guild = None
    context.channel = MagicMock(spec=discord.TextChannel)
    context.channel.id = 555
    context.channel.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
    context.message = MagicMock(spec=discord.Message)
    context.message.mentions = []
    context.message.role_mentions = list(role_mentions)
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return context


def _make_party(*, alias: str = "zak") -> Party:
    curr_time = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member = make_party_member(
        user_id=222,
        membership_type=PartyMembershipType.PERMANENT,
        joined_at=curr_time,
        expires_at=None,
        bio="Bishop",
    )
    return make_party(
        id=uuid4(),
        server_id=111,
        name="Zakum Run",
        alias=alias,
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description="Bring potions",
        leader_ids=[222],
        members=[member],
        created_by=222,
        created_at=curr_time,
        updated_at=curr_time,
    )


async def test_handle_mention_party_rejects_outside_guild():
    bot = _make_bot()
    context = _make_context(in_guild=False)

    await handle_mention_party(bot=bot, context=context, args="list")

    context.reply.assert_awaited_once()
    assert context.reply.await_args.args == (GUILD_ONLY_ERROR,)
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_mention_party_rejects_parse_errors_without_marking_succeeded():
    bot = _make_bot()
    context = _make_context()

    await handle_mention_party(bot=bot, context=context, args="join")

    context.reply.assert_awaited_once()
    assert "Usage: `party join <alias>`" in context.reply.await_args.args[0]
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_mention_party_bare_vs_help_idempotency_and_embed_limits():
    bot = _make_bot()

    # Bare `@bot party` renders PARTY_COMMAND_DOCS within Discord limits and stays unmarked for edit retry.
    bare_ctx = _make_context()
    with patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)):
        await handle_mention_party(bot=bot, context=bare_ctx, args=None)

    bare_ctx.reply.assert_awaited_once()
    embed = bare_ctx.reply.await_args.kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "party [p]"
    assert len(embed.fields) <= 25
    assert all(
        field.name is not None and field.value is not None and len(field.name) <= 256 and len(field.value) <= 1024
        for field in embed.fields
    )
    assert len(embed) <= 6000
    assert is_mention_command_succeeded(context=bare_ctx) is False

    # Explicit `@bot party help` marks succeeded when sent.
    help_ctx = _make_context()
    with patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)):
        await handle_mention_party(bot=bot, context=help_ctx, args="help")
    assert len(help_ctx.reply.await_args.kwargs["embed"].fields) == len(PARTY_COMMAND_DOCS.children) + 1
    assert is_mention_command_succeeded(context=help_ctx) is True

    # Failed send leaves `party help` unmarked.
    failed_help_ctx = _make_context()
    with patch("handlers.party.mention.reply_mention_usage", new=AsyncMock(return_value=None)):
        await handle_mention_party(bot=bot, context=failed_help_ctx, args="help")
    assert is_mention_command_succeeded(context=failed_help_ctx) is False


async def test_handle_mention_party_create_view_join_edit_self_delete_views():
    bot = _make_bot()
    party = _make_party()

    # create
    create_ctx = _make_context()
    with patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)):
        await handle_mention_party(bot=bot, context=create_ctx, args="create")
    view = create_ctx.reply.await_args.kwargs["view"]
    assert isinstance(view, PartyLauncherView)
    assert view.mode == "create"
    assert view.embed_color == 0x112233
    assert is_mention_command_succeeded(context=create_ctx) is True
    view.stop()

    # view (<alias>)
    view_ctx = _make_context()
    summary = PartySummary(
        party_id=party.id,
        server_id=111,
        name=party.name,
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=party.description,
        leader_ids=(222,),
        member_count=1,
    )
    with (
        patch(
            "handlers.party.mention.load_party_info_card",
            new=AsyncMock(
                return_value=PartyInfoCardData(
                    summary=summary,
                    display_names={"222": "Alice"},
                    role_warnings=("expired_role_unassign_failed",),
                )
            ),
        ) as mock_load_info,
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=view_ctx, args="zak")
    mock_load_info.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=view_ctx.guild, bot=bot),
        party=PartyByAlias("zak"),
    )
    assert view_ctx.reply.await_count == 2
    info_view = view_ctx.reply.await_args_list[0].kwargs["view"]
    assert isinstance(info_view, PartyInfoView)
    warn_embed = view_ctx.reply.await_args_list[1].kwargs["embed"]
    assert "expired temporary member(s)" in warn_embed.description
    assert is_mention_command_succeeded(context=view_ctx) is True
    info_view.stop()

    # join
    join_ctx = _make_context()
    with (
        patch("handlers.party.mention.prepare_party_join", new=AsyncMock(return_value=PartyJoinContext(party=party))),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=join_ctx, args="join zak")
    join_view = join_ctx.reply.await_args.kwargs["view"]
    assert isinstance(join_view, PartyLauncherView)
    assert join_view.mode == "join"
    assert is_mention_command_succeeded(context=join_ctx) is True
    join_view.stop()

    # edit
    edit_ctx = _make_context()
    with (
        patch("handlers.party.mention.prepare_party_edit", new=AsyncMock(return_value=PartyEditContext(party=party))),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=edit_ctx, args="zak edit")
    edit_view = edit_ctx.reply.await_args.kwargs["view"]
    assert isinstance(edit_view, PartyLauncherView)
    assert edit_view.mode == "edit"
    assert is_mention_command_succeeded(context=edit_ctx) is True
    edit_view.stop()

    # self
    self_ctx = _make_context()
    self_info = PartySelfInfoResult(party=party, member=party.members[0], is_leader=True)
    with (
        patch("handlers.party.mention.get_party_self_info", new=AsyncMock(return_value=self_info)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=self_ctx, args="zak self")
    self_view = self_ctx.reply.await_args.kwargs["view"]
    assert isinstance(self_view, PartySelfView)
    assert self_view.is_ephemeral is False
    assert self_view.display_name == "Alice"
    assert self_view.thumbnail is not None
    assert self_view.thumbnail.media.url == "https://cdn.example/222.png"
    assert is_mention_command_succeeded(context=self_ctx) is True
    self_view.stop()

    # delete
    delete_ctx = _make_context()
    with (
        patch(
            "handlers.party.mention.prepare_party_delete",
            new=AsyncMock(return_value=PartyDeleteContext(party=party)),
        ),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=delete_ctx, args="zak delete")
    delete_view = delete_ctx.reply.await_args.kwargs["view"]
    assert isinstance(delete_view, PartyDeleteConfirmView)
    assert delete_view.is_ephemeral is False
    assert is_mention_command_succeeded(context=delete_ctx) is True
    delete_view.stop()


async def test_handle_mention_party_list_keeps_single_and_multi_page_views_active_and_wires_bot():
    bot = _make_bot()
    entry = PartyListEntry(
        party_id=uuid4(),
        server_id=111,
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=2,
        leader_ids=(222,),
    )

    single_ctx = _make_context()
    single_page = PartyListPage(entries=(entry,), page=0, page_size=25, total_count=1, total_pages=1)
    with (
        patch(
            "handlers.party.mention.load_server_parties_page",
            new=AsyncMock(return_value=PartyListViewData(page=single_page)),
        ),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=single_ctx, args="list")
    single_view = single_ctx.reply.await_args.kwargs["view"]
    assert isinstance(single_view, PartyListView)
    assert single_view.bot is bot
    assert single_view.is_finished() is False
    assert is_mention_command_succeeded(context=single_ctx) is True
    single_view.stop()

    multi_ctx = _make_context()
    multi_page = PartyListPage(entries=(entry,), page=0, page_size=25, total_count=30, total_pages=2)
    with (
        patch(
            "handlers.party.mention.load_server_parties_page",
            new=AsyncMock(return_value=PartyListViewData(page=multi_page)),
        ),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=multi_ctx, args="list")
    multi_view = multi_ctx.reply.await_args.kwargs["view"]
    assert isinstance(multi_view, PartyListView)
    assert multi_view.bot is bot
    assert multi_view.is_finished() is False
    assert is_mention_command_succeeded(context=multi_ctx) is True
    multi_view.stop()


async def test_handle_mention_party_leave_add_remove_promote_demote_and_idempotency():
    bot = _make_bot()
    party = _make_party()

    # leave
    leave_ctx = _make_context()
    leave_res = LeavePartyResult(
        party=party,
        is_leaderless=True,
        became_empty=True,
        is_private=True,
    )
    with (
        patch("handlers.party.mention.leave_server_party", new=AsyncMock(return_value=leave_res)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=leave_ctx, args="leave zak")
    assert "only a server admin can join" in leave_ctx.reply.await_args.kwargs["embed"].description
    assert is_mention_command_succeeded(context=leave_ctx) is True

    # add without mentions -> opens Add Members launcher card
    add_launcher_ctx = _make_context()
    with (
        patch("handlers.party.mention.prepare_party_add", new=AsyncMock(return_value=PartyAddContext(party=party))),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=add_launcher_ctx, args="zak add")
    add_view = add_launcher_ctx.reply.await_args.kwargs["view"]
    assert isinstance(add_view, PartyLauncherView)
    assert add_view.mode == "add"
    assert add_view.party == party
    assert is_mention_command_succeeded(context=add_launcher_ctx) is True
    add_view.stop()

    add_launcher_perm_ctx = _make_context()
    with patch(
        "handlers.party.mention.prepare_party_add",
        new=AsyncMock(side_effect=PartyError.permission_denied(action="add", alias="zak")),
    ):
        await handle_mention_party(bot=bot, context=add_launcher_perm_ctx, args="zak add")
    assert "Only a party leader or a server admin can add `zak`." in add_launcher_perm_ctx.reply.await_args.args[0]
    assert is_mention_command_succeeded(context=add_launcher_perm_ctx) is False

    # add (with added members -> marked succeeded immediately even if reply fails)
    target_id = 333333333333333333
    add_ctx = _make_context()
    target_member = _make_member(target_id, display_name="Bob")
    add_ctx.guild.get_member = MagicMock(return_value=target_member)
    add_res = AddPartyMembersOutcome(
        party=party,
        added_user_ids=(target_id,),
        skipped_user_ids=(),
    )
    with (
        patch("handlers.party.mention.add_members_to_party", new=AsyncMock(return_value=add_res)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
        patch("handlers.party.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_mention_party(bot=bot, context=add_ctx, args=f"zak add <@{target_id}>")
    assert is_mention_command_succeeded(context=add_ctx) is True

    # add (all skipped, reply fails -> unmarked; reply succeeds -> marked)
    skip_fail_ctx = _make_context()
    skip_fail_ctx.guild.get_member = MagicMock(return_value=target_member)
    skip_res = AddPartyMembersOutcome(
        party=party,
        added_user_ids=(),
        skipped_user_ids=(target_id,),
    )
    with (
        patch("handlers.party.mention.add_members_to_party", new=AsyncMock(return_value=skip_res)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
        patch("handlers.party.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_mention_party(bot=bot, context=skip_fail_ctx, args=f"zak add <@{target_id}>")
    assert is_mention_command_succeeded(context=skip_fail_ctx) is False

    skip_ok_ctx = _make_context()
    skip_ok_ctx.guild.get_member = MagicMock(return_value=target_member)
    with (
        patch("handlers.party.mention.add_members_to_party", new=AsyncMock(return_value=skip_res)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=skip_ok_ctx, args=f"zak add <@{target_id}>")
    assert is_mention_command_succeeded(context=skip_ok_ctx) is True

    # remove (supports departed user IDs without guild.get_member)
    departed_id = 444444444444444444
    remove_ctx = _make_context()
    remove_res = RemovePartyMemberResult(
        party=party,
        removed_user_id=departed_id,
        self_removed=False,
        is_leaderless=False,
        became_empty=False,
        is_private=False,
    )
    with (
        patch("handlers.party.mention.remove_member_from_party", new=AsyncMock(return_value=remove_res)) as mock_remove,
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=remove_ctx, args=f"zak kick <@{departed_id}>")
    mock_remove.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=remove_ctx.guild, bot=bot),
        actor=remove_ctx.author,
        party=PartyByAlias("zak"),
        target=departed_id,
    )
    assert f"Removed <@{departed_id}>" in remove_ctx.reply.await_args.kwargs["embed"].description
    assert is_mention_command_succeeded(context=remove_ctx) is True

    # promote changed vs noop
    promote_ctx = _make_context()
    promote_ctx.guild.get_member = MagicMock(return_value=target_member)
    promote_changed = PromotePartyLeadersOutcome(
        party=party,
        promoted_user_ids=(target_id,),
        skipped_leader_ids=(),
    )
    with (
        patch("handlers.party.mention.promote_members_to_leaders", new=AsyncMock(return_value=promote_changed)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=promote_ctx, args=f"zak promote <@{target_id}>")
    assert f"Promoted <@{target_id}> to leader" in promote_ctx.reply.await_args.kwargs["embed"].description
    assert is_mention_command_succeeded(context=promote_ctx) is True

    promote_noop_ctx = _make_context()
    promote_noop_ctx.guild.get_member = MagicMock(return_value=target_member)
    promote_unchanged = PromotePartyLeadersOutcome(
        party=party,
        promoted_user_ids=(),
        skipped_leader_ids=(target_id,),
    )
    with (
        patch("handlers.party.mention.promote_members_to_leaders", new=AsyncMock(return_value=promote_unchanged)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
        patch("handlers.party.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_mention_party(bot=bot, context=promote_noop_ctx, args=f"zak promote <@{target_id}>")
    assert is_mention_command_succeeded(context=promote_noop_ctx) is False

    # demote changed (departed supported) vs noop
    demote_ctx = _make_context()
    demote_changed = DemotePartyLeadersOutcome(
        party=party,
        demoted_user_ids=(departed_id,),
        skipped_non_leader_ids=(),
        became_leaderless=True,
    )
    with (
        patch(
            "handlers.party.mention.demote_leaders_from_party",
            new=AsyncMock(return_value=demote_changed),
        ) as mock_dem,
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=demote_ctx, args=f"zak demote <@{departed_id}>")
    mock_dem.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=demote_ctx.guild, bot=bot),
        actor=demote_ctx.author,
        party=PartyByAlias("zak"),
        targets=(departed_id,),
    )
    assert f"Demoted <@{departed_id}> from leader" in demote_ctx.reply.await_args.kwargs["embed"].description
    assert is_mention_command_succeeded(context=demote_ctx) is True

    demote_noop_ctx = _make_context()
    demote_unchanged = DemotePartyLeadersOutcome(
        party=party,
        demoted_user_ids=(),
        skipped_non_leader_ids=(departed_id,),
        became_leaderless=False,
    )
    with (
        patch("handlers.party.mention.demote_leaders_from_party", new=AsyncMock(return_value=demote_unchanged)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
        patch("handlers.party.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_mention_party(bot=bot, context=demote_noop_ctx, args=f"zak demote <@{departed_id}>")
    assert is_mention_command_succeeded(context=demote_noop_ctx) is False

    # move / mv changed vs noop + PartyError
    src_party = party
    dst_party = make_party(
        id=uuid4(),
        server_id=111,
        name="Horntail Run",
        alias="ht",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=[222],
        members=[party.members[0]],
        created_by=222,
        created_at=party.created_at,
        updated_at=party.updated_at,
    )

    move_ctx = _make_context()
    move_ctx.guild.get_member = MagicMock(return_value=target_member)
    move_changed = MovePartyMemberOutcome(
        from_party=src_party,
        to_party=dst_party,
        target_user_id=target_id,
        removed_from_source=True,
        added_to_destination=True,
        source_is_leaderless=False,
        source_became_empty=False,
        source_is_private=False,
    )
    with (
        patch(
            "handlers.party.mention.move_member_between_parties", new=AsyncMock(return_value=move_changed)
        ) as mock_mv,
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
        patch("handlers.party.mention.send_non_pinging_reply", new=AsyncMock(return_value=MagicMock())) as mock_reply,
    ):
        await handle_mention_party(bot=bot, context=move_ctx, args=f"move <@{target_id}> zak ht")
    mock_mv.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=move_ctx.guild, bot=bot),
        actor=move_ctx.author,
        from_party=PartyByAlias("zak"),
        to_party=PartyByAlias("ht"),
        target=target_member,
    )
    assert mock_reply.await_args is not None
    assert f"Moved <@{target_id}> from **Zakum Run** (`zak`) to **Horntail Run** (`ht`)" in (
        mock_reply.await_args.kwargs["embed"].description
    )
    assert is_mention_command_succeeded(context=move_ctx) is True

    # Changed move marks succeeded immediately even if reply returns None
    mv_fail_reply_ctx = _make_context()
    mv_fail_reply_ctx.guild.get_member = MagicMock(return_value=target_member)
    with (
        patch("handlers.party.mention.move_member_between_parties", new=AsyncMock(return_value=move_changed)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
        patch("handlers.party.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_mention_party(bot=bot, context=mv_fail_reply_ctx, args=f"mv <@{target_id}> zak ht")
    assert is_mention_command_succeeded(context=mv_fail_reply_ctx) is True

    # No-op move stays unmarked when reply fails and marks succeeded when reply succeeds
    move_noop = MovePartyMemberOutcome(
        from_party=src_party,
        to_party=dst_party,
        target_user_id=target_id,
        removed_from_source=False,
        added_to_destination=False,
        source_is_leaderless=False,
        source_became_empty=False,
        source_is_private=False,
    )
    mv_noop_fail_ctx = _make_context()
    mv_noop_fail_ctx.guild.get_member = MagicMock(return_value=target_member)
    with (
        patch("handlers.party.mention.move_member_between_parties", new=AsyncMock(return_value=move_noop)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
        patch("handlers.party.mention.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_mention_party(bot=bot, context=mv_noop_fail_ctx, args=f"mv <@{target_id}> zak ht")
    assert is_mention_command_succeeded(context=mv_noop_fail_ctx) is False

    mv_noop_ok_ctx = _make_context()
    mv_noop_ok_ctx.guild.get_member = MagicMock(return_value=target_member)
    with (
        patch("handlers.party.mention.move_member_between_parties", new=AsyncMock(return_value=move_noop)),
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=mv_noop_ok_ctx, args=f"mv <@{target_id}> zak ht")
    assert f"<@{target_id}> is already in **Horntail Run** (`ht`)." in (
        mv_noop_ok_ctx.reply.await_args.kwargs["embed"].description
    )
    assert is_mention_command_succeeded(context=mv_noop_ok_ctx) is True

    # move PartyError sends non-pinging plain error reply and stays unmarked
    mv_err_ctx = _make_context()
    mv_err_ctx.guild.get_member = MagicMock(return_value=target_member)
    with patch(
        "handlers.party.mention.move_member_between_parties",
        new=AsyncMock(side_effect=PartyError.same_party(alias="zak")),
    ):
        await handle_mention_party(bot=bot, context=mv_err_ctx, args=f"move <@{target_id}> zak zak")
    assert "must be different (`zak`)" in mv_err_ctx.reply.await_args.args[0]
    assert is_mention_command_succeeded(context=mv_err_ctx) is False


async def test_handle_mention_party_service_errors_stay_unmarked_and_unexpected_errors_propagate():
    bot = _make_bot()

    not_found_ctx = _make_context()
    with patch(
        "handlers.party.mention.load_party_info_card",
        new=AsyncMock(
            side_effect=PartyError.not_found(alias="missing"),
        ),
    ):
        await handle_mention_party(bot=bot, context=not_found_ctx, args="missing")
    assert "Could not find a party with alias `missing`." in not_found_ctx.reply.await_args.args[0]
    assert is_mention_command_succeeded(context=not_found_ctx) is False

    perm_ctx = _make_context()
    with patch(
        "handlers.party.mention.prepare_party_edit",
        new=AsyncMock(
            side_effect=PartyError.permission_denied(action="edit", alias="zak"),
        ),
    ):
        await handle_mention_party(bot=bot, context=perm_ctx, args="zak edit")
    assert "Only a party leader or a server admin can edit `zak`." in perm_ctx.reply.await_args.args[0]
    assert is_mention_command_succeeded(context=perm_ctx) is False

    db_err_ctx = _make_context()
    with (
        patch("handlers.party.mention.load_server_parties_page", new=AsyncMock(side_effect=RuntimeError("db down"))),
        pytest.raises(RuntimeError, match="db down"),
    ):
        await handle_mention_party(bot=bot, context=db_err_ctx, args="list")
    assert is_mention_command_succeeded(context=db_err_ctx) is False

    # Leaked non-PartyError ServiceError is not caught by `except PartyError`.
    foreign_err_ctx = _make_context()
    with (
        patch("handlers.party.mention.load_server_parties_page", new=AsyncMock(side_effect=AdminPermissionError())),
        pytest.raises(AdminPermissionError),
    ):
        await handle_mention_party(bot=bot, context=foreign_err_ctx, args="list")
    assert is_mention_command_succeeded(context=foreign_err_ctx) is False


async def test_handle_mention_party_attributes_known_subcommand_on_parse_rejections():
    from data.metrics.constants import MetricOutcome
    from handlers.common import get_command_metric_outcome, get_mention_metric_command

    bot = _make_bot()

    missing_alias_ctx = _make_context()
    await handle_mention_party(bot=bot, context=missing_alias_ctx, args="join")
    assert get_mention_metric_command(context=missing_alias_ctx) == "party.join"
    assert get_command_metric_outcome(target=missing_alias_ctx) is MetricOutcome.REJECTED

    missing_target_ctx = _make_context()
    missing_target_ctx.guild.get_member = MagicMock(return_value=None)
    missing_target_ctx.guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(), "missing"))
    await handle_mention_party(bot=bot, context=missing_target_ctx, args="kpq promote <@999>")
    assert get_mention_metric_command(context=missing_target_ctx) == "party.promote"
    assert get_command_metric_outcome(target=missing_target_ctx) is MetricOutcome.REJECTED

    unknown_action_ctx = _make_context()
    await handle_mention_party(bot=bot, context=unknown_action_ctx, args="kpq bogus")
    assert get_mention_metric_command(context=unknown_action_ctx) is None
    assert get_command_metric_outcome(target=unknown_action_ctx) is MetricOutcome.REJECTED

    alias_first_avail_ctx = _make_context()
    await handle_mention_party(bot=bot, context=alias_first_avail_ctx, args="avail zak")
    assert get_mention_metric_command(context=alias_first_avail_ctx) == "party.availability"
    assert get_command_metric_outcome(target=alias_first_avail_ctx) is MetricOutcome.REJECTED
    assert "Usage: `party <alias> avail [when]`" in alias_first_avail_ctx.reply.await_args.args[0]
    assert is_mention_command_succeeded(context=alias_first_avail_ctx) is False


async def test_handle_mention_party_availability_success_warnings_and_errors():
    bot = _make_bot()
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    summary = PartySummary(
        party_id=uuid4(),
        server_id=111,
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(222,),
        member_count=1,
    )
    entry = AvailablePartyMemberEntry(
        user_id=222,
        display_name="Alice",
        available_until_utc=curr_time + timedelta(hours=2),
        remaining=timedelta(hours=2),
    )
    avail_res = PartyAvailabilityResult(
        summary=summary,
        target_utc=curr_time + timedelta(hours=2),
        is_now=False,
        entries=(entry,),
        role_warnings=("expired_role_unassign_failed",),
    )

    # `zak avail in 2hrs` renders PartyAvailabilityView + role warning embed and marks succeeded
    ok_ctx = _make_context()
    with (
        patch("handlers.party.mention.load_party_availability", new=AsyncMock(return_value=avail_res)) as mock_load,
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=ok_ctx, args="zak avail in 2hrs")

    mock_load.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=ok_ctx.guild, bot=bot),
        requester=ok_ctx.author,
        party=PartyByAlias("zak"),
        raw_when="in 2hrs",
    )
    assert get_mention_metric_command(context=ok_ctx) == "party.availability"
    assert ok_ctx.reply.await_count == 2
    avail_view = ok_ctx.reply.await_args_list[0].kwargs["view"]
    assert isinstance(avail_view, PartyAvailabilityView)
    assert "expired temporary member(s)" in ok_ctx.reply.await_args_list[1].kwargs["embed"].description
    assert is_mention_command_succeeded(context=ok_ctx) is True
    avail_view.stop()

    # `zak availability` defaults raw_when=None
    now_res = PartyAvailabilityResult(summary=summary, target_utc=curr_time, is_now=True)
    now_ctx = _make_context()
    with (
        patch("handlers.party.mention.load_party_availability", new=AsyncMock(return_value=now_res)) as mock_now,
        patch("handlers.party.mention.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_mention_party(bot=bot, context=now_ctx, args="zak availability")
    mock_now.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=now_ctx.guild, bot=bot),
        requester=now_ctx.author,
        party=PartyByAlias("zak"),
        raw_when=None,
    )
    assert now_ctx.reply.await_count == 1
    assert is_mention_command_succeeded(context=now_ctx) is True
    now_ctx.reply.await_args.kwargs["view"].stop()

    # PartyError & AvailabilityError reply without marking succeeded
    not_found_ctx = _make_context()
    with patch(
        "handlers.party.mention.load_party_availability",
        new=AsyncMock(side_effect=PartyError.not_found(alias="zak")),
    ):
        await handle_mention_party(bot=bot, context=not_found_ctx, args="zak avail")
    assert "Could not find a party with alias `zak`." in not_found_ctx.reply.await_args.args[0]
    assert get_command_metric_outcome(target=not_found_ctx) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=not_found_ctx) is False

    tz_ctx = _make_context()
    with patch(
        "handlers.party.mention.load_party_availability",
        new=AsyncMock(side_effect=AvailabilityError.timezone_required(user_id=222, action="find")),
    ):
        await handle_mention_party(bot=bot, context=tz_ctx, args="zak avail")
    assert "set your timezone first" in tz_ctx.reply.await_args.args[0]
    assert get_command_metric_outcome(target=tz_ctx) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=tz_ctx) is False

    bad_when_ctx = _make_context()
    with patch(
        "handlers.party.mention.load_party_availability",
        new=AsyncMock(
            side_effect=AvailabilityError.invalid_find_time(
                reason=AvailabilityFindTimeReason.MISSING_TIME,
                token="tomorrow",
            )
        ),
    ):
        await handle_mention_party(bot=bot, context=bad_when_ctx, args="zak avail tomorrow")
    assert "Please include a time" in bad_when_ctx.reply.await_args.args[0]
    assert get_command_metric_outcome(target=bad_when_ctx) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=bad_when_ctx) is False

    rot_view_ctx = _make_context()
    with patch(
        "handlers.party.mention.load_party_info_card",
        new=AsyncMock(side_effect=PartyError.rotation_party(alias="grind", action="view", channel_id=555)),
    ):
        await handle_mention_party(bot=bot, context=rot_view_ctx, args="grind")
    assert "Use `/rotation view grind` instead." in rot_view_ctx.reply.await_args.args[0]
    assert get_command_metric_outcome(target=rot_view_ctx) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=rot_view_ctx) is False

    rot_avail_ctx = _make_context()
    with patch(
        "handlers.party.mention.load_party_availability",
        new=AsyncMock(side_effect=PartyError.rotation_party(alias="grind", action="availability", channel_id=555)),
    ):
        await handle_mention_party(bot=bot, context=rot_avail_ctx, args="grind avail")
    assert "Use `/rotation availability` in <#555> instead." in rot_avail_ctx.reply.await_args.args[0]
    assert get_command_metric_outcome(target=rot_avail_ctx) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=rot_avail_ctx) is False
