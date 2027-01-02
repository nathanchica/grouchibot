"""Unit tests for guild role-action and question-list config mutations."""

from unittest.mock import AsyncMock

import pytest

from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.config import clone_server_application_guild
from data.guild_applications.errors import (
    GuildApplicationQuestionCapacityError,
    GuildApplicationRoleCapacityError,
    GuildApplicationRoleOverlapError,
    GuildApplicationWaitlistRoleConflictError,
)
from data.guild_applications.mutations import (
    replace_application_guild_questions,
    update_application_guild_roles,
)
from domain.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_QUESTIONS,
    GUILD_APPLICATIONS_MAX_ROLES_PER_ACTION,
    GuildApplicationRoleAction,
)
from tests.data.guild_applications.cache.helpers import make_config, make_guild
from tests.data.guild_applications.config_mutations.helpers import NOW
from tests.data.helpers import await_kwargs


async def test_update_roles_and_replace_questions_enforce_caps_overlap_and_revision(
    monkeypatch: pytest.MonkeyPatch,
):
    guild = make_guild(guild_config_id=1, server_id=100, role_ids=(901,), prompts=("Why join?",))
    guild.questions_revision = 0
    cfg = make_config(server_id=100, guilds=[guild])

    with pytest.raises(GuildApplicationRoleCapacityError) as exc_role_cap:
        await update_application_guild_roles(
            server_id=100,
            guild_config_id=1,
            curr_time=NOW,
            accept_add_role_ids=tuple(range(1, GUILD_APPLICATIONS_MAX_ROLES_PER_ACTION + 2)),
        )
    assert exc_role_cap.value.action_kind == GuildApplicationRoleAction.ACCEPT_ADD

    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))
    with pytest.raises(GuildApplicationRoleOverlapError) as exc_overlap:
        await update_application_guild_roles(
            server_id=100,
            guild_config_id=1,
            curr_time=NOW,
            accept_remove_role_ids=(901,),
        )
    assert exc_overlap.value.overlapping_role_ids == (901,)

    with pytest.raises(GuildApplicationQuestionCapacityError):
        await replace_application_guild_questions(
            server_id=100,
            guild_config_id=1,
            prompts=[f"Q{i}" for i in range(GUILD_APPLICATIONS_MAX_QUESTIONS + 1)],
            curr_time=NOW,
        )

    # Identical prompts must not replace rows or bump questions_revision.
    replace_q = AsyncMock()
    update_row = AsyncMock(return_value=guild)
    monkeypatch.setattr(mutation_executors, "replace_application_guild_questions_rows", replace_q)
    monkeypatch.setattr(mutation_executors, "update_application_guild_row", update_row)
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", AsyncMock())

    same = await replace_application_guild_questions(
        server_id=100,
        guild_config_id=1,
        prompts=("Why join?",),
        curr_time=NOW,
    )
    assert same is not None
    replace_q.assert_not_awaited()
    update_row.assert_not_awaited()

    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[cfg, cfg]))
    await replace_application_guild_questions(
        server_id=100,
        guild_config_id=1,
        prompts=("Q1?", "Q2?"),
        curr_time=NOW,
    )
    replace_q.assert_awaited_once()
    assert await_kwargs(update_row)["values"] == {"questions_revision": 1}


async def test_roles_and_questions_missing_rows_swap_reject_overlap_and_waitlist_conflict(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=None))
    assert (
        await update_application_guild_roles(
            server_id=100,
            guild_config_id=99,
            curr_time=NOW,
            accept_add_role_ids=(10,),
        )
        is None
    )
    assert (
        await replace_application_guild_questions(server_id=100, guild_config_id=99, prompts=("Q?",), curr_time=NOW)
        is None
    )

    # Swapping role 901 from accept_add to accept_remove in one call succeeds.
    g_roles = make_guild(guild_config_id=1, server_id=100, role_ids=(901,))
    cfg_roles = make_config(server_id=100, guilds=[g_roles])
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[cfg_roles, cfg_roles]))
    replace_roles = AsyncMock()
    monkeypatch.setattr(mutation_executors, "replace_application_guild_roles_rows", replace_roles)
    monkeypatch.setattr(mutation_executors, "update_application_guild_row", AsyncMock(return_value=None))
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", AsyncMock())
    assert (
        await update_application_guild_roles(
            server_id=100,
            guild_config_id=1,
            curr_time=NOW,
            accept_add_role_ids=(),
            accept_remove_role_ids=(901,),
        )
        is not None
    )
    replace_roles.assert_awaited_once()

    # Reject overlap also rejects.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg_roles))
    with pytest.raises(GuildApplicationRoleOverlapError) as exc_reject:
        await update_application_guild_roles(
            server_id=100,
            guild_config_id=1,
            curr_time=NOW,
            reject_add_role_ids=(55,),
            reject_remove_role_ids=(55,),
        )
    assert exc_reject.value.outcome == "reject"

    # Guild role overlapping server waitlist_role_id rejects.
    cfg_with_role = make_config(
        server_id=100,
        landing_channel_id=500,
        waitlist_status_channel_id=510,
        waitlist_role_id=888,
        guilds=[clone_server_application_guild(guild=g_roles)],
    )
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg_with_role))
    with pytest.raises(GuildApplicationWaitlistRoleConflictError) as exc_guild_role:
        await update_application_guild_roles(
            server_id=100,
            guild_config_id=1,
            curr_time=NOW,
            reject_add_role_ids=(888,),
        )
    assert exc_guild_role.value.conflicting_action_kind == GuildApplicationRoleAction.REJECT_ADD
