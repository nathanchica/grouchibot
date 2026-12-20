import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest
from discord import app_commands
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party
from data.party.types import PartyListEntry, PartyListPage, PartySummary
from handlers.common import get_command_metric_outcome
from handlers.party.slash import (
    handle_slash_party_add,
    handle_slash_party_alias_autocomplete,
    handle_slash_party_availability,
    handle_slash_party_channel,
    handle_slash_party_create,
    handle_slash_party_delete,
    handle_slash_party_demote,
    handle_slash_party_edit,
    handle_slash_party_join,
    handle_slash_party_leave,
    handle_slash_party_list,
    handle_slash_party_move,
    handle_slash_party_move_from_autocomplete,
    handle_slash_party_move_to_autocomplete,
    handle_slash_party_promote,
    handle_slash_party_remove,
    handle_slash_party_self,
    handle_slash_party_view,
)
from services.availability.errors import AvailabilityError, AvailabilityFindTimeReason
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.party.errors import PartyError
from services.party.types import (
    AddPartyMembersOutcome,
    AvailablePartyMemberEntry,
    CreatePartyResult,
    DeletePartyResult,
    DemotePartyLeadersOutcome,
    EditPartyResult,
    JoinPartyResult,
    LeavePartyResult,
    MovePartyMemberOutcome,
    PartyAvailabilityResult,
    PartyByAlias,
    PartyChannelEditContext,
    PartyDeleteContext,
    PartyEditContext,
    PartyInfoCardData,
    PartyListViewData,
    PartySelfInfoResult,
    PromotePartyLeadersOutcome,
    RemovePartyMemberResult,
)
from tests.factories import make_party, make_party_member
from utils.constants import GENERIC_ERROR, GUILD_ONLY_ERROR
from views.party.availability_view import PartyAvailabilityView
from views.party.channel_view import PartyChannelEditView
from views.party.delete_view import PartyDeleteConfirmView
from views.party.info_view import PartyInfoView
from views.party.launcher_view import PartyLauncherView
from views.party.list_view import PartyListView
from views.party.modals import AddPartyMembersModal, CreatePartyModal, JoinPartyModal
from views.party.self_view import PartySelfView


def _make_bot() -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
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
    interaction.message = None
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


async def test_autocomplete_returns_scoped_formatted_choices_and_handles_edge_cases():
    # DM guild returns [].
    dm_ix = _make_interaction(guild_id=None, raw_guild_id=None)
    assert await handle_slash_party_alias_autocomplete(interaction=dm_ix, current="z", scope="all") == []

    # Uncached guild uses interaction.guild_id, formats private lock, truncates at 100 chars, caps at 25.
    entries = [
        PartyListEntry(
            party_id=uuid4(),
            server_id=999,
            name="Private Long Name " + ("x" * 120),
            alias="priv1",
            category=PartyCategory.BOSS,
            access=PartyAccess.PRIVATE,
            member_count=3,
            leader_ids=(222,),
        )
    ] + [
        PartyListEntry(
            party_id=uuid4(),
            server_id=999,
            name=f"Party {i}",
            alias=f"p{i:02d}",
            category=PartyCategory.OTHER,
            access=PartyAccess.PUBLIC,
            member_count=1,
            leader_ids=(222,),
        )
        for i in range(30)
    ]
    uncached_ix = _make_interaction(guild_id=None, raw_guild_id=999)
    with patch(
        "handlers.party.slash.load_party_autocomplete_candidates",
        new=AsyncMock(return_value=entries),
    ) as mock_load:
        choices = await handle_slash_party_alias_autocomplete(
            interaction=uncached_ix,
            current="p",
            scope="leader_or_admin",
        )

    mock_load.assert_awaited_once_with(
        ctx=GuildContext(guild_id=999, guild=None, bot=uncached_ix.client),
        user=uncached_ix.user,
        scope="leader_or_admin",
        prefix="p",
        member_user_id=None,
        exclude_alias=None,
    )
    assert len(choices) == 25
    assert all(isinstance(c, app_commands.Choice) for c in choices)
    assert all("\u2014" not in c.name for c in choices)
    assert choices[0].value == "priv1"
    assert choices[0].name.startswith("priv1 🔒 - Private Long Name ")
    assert choices[0].name.endswith("…")
    assert len(choices[0].name) == 100
    assert choices[1].name == "p00 - Party 0"
    assert choices[1].value == "p00"

    # Exceptions fail safely with [].
    with patch(
        "handlers.party.slash.load_party_autocomplete_candidates",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        assert (
            await handle_slash_party_alias_autocomplete(
                interaction=_make_interaction(),
                current="",
                scope="member",
            )
            == []
        )

    # exclude_alias is normalized and forwarded to load_party_autocomplete_candidates before capping.
    with patch(
        "handlers.party.slash.load_party_autocomplete_candidates",
        new=AsyncMock(return_value=entries[1:3]),
    ) as mock_load_excl:
        excluded_choices = await handle_slash_party_alias_autocomplete(
            interaction=_make_interaction(),
            current="",
            scope="all",
            exclude_alias="  PRIV1  ",
        )
    assert mock_load_excl.await_args is not None
    mock_load_excl.assert_awaited_once_with(
        ctx=GuildContext(
            guild_id=111,
            guild=mock_load_excl.await_args.kwargs["ctx"].guild,
            bot=mock_load_excl.await_args.kwargs["ctx"].bot,
        ),
        user=mock_load_excl.await_args.kwargs["user"],
        scope="all",
        prefix="",
        member_user_id=None,
        exclude_alias="priv1",
    )
    assert [c.value for c in excluded_choices] == ["p00", "p01"]

    # /party move from_party autocomplete filters to namespace user when selected, or falls back to "all",
    # and forwards namespace.to_party as exclude_alias.
    target_member = _make_member(333, display_name="Bob")
    move_member_ix = _make_interaction()
    move_member_ix.namespace = SimpleNamespace(user=target_member, to_party="  PRIV1  ")
    with patch(
        "handlers.party.slash.load_party_autocomplete_candidates",
        new=AsyncMock(return_value=entries[1:2]),
    ) as mock_load_move_from:
        move_choices = await handle_slash_party_move_from_autocomplete(
            interaction=move_member_ix,
            current="pr",
        )
    mock_load_move_from.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=move_member_ix.guild, bot=move_member_ix.client),
        user=move_member_ix.user,
        scope="member",
        prefix="pr",
        member_user_id=333,
        exclude_alias="priv1",
    )
    assert [c.value for c in move_choices] == ["p00"]

    for raw_user, expected_id in [
        (discord.Object(id=555), 555),
        (555, 555),
        ("444", 444),
    ]:
        move_user_ix = _make_interaction()
        move_user_ix.namespace = SimpleNamespace(user=raw_user)
        with patch(
            "handlers.party.slash.load_party_autocomplete_candidates",
            new=AsyncMock(return_value=[]),
        ) as mock_load_user:
            await handle_slash_party_move_from_autocomplete(interaction=move_user_ix, current="")
        mock_load_user.assert_awaited_once_with(
            ctx=GuildContext(guild_id=111, guild=move_user_ix.guild, bot=move_user_ix.client),
            user=move_user_ix.user,
            scope="member",
            prefix="",
            member_user_id=expected_id,
            exclude_alias=None,
        )

    for fallback_user in (None, True, "not-an-id"):
        move_fallback_ix = _make_interaction()
        move_fallback_ix.namespace = SimpleNamespace(user=fallback_user)
        with patch(
            "handlers.party.slash.load_party_autocomplete_candidates",
            new=AsyncMock(return_value=[]),
        ) as mock_load_fallback:
            await handle_slash_party_move_from_autocomplete(interaction=move_fallback_ix, current="z")
        mock_load_fallback.assert_awaited_once_with(
            ctx=GuildContext(guild_id=111, guild=move_fallback_ix.guild, bot=move_fallback_ix.client),
            user=move_fallback_ix.user,
            scope="all",
            prefix="z",
            member_user_id=None,
            exclude_alias=None,
        )

    # /party move to_party autocomplete uses leader_or_admin scope and forwards namespace.from_party.
    move_to_ix = _make_interaction()
    move_to_ix.namespace = SimpleNamespace(from_party="  PRIV1  ")
    with patch(
        "handlers.party.slash.load_party_autocomplete_candidates",
        new=AsyncMock(return_value=entries[1:2]),
    ) as mock_load_to:
        to_choices = await handle_slash_party_move_to_autocomplete(interaction=move_to_ix, current="p")
    mock_load_to.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=move_to_ix.guild, bot=move_to_ix.client),
        user=move_to_ix.user,
        scope="leader_or_admin",
        prefix="p",
        member_user_id=None,
        exclude_alias="priv1",
    )
    assert [c.value for c in to_choices] == ["p00"]

    move_to_blank_ix = _make_interaction()
    move_to_blank_ix.namespace = SimpleNamespace(from_party="   ")
    with patch(
        "handlers.party.slash.load_party_autocomplete_candidates",
        new=AsyncMock(return_value=entries[:2]),
    ) as mock_load_blank:
        to_choices_all = await handle_slash_party_move_to_autocomplete(
            interaction=move_to_blank_ix,
            current="",
        )
    mock_load_blank.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=move_to_blank_ix.guild, bot=move_to_blank_ix.client),
        user=move_to_blank_ix.user,
        scope="leader_or_admin",
        prefix="",
        member_user_id=None,
        exclude_alias=None,
    )
    assert [c.value for c in to_choices_all] == ["priv1", "p00"]


async def test_party_autocomplete_timeout_returns_empty_marks_db_error_and_warns(
    caplog: pytest.LogCaptureFixture,
):
    # Direct TimeoutError from DB/pool
    timeout_ix = _make_interaction()
    with (
        caplog.at_level(logging.WARNING, logger="handlers.party.slash"),
        patch(
            "handlers.party.slash.load_party_autocomplete_candidates",
            new=AsyncMock(side_effect=TimeoutError("cold start")),
        ),
    ):
        choices = await handle_slash_party_alias_autocomplete(
            interaction=timeout_ix,
            current="z",
            scope="all",
        )
    assert choices == []
    assert get_command_metric_outcome(target=timeout_ix) is MetricOutcome.DB_ERROR
    assert any(
        rec.levelno == logging.WARNING
        and rec.exc_info is None
        and "Timed out loading party autocomplete candidates" in rec.message
        for rec in caplog.records
    )
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)

    # Slow lookup exceeding AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS is cancelled by asyncio.wait_for
    caplog.clear()
    slow_ix = _make_interaction()
    blocker = asyncio.Event()

    async def slow_load(**_kwargs: object) -> list[PartyListEntry]:
        await blocker.wait()
        return []

    with (
        caplog.at_level(logging.WARNING, logger="handlers.party.slash"),
        patch("handlers.common.AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS", 0.01),
        patch("handlers.party.slash.load_party_autocomplete_candidates", new=slow_load),
    ):
        slow_choices = await handle_slash_party_alias_autocomplete(
            interaction=slow_ix,
            current="z",
            scope="member",
        )
    assert slow_choices == []
    assert get_command_metric_outcome(target=slow_ix) is MetricOutcome.DB_ERROR
    assert any(
        rec.levelno == logging.WARNING
        and rec.exc_info is None
        and "Timed out loading party autocomplete candidates" in rec.message
        for rec in caplog.records
    )


async def test_slash_handlers_reject_outside_guild():
    bot = _make_bot()
    member = _make_member(333)
    user = MagicMock(spec=discord.User, id=333)

    calls = [
        handle_slash_party_create(bot=bot, interaction=_make_interaction(guild_id=None)),
        handle_slash_party_list(interaction=_make_interaction(guild_id=None)),
        handle_slash_party_view(bot=bot, interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_availability(bot=bot, interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_join(interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_leave(interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_self(interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_add(interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_add(interaction=_make_interaction(guild_id=None), alias="zak", user=member),
        handle_slash_party_remove(interaction=_make_interaction(guild_id=None), alias="zak", user=user),
        handle_slash_party_move(
            interaction=_make_interaction(guild_id=None),
            user=member,
            from_party="src",
            to_party="dst",
        ),
        handle_slash_party_edit(interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_channel(interaction=_make_interaction(guild_id=None), alias="zak"),
        handle_slash_party_promote(interaction=_make_interaction(guild_id=None), alias="zak", user=member),
        handle_slash_party_demote(interaction=_make_interaction(guild_id=None), alias="zak", user=user),
        handle_slash_party_delete(interaction=_make_interaction(guild_id=None), alias="zak"),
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
    submit_ix.response.send_message = AsyncMock(
        side_effect=lambda **_k: submit_ix.response.is_done.configure_mock(return_value=True)
    )
    created_msg = MagicMock(spec=discord.Message)
    submit_ix.original_response = AsyncMock(return_value=created_msg)
    assert create_modal.on_success is not None
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        await create_modal.on_success(
            submit_ix,
            CreatePartyResult(party=party, role_warnings=("role_create_missing_permissions",)),
        )
    submit_ix.response.send_message.assert_awaited_once()
    assert submit_ix.response.send_message.await_args is not None
    sent_view = submit_ix.response.send_message.await_args.kwargs["view"]
    assert isinstance(sent_view, PartyInfoView)
    assert sent_view.message is created_msg
    submit_ix.followup.send.assert_awaited_once()
    assert "Manage Roles" in submit_ix.followup.send.await_args.args[0]
    assert submit_ix.followup.send.await_args.kwargs["ephemeral"] is True
    sent_view.stop()

    # /party create followup branch when response.is_done() is True (with and without role warnings)
    submit_done_ix = _make_interaction(response_done=True)
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        await create_modal.on_success(
            submit_done_ix,
            CreatePartyResult(party=party, role_warnings=("divider_role_missing",)),
        )
    assert submit_done_ix.followup.send.await_count == 2
    first_call, second_call = submit_done_ix.followup.send.await_args_list
    assert first_call.kwargs["wait"] is True
    done_view = first_call.kwargs["view"]
    assert isinstance(done_view, PartyInfoView)
    assert "divider role no longer exists" in second_call.args[0]
    assert second_call.kwargs["ephemeral"] is True
    done_view.stop()

    # /party join invalid/reserved alias -> synchronous ephemeral notice without defer or DB calls
    bad_join_ix = _make_interaction()
    await handle_slash_party_join(interaction=bad_join_ix, alias="bad!alias")
    bad_join_ix.response.defer.assert_not_awaited()
    bad_join_ix.response.send_message.assert_awaited_once()
    assert bad_join_ix.response.send_message.await_args.kwargs["ephemeral"] is True
    assert get_command_metric_outcome(target=bad_join_ix) is MetricOutcome.REJECTED
    bad_join_ix.response.send_modal.assert_not_awaited()

    # /party join valid alias -> opens JoinPartyModal directly (0 DB calls), submits public non-pinging embed
    join_ix = _make_interaction()
    await handle_slash_party_join(interaction=join_ix, alias="  ZAK  ")
    join_ix.response.defer.assert_not_awaited()
    join_modal = join_ix.response.send_modal.await_args.args[0]
    assert isinstance(join_modal, JoinPartyModal)
    assert join_modal.party_ref == PartyByAlias("zak")
    assert join_modal.party_alias == "zak"
    assert join_modal.author_id == 222

    join_submit_ix = _make_interaction()
    assert join_modal.on_success is not None
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        await join_modal.on_success(
            join_submit_ix,
            JoinPartyResult(party=party, member=party.members[0]),
        )
    join_embed = join_submit_ix.response.send_message.await_args.kwargs["embed"]
    assert "<@222> joined **Zakum Run** (`zak`)" in join_embed.description
    allowed = join_submit_ix.response.send_message.await_args.kwargs["allowed_mentions"]
    assert not allowed.users and not allowed.roles and not allowed.everyone

    # /party edit -> defers ephemerally, routes PartyError / unexpected error via edit_original_response,
    # and renders ephemeral PartyLauncherView(show_delete_button=False) posting public embed on submit
    perm_edit_ix = _make_interaction(response_done=True)
    with patch(
        "handlers.party.slash.prepare_party_edit",
        new=AsyncMock(side_effect=PartyError.permission_denied(action="edit", alias="zak")),
    ):
        await handle_slash_party_edit(interaction=perm_edit_ix, alias="zak")
    perm_edit_ix.response.defer.assert_not_awaited()
    assert (
        "Only a party leader or a server admin can edit `zak`."
        in perm_edit_ix.edit_original_response.await_args.kwargs["content"]
    )
    assert get_command_metric_outcome(target=perm_edit_ix) is MetricOutcome.REJECTED
    perm_edit_ix.followup.send.assert_not_awaited()

    err_edit_ix = _make_interaction()
    with patch("handlers.party.slash.prepare_party_edit", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_party_edit(interaction=err_edit_ix, alias="zak")
    err_edit_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert err_edit_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
    assert get_command_metric_outcome(target=err_edit_ix) is MetricOutcome.ERROR
    err_edit_ix.followup.send.assert_not_awaited()

    edit_ix = _make_interaction()
    with (
        patch("handlers.party.slash.prepare_party_edit", new=AsyncMock(return_value=PartyEditContext(party=party))),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)),
    ):
        await handle_slash_party_edit(interaction=edit_ix, alias="zak")
    edit_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    edit_ix.response.send_modal.assert_not_awaited()
    edit_launcher = edit_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(edit_launcher, PartyLauncherView)
    assert edit_launcher.mode == "edit"
    assert edit_launcher.is_ephemeral is True
    assert edit_launcher.interaction is edit_ix
    assert edit_launcher.delete_button is None
    assert edit_launcher.on_edit_submitted is not None

    edit_submit_ix = _make_interaction(response_done=True)
    await edit_launcher.on_edit_submitted(edit_submit_ix, EditPartyResult(previous=party, party=party))
    edit_submit_ix.followup.send.assert_awaited_once()
    assert edit_submit_ix.followup.send.await_args.kwargs["ephemeral"] is False
    edit_embed = edit_submit_ix.followup.send.await_args.kwargs["embed"]
    assert "Updated party **Zakum Run** (`zak`)" in edit_embed.description
    edit_allowed = edit_submit_ix.followup.send.await_args.kwargs["allowed_mentions"]
    assert not edit_allowed.users and not edit_allowed.roles and not edit_allowed.everyone

    # Public summary HTTPException in _on_edited is swallowed cleanly.
    edit_submit_ix.followup.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "err"))
    await edit_launcher.on_edit_submitted(edit_submit_ix, EditPartyResult(previous=party, party=party))
    edit_launcher.stop()

    # /party add without user -> invalid alias errors ephemerally; valid alias opens AddPartyMembersModal (0 DB calls)
    bad_add_ix = _make_interaction()
    await handle_slash_party_add(interaction=bad_add_ix, alias="list")
    bad_add_ix.response.defer.assert_not_awaited()
    assert bad_add_ix.response.send_message.await_args.kwargs["ephemeral"] is True
    assert get_command_metric_outcome(target=bad_add_ix) is MetricOutcome.REJECTED
    bad_add_ix.response.send_modal.assert_not_awaited()

    modal_add_ix = _make_interaction()
    await handle_slash_party_add(interaction=modal_add_ix, alias="  ZAK  ")
    modal_add_ix.response.defer.assert_not_awaited()
    add_modal = modal_add_ix.response.send_modal.await_args.args[0]
    assert isinstance(add_modal, AddPartyMembersModal)
    assert add_modal.party_ref == PartyByAlias("zak")
    assert add_modal.party_alias == "zak"
    assert add_modal.author_id == 222

    add_submit_ix = _make_interaction()
    expires = datetime(2026, 5, 1, 13, 0, tzinfo=UTC)
    assert add_modal.on_success is not None
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)):
        await add_modal.on_success(
            add_submit_ix,
            AddPartyMembersOutcome(
                party=party,
                added_user_ids=(333, 444),
                skipped_user_ids=(),
                membership_type=PartyMembershipType.TEMPORARY,
                expires_at=expires,
            ),
        )
    add_embed = add_submit_ix.response.send_message.await_args.kwargs["embed"]
    assert "<@333> and <@444>" in add_embed.description
    assert "as temporary member(s)" in add_embed.description
    add_allowed = add_submit_ix.response.send_message.await_args.kwargs["allowed_mentions"]
    assert not add_allowed.users and not add_allowed.roles and not add_allowed.everyone

    # When submit_interaction.guild is uncached/None, modal on_success falls back to submit_interaction.guild_id.
    raw_create_ix = _make_interaction(guild_id=None, raw_guild_id=111)
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)) as mock_color:
        await create_modal.on_success(raw_create_ix, CreatePartyResult(party=party, role_warnings=()))
    mock_color.assert_awaited_once_with(guild_id=111)
    raw_created_view = raw_create_ix.response.send_message.await_args.kwargs.get("view")
    if isinstance(raw_created_view, PartyInfoView):
        raw_created_view.stop()

    raw_join_ix = _make_interaction(guild_id=None, raw_guild_id=111)
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)) as mock_color:
        await join_modal.on_success(raw_join_ix, JoinPartyResult(party=party, member=party.members[0]))
    mock_color.assert_awaited_once_with(guild_id=111)

    raw_add_ix = _make_interaction(guild_id=None, raw_guild_id=111)
    with patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)) as mock_color:
        await add_modal.on_success(
            raw_add_ix,
            AddPartyMembersOutcome(
                party=party,
                added_user_ids=(333,),
                skipped_user_ids=(),
                membership_type=PartyMembershipType.PERMANENT,
                expires_at=None,
            ),
        )
    mock_color.assert_awaited_once_with(guild_id=111)


async def test_slash_public_deferred_handlers_list_view_leave_add_remove_promote_demote_and_errors():
    bot = _make_bot()
    party = _make_party()
    entry = PartyListEntry(
        party_id=uuid4(),
        server_id=111,
        name="Zakum Run",
        alias="zak",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=1,
        leader_ids=(222,),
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
        await handle_slash_party_list(interaction=list_ix)
    list_ix.response.defer.assert_awaited_once_with()
    list_view = list_ix.followup.send.await_args.kwargs["view"]
    assert isinstance(list_view, PartyListView)
    assert list_view.bot is list_ix.client
    assert list_view.is_finished() is False
    list_view.stop()

    # /party view
    view_ix = _make_interaction()
    view_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: view_ix.response.is_done.configure_mock(return_value=True)
    )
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
            "handlers.party.slash.load_party_info_card",
            new=AsyncMock(
                return_value=PartyInfoCardData(
                    summary=summary,
                    display_names={"222": "Alice"},
                    role_warnings=("expired_role_unassign_failed",),
                )
            ),
        ),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_view(bot=bot, interaction=view_ix, alias="zak")
    view_ix.response.defer.assert_awaited_once_with()
    assert view_ix.followup.send.await_count == 2
    info_view = view_ix.followup.send.await_args_list[0].kwargs["view"]
    assert isinstance(info_view, PartyInfoView)
    warn_call = view_ix.followup.send.await_args_list[1]
    assert "expired temporary member(s)" in warn_call.args[0]
    assert warn_call.kwargs["ephemeral"] is True
    info_view.stop()

    # /party view error deletes deferred placeholder and sends ephemeral followup
    err_view_ix = _make_interaction()
    with patch(
        "handlers.party.slash.load_party_info_card",
        new=AsyncMock(
            side_effect=PartyError.not_found(alias="nope"),
        ),
    ):
        await handle_slash_party_view(bot=bot, interaction=err_view_ix, alias="nope")
    err_view_ix.delete_original_response.assert_awaited_once()
    assert err_view_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert "Could not find a party with alias `nope`." in err_view_ix.followup.send.await_args.args[0]

    # /party leave
    leave_ix = _make_interaction()
    leave_res = LeavePartyResult(
        party=party,
        is_leaderless=True,
        became_empty=True,
        is_private=True,
    )
    with (
        patch("handlers.party.slash.leave_server_party", new=AsyncMock(return_value=leave_res)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_leave(interaction=leave_ix, alias="zak")
    assert "only a server admin can join" in leave_ix.followup.send.await_args.kwargs["embed"].description

    # /party add
    add_ix = _make_interaction()
    target_member = _make_member(333, display_name="Bob")
    add_res = AddPartyMembersOutcome(
        party=party,
        added_user_ids=(333,),
        skipped_user_ids=(),
    )
    with (
        patch("handlers.party.slash.add_members_to_party", new=AsyncMock(return_value=add_res)) as mock_add,
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_add(interaction=add_ix, alias="zak", user=target_member)
    mock_add.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=add_ix.guild, bot=add_ix.client),
        actor=add_ix.user,
        party=PartyByAlias("zak"),
        targets=(target_member,),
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
        removed_user_id=444,
        self_removed=False,
        is_leaderless=False,
        became_empty=False,
        is_private=False,
    )
    with (
        patch("handlers.party.slash.remove_member_from_party", new=AsyncMock(return_value=remove_res)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_remove(interaction=remove_ix, alias="zak", user=departed_user)
    assert "Removed <@444>" in remove_ix.followup.send.await_args.kwargs["embed"].description

    # /party promote + /party demote + unexpected exception fallback
    promote_ix = _make_interaction()
    promote_res = PromotePartyLeadersOutcome(party=party, promoted_user_ids=(333,), skipped_leader_ids=())
    with (
        patch("handlers.party.slash.promote_members_to_leaders", new=AsyncMock(return_value=promote_res)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_promote(interaction=promote_ix, alias="zak", user=target_member)
    assert "Promoted <@333> to leader" in promote_ix.followup.send.await_args.kwargs["embed"].description

    demote_ix = _make_interaction()
    demote_res = DemotePartyLeadersOutcome(
        party=party,
        demoted_user_ids=(444,),
        skipped_non_leader_ids=(),
        became_leaderless=False,
    )
    with (
        patch("handlers.party.slash.demote_leaders_from_party", new=AsyncMock(return_value=demote_res)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_demote(interaction=demote_ix, alias="zak", user=departed_user)
    assert "Demoted <@444> from leader" in demote_ix.followup.send.await_args.kwargs["embed"].description

    err_promote_ix = _make_interaction()
    with patch("handlers.party.slash.promote_members_to_leaders", new=AsyncMock(side_effect=RuntimeError("db err"))):
        await handle_slash_party_promote(interaction=err_promote_ix, alias="zak", user=target_member)
    err_promote_ix.delete_original_response.assert_awaited_once()
    err_promote_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # /party move success + PartyError + unexpected error
    dst_party = _make_party(alias="ht")
    move_ix = _make_interaction()
    move_res = MovePartyMemberOutcome(
        from_party=party,
        to_party=dst_party,
        target_user_id=333,
        removed_from_source=True,
        added_to_destination=True,
        source_is_leaderless=False,
        source_became_empty=False,
        source_is_private=False,
    )
    with (
        patch("handlers.party.slash.move_member_between_parties", new=AsyncMock(return_value=move_res)) as mock_mv,
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_move(
            interaction=move_ix,
            user=target_member,
            from_party="zak",
            to_party="ht",
        )
    move_ix.response.defer.assert_awaited_once_with()
    mock_mv.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=move_ix.guild, bot=move_ix.client),
        actor=move_ix.user,
        from_party=PartyByAlias("zak"),
        to_party=PartyByAlias("ht"),
        target=target_member,
    )
    move_embed = move_ix.followup.send.await_args.kwargs["embed"]
    assert "Moved <@333> from **Zakum Run** (`zak`) to **Zakum Run** (`ht`)" in move_embed.description
    move_allowed = move_ix.followup.send.await_args.kwargs["allowed_mentions"]
    assert not move_allowed.users and not move_allowed.roles and not move_allowed.everyone

    party_err_move_ix = _make_interaction()
    with patch(
        "handlers.party.slash.move_member_between_parties",
        new=AsyncMock(side_effect=PartyError.permission_denied(action="move", alias="ht")),
    ):
        await handle_slash_party_move(
            interaction=party_err_move_ix,
            user=target_member,
            from_party="zak",
            to_party="ht",
        )
    party_err_move_ix.delete_original_response.assert_awaited_once()
    assert party_err_move_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert "move members into `ht`" in party_err_move_ix.followup.send.await_args.args[0]

    exc_move_ix = _make_interaction()
    with patch("handlers.party.slash.move_member_between_parties", new=AsyncMock(side_effect=RuntimeError("db err"))):
        await handle_slash_party_move(
            interaction=exc_move_ix,
            user=target_member,
            from_party="zak",
            to_party="ht",
        )
    exc_move_ix.delete_original_response.assert_awaited_once()
    exc_move_ix.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)


async def test_slash_ephemeral_self_and_delete_handlers():
    party = _make_party()

    # /party self success
    self_ix = _make_interaction()
    self_info = PartySelfInfoResult(party=party, member=party.members[0], is_leader=True)
    with (
        patch("handlers.party.slash.get_party_self_info", new=AsyncMock(return_value=self_info)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x445566)),
    ):
        await handle_slash_party_self(interaction=self_ix, alias="zak")
    self_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    self_view = self_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(self_view, PartySelfView)
    assert self_view.is_ephemeral is True
    assert self_view.interaction is self_ix
    assert self_view.display_name == "Alice"
    assert self_view.thumbnail is not None
    assert self_view.thumbnail.media.url == "https://cdn.example/222.png"
    self_view.stop()

    # /party self PartyError edits deferred ephemeral response without sending a second followup
    err_self_ix = _make_interaction(response_done=True)
    with patch(
        "handlers.party.slash.get_party_self_info",
        new=AsyncMock(
            side_effect=PartyError.not_member(alias="zak", user_id=222, action="self"),
        ),
    ):
        await handle_slash_party_self(interaction=err_self_ix, alias="zak")
    err_self_ix.response.defer.assert_not_awaited()
    err_self_ix.edit_original_response.assert_awaited_once()
    assert "You are not a member of `zak`." in err_self_ix.edit_original_response.await_args.kwargs["content"]
    err_self_allowed = err_self_ix.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert not err_self_allowed.users and not err_self_allowed.roles and not err_self_allowed.everyone
    err_self_ix.followup.send.assert_not_awaited()

    # /party self unexpected error edits deferred ephemeral response (and swallows HTTPException)
    exc_self_ix = _make_interaction(response_done=False)
    exc_self_ix.edit_original_response = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "edit err"))
    with patch("handlers.party.slash.get_party_self_info", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_party_self(interaction=exc_self_ix, alias="zak")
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
        await handle_slash_party_delete(interaction=del_ix, alias="zak")
    del_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    del_view = del_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(del_view, PartyDeleteConfirmView)
    assert del_view.is_ephemeral is True
    assert del_view.on_confirmed is not None

    confirm_ix = _make_interaction()
    await del_view.on_confirmed(
        confirm_ix,
        DeletePartyResult(party=party, role_warnings=("role_delete_failed",)),
    )
    confirm_ix.followup.send.assert_awaited_once()
    assert confirm_ix.followup.send.await_args.kwargs["ephemeral"] is False
    del_desc = confirm_ix.followup.send.await_args.kwargs["embed"].description
    assert "Party **Zakum Run** (`zak`) was deleted." in del_desc
    assert "Could not delete the party role" in del_desc

    # Public confirmation HTTPException is swallowed cleanly.
    confirm_ix.followup.send = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "err"))
    await del_view.on_confirmed(confirm_ix, DeletePartyResult(party=party))
    del_view.stop()

    # /party delete PartyError edits deferred ephemeral response without sending a second followup
    perm_del_ix = _make_interaction(response_done=True)
    with patch(
        "handlers.party.slash.prepare_party_delete",
        new=AsyncMock(
            side_effect=PartyError.permission_denied(action="delete", alias="zak"),
        ),
    ):
        await handle_slash_party_delete(interaction=perm_del_ix, alias="zak")
    perm_del_ix.response.defer.assert_not_awaited()
    perm_del_ix.edit_original_response.assert_awaited_once()
    assert (
        "Only a party leader or a server admin can delete `zak`."
        in perm_del_ix.edit_original_response.await_args.kwargs["content"]
    )
    perm_del_allowed = perm_del_ix.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert not perm_del_allowed.users and not perm_del_allowed.roles and not perm_del_allowed.everyone
    perm_del_ix.followup.send.assert_not_awaited()

    # /party delete unexpected error edits deferred ephemeral response without sending a second followup
    err_del_ix = _make_interaction(response_done=False)
    with patch("handlers.party.slash.prepare_party_delete", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_party_delete(interaction=err_del_ix, alias="zak")
    err_del_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    err_del_ix.edit_original_response.assert_awaited_once()
    assert err_del_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR

    # Leaked non-PartyError ServiceError falls through `except PartyError` to generic handling.
    foreign_del_ix = _make_interaction(response_done=True)
    with patch(
        "handlers.party.slash.prepare_party_delete",
        new=AsyncMock(side_effect=AdminPermissionError()),
    ):
        await handle_slash_party_delete(interaction=foreign_del_ix, alias="zak")
    assert foreign_del_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
    err_del_allowed = err_del_ix.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert not err_del_allowed.users and not err_del_allowed.roles and not err_del_allowed.everyone
    err_del_ix.followup.send.assert_not_awaited()


async def test_slash_ephemeral_channel_handler():
    party = _make_party()

    # /party channel success
    chan_ix = _make_interaction()
    with (
        patch(
            "handlers.party.slash.prepare_party_channel_edit",
            new=AsyncMock(return_value=PartyChannelEditContext(party=party)),
        ),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x445566)),
    ):
        await handle_slash_party_channel(interaction=chan_ix, alias="zak")

    chan_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    chan_view = chan_ix.edit_original_response.await_args.kwargs["view"]
    assert isinstance(chan_view, PartyChannelEditView)
    assert chan_view.is_ephemeral is True
    assert chan_view.interaction is chan_ix
    assert chan_view.party is party
    assert chan_view.embed_color == 0x445566
    chan_allowed = chan_ix.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert not chan_allowed.users and not chan_allowed.roles and not chan_allowed.everyone
    chan_view.stop()

    # /party channel PartyError marks REJECTED and edits deferred ephemeral response
    perm_ix = _make_interaction(response_done=True)
    with patch(
        "handlers.party.slash.prepare_party_channel_edit",
        new=AsyncMock(side_effect=PartyError.permission_denied(action="channel", alias="zak")),
    ):
        await handle_slash_party_channel(interaction=perm_ix, alias="zak")
    perm_ix.response.defer.assert_not_awaited()
    assert get_command_metric_outcome(target=perm_ix) == MetricOutcome.REJECTED
    perm_ix.edit_original_response.assert_awaited_once()
    assert "Only a party leader or a server admin can" in perm_ix.edit_original_response.await_args.kwargs["content"]
    perm_allowed = perm_ix.edit_original_response.await_args.kwargs["allowed_mentions"]
    assert not perm_allowed.users and not perm_allowed.roles and not perm_allowed.everyone
    perm_ix.followup.send.assert_not_awaited()

    # /party channel unexpected error marks error outcome and sends GENERIC_ERROR
    err_ix = _make_interaction(response_done=False)
    with patch(
        "handlers.party.slash.prepare_party_channel_edit",
        new=AsyncMock(side_effect=RuntimeError("db down")),
    ):
        await handle_slash_party_channel(interaction=err_ix, alias="zak")
    err_ix.response.defer.assert_awaited_once_with(ephemeral=True)
    assert get_command_metric_outcome(target=err_ix) == MetricOutcome.ERROR
    err_ix.edit_original_response.assert_awaited_once()
    assert err_ix.edit_original_response.await_args.kwargs["content"] == GENERIC_ERROR
    err_ix.followup.send.assert_not_awaited()


async def test_handle_slash_party_availability_success_warnings_and_errors():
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
        available_until_utc=curr_time + timedelta(hours=3),
        remaining=timedelta(hours=3),
    )
    avail_res = PartyAvailabilityResult(
        summary=summary,
        target_utc=curr_time + timedelta(hours=2),
        is_now=False,
        entries=(entry,),
        role_warnings=("expired_role_unassign_failed",),
    )

    # Happy path with when="in 2hrs" and role warnings
    ok_ix = _make_interaction()
    ok_ix.response.defer = AsyncMock(side_effect=lambda **_k: ok_ix.response.is_done.configure_mock(return_value=True))
    with (
        patch("handlers.party.slash.load_party_availability", new=AsyncMock(return_value=avail_res)) as mock_load,
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_availability(bot=bot, interaction=ok_ix, alias="zak", when="in 2hrs")

    mock_load.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=ok_ix.guild, bot=bot),
        requester=ok_ix.user,
        party=PartyByAlias("zak"),
        raw_when="in 2hrs",
    )
    ok_ix.response.defer.assert_awaited_once_with()
    assert ok_ix.followup.send.await_count == 2
    sent_view = ok_ix.followup.send.await_args_list[0].kwargs["view"]
    assert isinstance(sent_view, PartyAvailabilityView)
    assert sent_view.message is ok_ix.followup.send.return_value
    assert sent_view.embed_color == 0x112233
    warn_call = ok_ix.followup.send.await_args_list[1]
    assert "expired temporary member(s)" in warn_call.args[0]
    assert warn_call.kwargs["ephemeral"] is True
    sent_view.stop()

    # Happy path with when=None and no role warnings
    now_res = PartyAvailabilityResult(summary=summary, target_utc=curr_time, is_now=True, entries=())
    now_ix = _make_interaction()
    with (
        patch("handlers.party.slash.load_party_availability", new=AsyncMock(return_value=now_res)) as mock_now,
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0x112233)),
    ):
        await handle_slash_party_availability(bot=bot, interaction=now_ix, alias="zak")
    mock_now.assert_awaited_once_with(
        ctx=GuildContext(guild_id=111, guild=now_ix.guild, bot=bot),
        requester=now_ix.user,
        party=PartyByAlias("zak"),
        raw_when=None,
    )
    assert now_ix.followup.send.await_count == 1
    now_ix.followup.send.await_args.kwargs["view"].stop()

    # PartyError deletes deferred placeholder and replies ephemerally
    party_err_ix = _make_interaction()
    with patch(
        "handlers.party.slash.load_party_availability",
        new=AsyncMock(side_effect=PartyError.not_found(alias="nope")),
    ):
        await handle_slash_party_availability(bot=bot, interaction=party_err_ix, alias="nope")
    party_err_ix.delete_original_response.assert_awaited_once()
    assert party_err_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert "Could not find a party with alias `nope`." in party_err_ix.followup.send.await_args.args[0]
    assert get_command_metric_outcome(target=party_err_ix) is MetricOutcome.REJECTED

    # AvailabilityError (missing timezone & invalid <when>)
    tz_err_ix = _make_interaction()
    with patch(
        "handlers.party.slash.load_party_availability",
        new=AsyncMock(side_effect=AvailabilityError.timezone_required(user_id=222, action="find")),
    ):
        await handle_slash_party_availability(bot=bot, interaction=tz_err_ix, alias="zak")
    tz_err_ix.delete_original_response.assert_awaited_once()
    assert tz_err_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert "set your timezone first" in tz_err_ix.followup.send.await_args.args[0]
    assert get_command_metric_outcome(target=tz_err_ix) is MetricOutcome.REJECTED

    when_err_ix = _make_interaction()
    with patch(
        "handlers.party.slash.load_party_availability",
        new=AsyncMock(
            side_effect=AvailabilityError.invalid_find_time(
                reason=AvailabilityFindTimeReason.MISSING_TIME,
                token="tomorrow",
            )
        ),
    ):
        await handle_slash_party_availability(bot=bot, interaction=when_err_ix, alias="zak", when="tomorrow")
    when_err_ix.delete_original_response.assert_awaited_once()
    assert when_err_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert "Please include a time" in when_err_ix.followup.send.await_args.args[0]
    assert get_command_metric_outcome(target=when_err_ix) is MetricOutcome.REJECTED

    # Unexpected error records error outcome and sends GENERIC_ERROR
    boom_ix = _make_interaction()
    with patch("handlers.party.slash.load_party_availability", new=AsyncMock(side_effect=RuntimeError("db down"))):
        await handle_slash_party_availability(bot=bot, interaction=boom_ix, alias="zak")
    boom_ix.delete_original_response.assert_awaited_once()
    assert boom_ix.followup.send.await_args.kwargs["ephemeral"] is True
    assert boom_ix.followup.send.await_args.args[0] == GENERIC_ERROR
    assert get_command_metric_outcome(target=boom_ix) is MetricOutcome.ERROR


async def test_slash_create_modal_on_submit_defers_before_mutation_and_cleans_up_on_followup_error():
    bot = _make_bot()
    party = _make_party()

    create_ix = _make_interaction()
    await handle_slash_party_create(bot=bot, interaction=create_ix)
    create_modal = create_ix.response.send_modal.await_args.args[0]
    assert isinstance(create_modal, CreatePartyModal)
    create_modal.name_input._value = party.name
    create_modal.alias_input._value = party.alias
    create_modal.category_select._values = [PartyCategory.BOSS.value]
    create_modal.access_radio._value = PartyAccess.PUBLIC.value
    create_modal.description_input._value = "Bring potions"

    events: list[str] = []

    async def _slow_restrict(**_kwargs: object) -> None:
        events.append("restrict")
        return None

    async def _slow_create(**_kwargs: object) -> CreatePartyResult:
        events.append("create")
        return CreatePartyResult(party=party)

    submit_ix = _make_interaction()
    submit_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: (
            events.append("defer"),
            submit_ix.response.is_done.configure_mock(return_value=True),
        )
    )
    created_msg = MagicMock(spec=discord.Message)
    submit_ix.followup.send = AsyncMock(return_value=created_msg)

    with (
        patch("views.common.check_user_restriction", new=AsyncMock(side_effect=_slow_restrict)),
        patch("views.party.modals.create_server_party", new=AsyncMock(side_effect=_slow_create)),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)),
    ):
        await create_modal.on_submit(submit_ix)

    assert events == ["defer", "restrict", "create"]
    submit_ix.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
    submit_ix.response.send_message.assert_not_awaited()
    submit_ix.delete_original_response.assert_not_awaited()
    submit_ix.followup.send.assert_awaited_once()
    assert submit_ix.followup.send.await_args is not None
    posted_view = submit_ix.followup.send.await_args.kwargs["view"]
    assert isinstance(posted_view, PartyInfoView)
    assert posted_view.message is created_msg
    posted_view.stop()

    # Followup failure stops the constructed PartyInfoView, deletes the thinking placeholder, and reports ephemerally.
    http_err = discord.HTTPException(MagicMock(status=500, reason="Error"), "followup failed")
    fail_ix = _make_interaction()
    fail_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: fail_ix.response.is_done.configure_mock(return_value=True)
    )
    fail_ix.followup.send = AsyncMock(side_effect=[http_err, None])
    created_views: list[PartyInfoView] = []
    orig_from_party = PartyInfoView.from_party

    async def _capture_view(**kwargs: object) -> PartyInfoView:
        view = await orig_from_party(**kwargs)  # type: ignore[arg-type]
        created_views.append(view)
        return view

    with (
        patch("views.common.check_user_restriction", new=AsyncMock(return_value=None)),
        patch("views.party.modals.create_server_party", new=AsyncMock(return_value=CreatePartyResult(party=party))),
        patch("handlers.party.slash.get_embed_color", new=AsyncMock(return_value=0xABCDEF)),
        patch("handlers.party.slash.PartyInfoView.from_party", side_effect=_capture_view),
    ):
        await create_modal.on_submit(fail_ix)

    assert len(created_views) == 1
    assert created_views[0].is_finished() is True
    fail_ix.delete_original_response.assert_awaited_once_with()
    assert fail_ix.followup.send.await_count == 2
    fallback_call = fail_ix.followup.send.await_args_list[1]
    assert "Created party **Zakum Run** (`zak`)." in fallback_call.args[0]
    assert "The change succeeded, but the display could not be updated." in fallback_call.args[0]
    assert fallback_call.kwargs["ephemeral"] is True


async def test_slash_party_view_and_availability_reject_rotation_party():
    bot = _make_bot()

    view_ix = _make_interaction()
    with patch(
        "handlers.party.slash.load_party_info_card",
        new=AsyncMock(side_effect=PartyError.rotation_party(alias="grind", action="view", channel_id=555)),
    ):
        await handle_slash_party_view(bot=bot, interaction=view_ix, alias="grind")
    assert get_command_metric_outcome(target=view_ix) is MetricOutcome.REJECTED
    assert "Use `/rotation view grind` instead." in view_ix.followup.send.await_args.args[0]
    assert view_ix.followup.send.await_args.kwargs["ephemeral"] is True

    avail_ix = _make_interaction()
    with patch(
        "handlers.party.slash.load_party_availability",
        new=AsyncMock(side_effect=PartyError.rotation_party(alias="grind", action="availability", channel_id=555)),
    ):
        await handle_slash_party_availability(bot=bot, interaction=avail_ix, alias="grind")
    assert get_command_metric_outcome(target=avail_ix) is MetricOutcome.REJECTED
    assert "Use `/rotation availability` in <#555> instead." in avail_ix.followup.send.await_args.args[0]
    assert avail_ix.followup.send.await_args.kwargs["ephemeral"] is True
