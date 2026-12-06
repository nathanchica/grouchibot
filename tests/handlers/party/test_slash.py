from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from bson import ObjectId
from discord import app_commands
from discord.ext import commands

from db.constants import PartyAccess, PartyCategory, PartyMembershipType
from db.models import Party, PartyMember
from db.parties import PartyInfoSummary, PartyListEntry, PartyListPage
from handlers.party.slash import (
    handle_slash_party_add,
    handle_slash_party_alias_autocomplete,
    handle_slash_party_announce,
    handle_slash_party_create,
    handle_slash_party_delete,
    handle_slash_party_demote,
    handle_slash_party_edit,
    handle_slash_party_join,
    handle_slash_party_leave,
    handle_slash_party_list,
    handle_slash_party_promote,
    handle_slash_party_remove,
    handle_slash_party_self,
    handle_slash_party_view,
)
from services.party.actions import (
    AddPartyMembersOutcome,
    CreatePartyResult,
    DeletePartyResult,
    DemotePartyLeadersOutcome,
    EditPartyResult,
    JoinPartyResult,
    LeavePartyResult,
    PartyAnnounceResult,
    PartyDeleteContext,
    PartyEditContext,
    PartyInfoCardData,
    PartyJoinContext,
    PartyListViewData,
    PartySelfInfoResult,
    PromotePartyLeadersOutcome,
    RemovePartyMemberResult,
)
from services.party.errors import NotPartyMemberError, PartyNotFoundError, PartyPermissionError, PrivatePartyJoinError
from utils.constants import GENERIC_ERROR, GUILD_ONLY_ERROR
from views.party.delete_view import PartyDeleteConfirmView
from views.party.info_view import PartyInfoView
from views.party.list_view import PartyListView
from views.party.modals import CreatePartyModal, EditPartyModal, JoinPartyModal
from views.party.self_view import PartySelfView


def _make_bot() -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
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
    return member


def _make_interaction(
    *,
    guild_id: int | None = 111,
    raw_guild_id: int | None = None,
    actor_id: int = 222,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id is None:
        interaction.guild = None
        interaction.guild_id = raw_guild_id
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        guild.get_member = MagicMock(return_value=None)
        guild.get_role = MagicMock(return_value=None)
        interaction.guild = guild
        interaction.guild_id = guild_id

    interaction.user = _make_member(actor_id)
    interaction.client = _make_bot()
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.original_response = AsyncMock(return_value=MagicMock(spec=discord.Message))
    interaction.edit_original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return interaction


def _make_party(*, alias: str = "zak") -> Party:
    now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
    member = PartyMember(
        user_id="222",
        membership_type=PartyMembershipType.PERMANENT,
        joined_at=now,
        expires_at=None,
        bio="Bishop",
    )
    return Party(
        _id=ObjectId(),
        server_id="111",
        name="Zakum Run",
        alias=alias,
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description="Bring potions",
        leader_ids=["222"],
        members=[member],
        created_by="222",
        created_at=now,
        updated_at=now,
    )


async def test_autocomplete_returns_scoped_formatted_choices_and_handles_edge_cases():
    db = MagicMock()

    # Missing DB or DM guild returns [].
    dm_ix = _make_interaction(guild_id=None, raw_guild_id=None)
    assert (
        await handle_slash_party_alias_autocomplete(
            db=None,
            interaction=_make_interaction(),
            current="z",
            scope="all",
        )
        == []
    )
    assert await handle_slash_party_alias_autocomplete(db=db, interaction=dm_ix, current="z", scope="all") == []

    # Uncached guild uses interaction.guild_id, formats private lock, truncates at 100 chars, caps at 25.
    entries = [
        PartyListEntry(
            party_id=ObjectId(),
            server_id="999",
            name="Private Long Name " + ("x" * 120),
            alias="priv1",
            category=PartyCategory.BOSS,
            access=PartyAccess.PRIVATE,
            member_count=3,
            leader_ids=("222",),
        )
    ] + [
        PartyListEntry(
            party_id=ObjectId(),
            server_id="999",
            name=f"Party {i}",
            alias=f"p{i:02d}",
            category=PartyCategory.OTHER,
            access=PartyAccess.PUBLIC,
            member_count=1,
            leader_ids=("222",),
        )
        for i in range(30)
    ]
    uncached_ix = _make_interaction(guild_id=None, raw_guild_id=999)
    with patch(
        "handlers.party.slash.load_party_autocomplete_candidates",
        new=AsyncMock(return_value=entries),
    ) as mock_load:
        choices = await handle_slash_party_alias_autocomplete(
            db=db,
            interaction=uncached_ix,
            current="p",
            scope="leader_or_admin",
        )

    mock_load.assert_awaited_once_with(
        db=db,
        guild_id=999,
        user=uncached_ix.user,
        scope="leader_or_admin",
        prefix="p",
    )
    assert len(choices) == 25
    assert all(isinstance(c, app_commands.Choice) for c in choices)
    assert choices[0].value == "priv1"
    assert choices[0].name.startswith("priv1 🔒 — Private Long Name ")
    assert choices[0].name.endswith("…")
    assert len(choices[0].name) == 100
    assert choices[1].name == "p00 — Party 0"
    assert choices[1].value == "p00"

    # Exceptions fail safely with [].
    with patch(
        "handlers.party.slash.load_party_autocomplete_candidates",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        assert (
            await handle_slash_party_alias_autocomplete(
                db=db,
                interaction=_make_interaction(),
                current="",
                scope="member",
            )
            == []
        )


async def test_slash_handlers_reject_outside_guild():
    bot = _make_bot()
    db = bot.db
    member = _make_member(333)
    user = MagicMock(spec=discord.User, id=333)

    calls = [
        handle_slash_party_create(bot=bot, interaction=_make_interaction(guild_id=None)),
        handle_slash_party_list(db=db, interaction=_make_interaction(guild_id=None)),
        handle_slash_party_view(bot=bot, interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_join(db=db, interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_leave(db=db, interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_self(db=db, interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_add(db=db, interaction=_make_interaction(guild_id=None), alias="zak", user=member),
        handle_slash_party_remove(db=db, interaction=_make_interaction(guild_id=None), alias="zak", user=user),
        handle_slash_party_edit(db=db, interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_promote(db=db, interaction=_make_interaction(guild_id=None), alias="zak", user=member),
        handle_slash_party_demote(db=db, interaction=_make_interaction(guild_id=None), alias="zak", user=user),
        handle_slash_party_delete(db=db, interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_announce(db=db, interaction=_make_interaction(guild_id=None), alias="zak", message="hi"),
    ]
    for coro in calls:
        await coro

    # Spot-check a fresh DM interaction sends GUILD_ONLY_ERROR ephemerally without deferring.
    dm_ix = _make_interaction(guild_id=None)
    await handle_slash_party_view(bot=bot, interaction=dm_ix, alias="zak")
    dm_ix.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)
    dm_ix.response.defer.assert_not_awaited()


async def test_slash_modal_create_join_edit_open_modals_without_defer_and_post_public_results():
    bot = _make_bot()
    party = _make_party()

    # /party create
    create_ix = _make_interaction()
    await handle_slash_party_create(bot=bot, interaction=create_ix)
    create_ix.response.defer.assert_not_awaited()
    create_modal = create_ix.response.send_modal.await_args.args[0]
    assert isinstance(create_modal, CreatePartyModal)
    assert create_modal.author_id == 222

    submit_ix = _make_interaction(response_done=False)
    created_msg = MagicMock(spec=discord.Message)
    submit_ix.original_response = AsyncMock(return_value=created_msg)
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        await create_modal.on_success(submit_ix, CreatePartyResult(party=party))
    submit_ix.response.send_message.assert_awaited_once()
    sent_view = submit_ix.response.send_message.await_args.kwargs["view"]
    assert isinstance(sent_view, PartyInfoView)
    assert sent_view.message is created_msg
    sent_view.stop()

    # /party create followup branch when response.is_done() is True
    submit_done_ix = _make_interaction(response_done=True)
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        await create_modal.on_success(submit_done_ix, CreatePartyResult(party=party))
    submit_done_ix.followup.send.assert_awaited_once()
    assert submit_done_ix.followup.send.await_args.kwargs["wait"] is True
    done_view = submit_done_ix.followup.send.await_args.kwargs["view"]
    assert isinstance(done_view, PartyInfoView)
    done_view.stop()

    # /party join error before modal -> ephemeral notice without defer
    bad_join_ix = _make_interaction()
    with patch(
        "handlers.party.slash.prepare_party_join",
        new=AsyncMock(side_effect=PrivatePartyJoinError(alias="zak")),
    ):
        await handle_slash_party_join(db=bot.db, interaction=bad_join_ix, alias="zak")
    bad_join_ix.response.send_message.assert_awaited_once()
    assert bad_join_ix.response.send_message.await_args.kwargs["ephemeral"] is True
    bad_join_ix.response.send_modal.assert_not_awaited()

    # /party join success -> opens modal, submits public non-pinging embed
    join_ix = _make_interaction()
    with patch("handlers.party.slash.prepare_party_join", new=AsyncMock(return_value=PartyJoinContext(party=party))):
        await handle_slash_party_join(db=bot.db, interaction=join_ix, alias="zak")
    join_ix.response.defer.assert_not_awaited()
    join_modal = join_ix.response.send_modal.await_args.args[0]
    assert isinstance(join_modal, JoinPartyModal)

    join_submit_ix = _make_interaction()
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        await join_modal.on_success(
            join_submit_ix,
            JoinPartyResult(party=party, member=party.members[0]),
        )
    join_embed = join_submit_ix.response.send_message.await_args.kwargs["embed"]
    assert "<@222> joined **Zakum Run** (`zak`)" in join_embed.description
    allowed = join_submit_ix.response.send_message.await_args.kwargs["allowed_mentions"]
    assert not allowed.users and not allowed.roles and not allowed.everyone

    # /party edit unexpected error -> generic ephemeral notice; success -> opens modal + public embed
    err_edit_ix = _make_interaction()
    with patch("handlers.party.slash.prepare_party_edit", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_party_edit(db=bot.db, interaction=err_edit_ix, alias="zak")
    err_edit_ix.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    edit_ix = _make_interaction()
    with patch("handlers.party.slash.prepare_party_edit", new=AsyncMock(return_value=PartyEditContext(party=party))):
        await handle_slash_party_edit(db=bot.db, interaction=edit_ix, alias="zak")
    edit_ix.response.defer.assert_not_awaited()
    edit_modal = edit_ix.response.send_modal.await_args.args[0]
    assert isinstance(edit_modal, EditPartyModal)

    edit_submit_ix = _make_interaction(response_done=True)
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        await edit_modal.on_success(edit_submit_ix, EditPartyResult(previous=party, party=party))
    edit_embed = edit_submit_ix.followup.send.await_args.kwargs["embed"]
    assert "Updated party **Zakum Run** (`zak`)" in edit_embed.description


async def test_slash_public_deferred_handlers_list_view_leave_add_remove_promote_demote_and_errors():
    bot = _make_bot()
    db = bot.db
    party = _make_party()
    entry = PartyListEntry(
        party_id=ObjectId(),
        server_id="111",
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=1,
        leader_ids=("222",),
    )

    # /party list (single page stays active for filter/create controls and wires bot)
    list_ix = _make_interaction()
    with (
        patch(
            "handlers.party.slash.load_server_parties_page",
            new=AsyncMock(
                return_value=PartyListViewData(
                    page=PartyListPage(entries=(entry,), page=0, page_size=25, total_count=1, total_pages=1)
                )
            ),
        ),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_list(db=db, interaction=list_ix)
    list_ix.response.defer.assert_awaited_once_with()
    list_view = list_ix.followup.send.await_args.kwargs["view"]
    assert isinstance(list_view, PartyListView)
    assert list_view.bot is list_ix.client
    assert list_view.is_finished() is False
    list_view.stop()

    # /party view
    view_ix = _make_interaction()
    summary = PartyInfoSummary(
        party_id=party.id,
        server_id="111",
        name=party.name,
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=party.description,
        leader_ids=("222",),
        member_count=1,
    )
    with (
        patch(
            "handlers.party.slash.load_party_info_card",
            new=AsyncMock(return_value=PartyInfoCardData(summary=summary, display_names={"222": "Alice"})),
        ),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_view(bot=bot, interaction=view_ix, alias="zak")
    view_ix.response.defer.assert_awaited_once_with()
    info_view = view_ix.followup.send.await_args.kwargs["view"]
    assert isinstance(info_view, PartyInfoView)
    info_view.stop()

    # /party view error deletes deferred placeholder and sends ephemeral followup
    err_view_ix = _make_interaction()
    with patch(
        "handlers.party.slash.load_party_info_card",
        new=AsyncMock(side_effect=PartyNotFoundError(alias="nope")),
    ):
        await handle_slash_party_view(bot=bot, interaction=err_view_ix, alias="nope")
    err_view_ix.delete_original_response.assert_awaited_once()
    assert err_view_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert "Could not find a party with alias `nope`." in err_view_ix.followup.send.await_args.args[0]

    # /party leave
    leave_ix = _make_interaction()
    leave_res = LeavePartyResult(
        party=party,
        was_leader=True,
        became_leaderless=True,
        became_empty=True,
        is_private=True,
    )
    with (
        patch("handlers.party.slash.leave_server_party", new=AsyncMock(return_value=leave_res)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_leave(db=db, interaction=leave_ix, alias="zak")
    assert "only a server admin can rejoin" in leave_ix.followup.send.await_args.kwargs["embed"].description

    # /party add
    add_ix = _make_interaction()
    target_member = _make_member(333, display_name="Bob")
    add_res = AddPartyMembersOutcome(
        party=party,
        added_user_ids=("333",),
        skipped_user_ids=(),
    )
    with (
        patch("handlers.party.slash.add_members_to_party", new=AsyncMock(return_value=add_res)) as mock_add,
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_add(db=db, interaction=add_ix, alias="zak", user=target_member)
    mock_add.assert_awaited_once_with(
        db=db,
        guild_id=111,
        actor=add_ix.user,
        targets=(target_member,),
        alias="zak",
    )
    assert "Added <@333>" in add_ix.followup.send.await_args.kwargs["embed"].description

    # /party remove (accepts discord.User for departed members)
    remove_ix = _make_interaction()
    departed_user = MagicMock(spec=discord.User)
    departed_user.id = 444
    departed_user.bot = False
    departed_user.system = False
    remove_res = RemovePartyMemberResult(
        party=party,
        removed_user_id="444",
        self_removed=False,
        was_leader=False,
        became_leaderless=False,
        became_empty=False,
        is_private=False,
    )
    with (
        patch("handlers.party.slash.remove_member_from_party", new=AsyncMock(return_value=remove_res)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_remove(db=db, interaction=remove_ix, alias="zak", user=departed_user)
    assert "Removed <@444>" in remove_ix.followup.send.await_args.kwargs["embed"].description

    # /party promote + /party demote + unexpected exception fallback
    promote_ix = _make_interaction()
    promote_res = PromotePartyLeadersOutcome(party=party, promoted_user_ids=("333",), skipped_leader_ids=())
    with (
        patch("handlers.party.slash.promote_members_to_leaders", new=AsyncMock(return_value=promote_res)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_promote(db=db, interaction=promote_ix, alias="zak", user=target_member)
    assert "Promoted <@333> to leader" in promote_ix.followup.send.await_args.kwargs["embed"].description

    demote_ix = _make_interaction()
    demote_res = DemotePartyLeadersOutcome(
        party=party,
        demoted_user_ids=("444",),
        skipped_non_leader_ids=(),
        became_leaderless=False,
    )
    with (
        patch("handlers.party.slash.demote_leaders_from_party", new=AsyncMock(return_value=demote_res)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_demote(db=db, interaction=demote_ix, alias="zak", user=departed_user)
    assert "Demoted <@444> from leader" in demote_ix.followup.send.await_args.kwargs["embed"].description

    err_promote_ix = _make_interaction()
    with patch("handlers.party.slash.promote_members_to_leaders", new=AsyncMock(side_effect=RuntimeError("db err"))):
        await handle_slash_party_promote(db=db, interaction=err_promote_ix, alias="zak", user=target_member)
    err_promote_ix.delete_original_response.assert_awaited_once()
    err_promote_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)


async def test_slash_announce_chunks_and_delivery_failures():
    db = MagicMock()
    party = _make_party()
    member_ids = tuple(str(1000 + i) for i in range(85))
    announce_res = PartyAnnounceResult(
        party=party,
        actor_id="222",
        message="Starting soon!",
        member_user_ids=member_ids,
    )

    ok_ix = _make_interaction()
    with patch("handlers.party.slash.prepare_party_announce", new=AsyncMock(return_value=announce_res)):
        await handle_slash_party_announce(db=db, interaction=ok_ix, alias="zak", message="Starting soon!")
    ok_ix.response.defer.assert_awaited_once_with()
    assert ok_ix.followup.send.await_count == 2
    first_call = ok_ix.followup.send.await_args_list[0]
    second_call = ok_ix.followup.send.await_args_list[1]
    assert len(first_call.kwargs["allowed_mentions"].users) == 80
    assert len(second_call.kwargs["allowed_mentions"].users) == 5
    assert second_call.args[0].startswith("^ ")

    # Chunk 0 failure deletes thinking placeholder and sends generic ephemeral error.
    fail0_ix = _make_interaction()
    fail0_ix.followup.send = AsyncMock(side_effect=[discord.HTTPException(MagicMock(status=500), "send failed"), None])
    with patch("handlers.party.slash.prepare_party_announce", new=AsyncMock(return_value=announce_res)):
        await handle_slash_party_announce(db=db, interaction=fail0_ix, alias="zak", message="Starting soon!")
    fail0_ix.delete_original_response.assert_awaited_once()
    assert fail0_ix.followup.send.await_args_list[1].kwargs["ephemeral"] is True

    # Overflow failure does not delete original response since chunk 0 succeeded.
    fail_overflow_ix = _make_interaction()
    fail_overflow_ix.followup.send = AsyncMock(
        side_effect=[MagicMock(spec=discord.Message), discord.HTTPException(MagicMock(status=500), "overflow")]
    )
    with patch("handlers.party.slash.prepare_party_announce", new=AsyncMock(return_value=announce_res)):
        await handle_slash_party_announce(db=db, interaction=fail_overflow_ix, alias="zak", message="Starting soon!")
    fail_overflow_ix.delete_original_response.assert_not_awaited()


async def test_slash_ephemeral_self_and_delete_handlers():
    db = MagicMock()
    party = _make_party()

    # /party self success
    self_ix = _make_interaction()
    self_info = PartySelfInfoResult(party=party, member=party.members[0], is_leader=True)
    with (
        patch("handlers.party.slash.get_party_self_info", new=AsyncMock(return_value=self_info)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x445566)),
    ):
        await handle_slash_party_self(db=db, interaction=self_ix, alias="zak")
    self_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    self_view = self_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(self_view, PartySelfView)
    assert self_view.is_ephemeral is True
    assert self_view.interaction is self_ix
    assert self_view.display_name == "Alice"
    assert self_view.thumbnail is not None
    assert self_view.thumbnail.media.url == "https://cdn.example/222.png"
    self_view.stop()

    # /party self PartyServiceError edits deferred ephemeral response without sending a second followup
    err_self_ix = _make_interaction(response_done=True)
    with patch(
        "handlers.party.slash.get_party_self_info",
        new=AsyncMock(side_effect=NotPartyMemberError(alias="zak", user_id="222", action="self")),
    ):
        await handle_slash_party_self(db=db, interaction=err_self_ix, alias="zak")
    err_self_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    err_self_ix.edit_original_response.assert_awaited_once()
    assert "You are not a member of `zak`." in err_self_ix.edit_original_response.await_args.kwargs["content"]
    err_self_allowed = err_self_ix.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert not err_self_allowed.users and not err_self_allowed.roles and not err_self_allowed.everyone
    err_self_ix.followup.send.assert_not_awaited()

    # /party self unexpected error edits deferred ephemeral response (and swallows HTTPException)
    exc_self_ix = _make_interaction(response_done=True)
    exc_self_ix.edit_original_response = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "edit err"))
    with patch("handlers.party.slash.get_party_self_info", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_party_self(db=db, interaction=exc_self_ix, alias="zak")
    exc_self_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    exc_self_ix.edit_original_response.assert_awaited_once()
    assert exc_self_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
    exc_self_ix.followup.send.assert_not_awaited()

    # /party delete renders ephemeral confirmation and posts public summary on confirm
    del_ix = _make_interaction()
    with (
        patch("handlers.party.slash.prepare_party_delete", new=AsyncMock(return_value=PartyDeleteContext(party=party))),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x445566)),
    ):
        await handle_slash_party_delete(db=db, interaction=del_ix, alias="zak")
    del_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    del_view = del_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(del_view, PartyDeleteConfirmView)
    assert del_view.is_ephemeral is True
    assert del_view.on_confirmed is not None

    confirm_ix = _make_interaction()
    await del_view.on_confirmed(confirm_ix, DeletePartyResult(party=party))
    confirm_ix.followup.send.assert_awaited_once()
    assert confirm_ix.followup.send.await_args.kwargs["ephemeral"] is False
    assert "Party **Zakum Run** (`zak`) was deleted." in confirm_ix.followup.send.await_args.kwargs["embed"].description

    # Public confirmation HTTPException is swallowed cleanly.
    confirm_ix.followup.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "err"))
    await del_view.on_confirmed(confirm_ix, DeletePartyResult(party=party))
    del_view.stop()

    # /party delete PartyServiceError edits deferred ephemeral response without sending a second followup
    perm_del_ix = _make_interaction(response_done=True)
    with patch(
        "handlers.party.slash.prepare_party_delete",
        new=AsyncMock(side_effect=PartyPermissionError(action="delete", alias="zak")),
    ):
        await handle_slash_party_delete(db=db, interaction=perm_del_ix, alias="zak")
    perm_del_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    perm_del_ix.edit_original_response.assert_awaited_once()
    assert (
        "Only a party leader or a server admin can delete `zak`."
        in perm_del_ix.edit_original_response.await_args.kwargs["content"]
    )
    perm_del_allowed = perm_del_ix.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert not perm_del_allowed.users and not perm_del_allowed.roles and not perm_del_allowed.everyone
    perm_del_ix.followup.send.assert_not_awaited()

    # /party delete unexpected error edits deferred ephemeral response without sending a second followup
    err_del_ix = _make_interaction(response_done=True)
    with patch("handlers.party.slash.prepare_party_delete", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_party_delete(db=db, interaction=err_del_ix, alias="zak")
    err_del_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    err_del_ix.edit_original_response.assert_awaited_once()
    assert err_del_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
    err_del_allowed = err_del_ix.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert not err_del_allowed.users and not err_del_allowed.roles and not err_del_allowed.everyone
    err_del_ix.followup.send.assert_not_awaited()
