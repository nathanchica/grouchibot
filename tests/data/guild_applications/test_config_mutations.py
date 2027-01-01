"""Unit tests for guild applications config mutation handlers and cache/index sync."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from data import client
from data.classicrank import executors as classicrank_executors
from data.classicrank.types import ClassicRankGuild, ClassicRankGuildRosterMember
from data.common.errors import DuplicateRecordError, mark_commit_ambiguous
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.active_applicants import get_active_applicant_index
from data.guild_applications.cache.config import (
    clone_server_application_guild,
    get_guild_applications_config_cache,
)
from data.guild_applications.cache.tracked_threads import get_tracked_thread_index
from data.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_GUILDS,
    GUILD_APPLICATIONS_MAX_QUESTIONS,
    GUILD_APPLICATIONS_MAX_ROLES_PER_ACTION,
    GuildApplicationRoleAction,
    GuildApplicationStatus,
)
from data.guild_applications.errors import (
    GuildApplicationChannelConflictError,
    GuildApplicationChannelImmutableError,
    GuildApplicationQuestionCapacityError,
    GuildApplicationRoleCapacityError,
    GuildApplicationRoleOverlapError,
    GuildApplicationsGuildCapacityError,
)
from data.guild_applications.models import GuildApplication
from data.guild_applications.mutations import (
    register_application_guild,
    remove_application_guild,
    replace_application_guild_questions,
    reset_server_application_config,
    update_application_guild,
    update_application_guild_roles,
    update_server_application_config,
)
from tests.data.guild_applications.cache.helpers import (
    make_config,
    make_guild,
    make_index_row,
    make_thread,
)
from tests.data.helpers import FakePGError, await_kwargs

NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)


def _make_cr_guild(*, name: str = "Hive", roster: tuple[ClassicRankGuildRosterMember, ...] = ()) -> ClassicRankGuild:
    return ClassicRankGuild(world="windia", name=name, members=len(roster), roster=roster)


def _make_app(
    *,
    app_id: int,
    server_id: int = 100,
    applicant_user_id: int = 200,
    status: GuildApplicationStatus = GuildApplicationStatus.OPEN,
    thread_id: int | None = 700,
) -> GuildApplication:
    return GuildApplication(
        id=app_id,
        guild_config_id=None if status == GuildApplicationStatus.GUILD_REMOVED else 1,
        server_id=server_id,
        world="windia",
        normalized_guild_name="hive",
        guild_name_snapshot="Hive",
        applicant_user_id=applicant_user_id,
        status=status,
        submitted_at=NOW if status != GuildApplicationStatus.DRAFT else None,
        thread_id=thread_id,
        last_activity_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture(autouse=True)
def _fake_db_session(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    fake_session = MagicMock()
    fake_session.expire_all = MagicMock()
    fake_session.flush = AsyncMock()
    tx_cm = MagicMock()
    tx_cm.__aenter__ = AsyncMock(return_value=None)
    tx_cm.__aexit__ = AsyncMock(return_value=False)
    fake_session.begin = MagicMock(return_value=tx_cm)

    @asynccontextmanager
    async def _fake_tx_ctx() -> AsyncIterator[MagicMock]:
        yield fake_session

    monkeypatch.setattr(client, "get_transaction", _fake_tx_ctx)
    monkeypatch.setattr(mutation_executors, "lock_application_config_for_update", AsyncMock())
    monkeypatch.setattr(mutation_executors, "lock_guild_applications_for_update", AsyncMock())
    yield fake_session


async def test_update_server_config_immutability_and_collision(monkeypatch: pytest.MonkeyPatch):
    guild = make_guild(guild_config_id=1, server_id=100)
    guild.open_channel_id = 501
    existing_cfg = make_config(server_id=100, landing_channel_id=None, guilds=[guild])

    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=existing_cfg))
    # Clone the guild so SQLAlchemy's bidirectional relationship does not steal it from existing_cfg.
    upsert_mock = AsyncMock(
        return_value=make_config(
            server_id=100,
            landing_channel_id=500,
            guilds=[clone_server_application_guild(guild=guild)],
        )
    )
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", upsert_mock)

    with pytest.raises(GuildApplicationChannelConflictError) as exc_info:
        await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=501)
    assert exc_info.value.conflicting_slot == "open_channel_id"

    saved = await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=500)
    assert saved.landing_channel_id == 500
    assert get_guild_applications_config_cache().peek_config(server_id=100) is not None

    # Bound landing channel cannot be changed or cleared, but setting the same ID is a no-op.
    bound_cfg = make_config(
        server_id=100,
        landing_channel_id=500,
        guilds=[clone_server_application_guild(guild=guild)],
    )
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=bound_cfg))
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=502)
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=None)
    assert (await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=500)).server_id


async def test_register_guild_enforces_cap_uniqueness_and_empty_roster_safety(monkeypatch: pytest.MonkeyPatch):
    existing_guild = make_guild(guild_config_id=1, server_id=100, normalized_guild_name="hive", guild_name="Hive")
    existing_guild.sort_order = 0
    existing_cfg = make_config(server_id=100, guilds=[existing_guild])
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=existing_cfg))

    with pytest.raises(DuplicateRecordError, match="already registered"):
        await register_application_guild(server_id=100, guild=_make_cr_guild(name="hive"), curr_time=NOW)

    full_guilds = [
        make_guild(guild_config_id=idx, server_id=100, normalized_guild_name=f"g{idx}", guild_name=f"G{idx}")
        for idx in range(1, GUILD_APPLICATIONS_MAX_GUILDS + 1)
    ]
    monkeypatch.setattr(
        executors,
        "select_application_config",
        AsyncMock(return_value=make_config(server_id=100, guilds=full_guilds)),
    )
    with pytest.raises(GuildApplicationsGuildCapacityError):
        await register_application_guild(server_id=100, guild=_make_cr_guild(name="Extra"), curr_time=NOW)

    # Empty roster must not call replace_classicrank_guild_roster_members.
    new_guild = make_guild(guild_config_id=2, server_id=100, normalized_guild_name="alpha", guild_name="Alpha")
    reloaded = make_config(
        server_id=100,
        guilds=[clone_server_application_guild(guild=existing_guild), clone_server_application_guild(guild=new_guild)],
    )
    monkeypatch.setattr(
        executors,
        "select_application_config",
        AsyncMock(side_effect=[existing_cfg, reloaded]),
    )
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", AsyncMock())
    upsert_cr = AsyncMock()
    replace_roster = AsyncMock()
    monkeypatch.setattr(classicrank_executors, "upsert_classicrank_guild_row", upsert_cr)
    monkeypatch.setattr(classicrank_executors, "replace_classicrank_guild_roster_members", replace_roster)
    monkeypatch.setattr(mutation_executors, "insert_application_guild_row", AsyncMock(return_value=new_guild))

    result = await register_application_guild(server_id=100, guild=_make_cr_guild(name="Alpha"), curr_time=NOW)
    assert result.guild.id == 2
    upsert_cr.assert_awaited_once()
    replace_roster.assert_not_awaited()

    # Non-empty roster replaces roster members.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[existing_cfg, reloaded]))
    await register_application_guild(
        server_id=100,
        guild=_make_cr_guild(
            name="Alpha",
            roster=(ClassicRankGuildRosterMember(name="Lumi", world="windia", level=50),),
        ),
        curr_time=NOW,
    )
    replace_roster.assert_awaited_once()


async def test_update_guild_channel_matrix_immutability_and_min_level_clearing(monkeypatch: pytest.MonkeyPatch):
    g1 = make_guild(guild_config_id=1, server_id=100, normalized_guild_name="hive", guild_name="Hive")
    g1.open_channel_id = 601
    g1.archive_channel_id = 603
    g1.require_character = True
    g1.min_character_level = 70
    g2 = make_guild(guild_config_id=2, server_id=100, normalized_guild_name="alpha", guild_name="Alpha")
    g2.open_channel_id = 701
    g2.archive_channel_id = 603
    cfg = make_config(server_id=100, landing_channel_id=500, guilds=[g1, g2])

    # Shared archive channel across guilds is permitted.
    g3 = make_guild(guild_config_id=3, server_id=100, normalized_guild_name="beta", guild_name="Beta")
    cfg_with_g3 = make_config(
        server_id=100,
        landing_channel_id=500,
        guilds=[
            clone_server_application_guild(guild=g1),
            clone_server_application_guild(guild=g2),
            clone_server_application_guild(guild=g3),
        ],
    )
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[cfg_with_g3, cfg_with_g3]))
    update_row = AsyncMock(return_value=g3)
    monkeypatch.setattr(mutation_executors, "update_application_guild_row", update_row)
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", AsyncMock())
    assert await update_application_guild(server_id=100, guild_config_id=3, curr_time=NOW, archive_channel_id=603)

    # Disabling require_character auto-clears min_character_level.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[cfg, cfg]))
    await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, require_character=False)
    assert await_kwargs(update_row)["values"]["min_character_level"] is None

    # Collisions with landing channel, sibling slot, and other guild's open channel all reject.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))
    with pytest.raises(GuildApplicationChannelConflictError) as exc_landing:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=500)
    assert exc_landing.value.conflicting_slot == "landing_channel_id"

    with pytest.raises(GuildApplicationChannelConflictError) as exc_sibling:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=601)
    assert exc_sibling.value.conflicting_guild_config_id == 1

    with pytest.raises(GuildApplicationChannelConflictError) as exc_cross:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=701)
    assert exc_cross.value.conflicting_guild_config_id == 2

    # Immutable slot cannot be reassigned or cleared.
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, open_channel_id=999)
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, open_channel_id=None)

    # DB unique constraint fallback translates to GuildApplicationChannelConflictError.
    monkeypatch.setattr(
        mutation_executors,
        "update_application_guild_row",
        AsyncMock(
            side_effect=IntegrityError(
                "stmt",
                {},
                FakePGError(sqlstate="23505", constraint_name="uq_app_guilds_server_waitlist_channel"),
            )
        ),
    )
    with pytest.raises(GuildApplicationChannelConflictError) as exc_db:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=888)
    assert exc_db.value.target_slot == "waitlist_channel_id" and exc_db.value.channel_id == 888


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


async def test_remove_guild_and_reset_evict_only_transitioned_apps_and_preserve_resolved(
    monkeypatch: pytest.MonkeyPatch,
):
    guild = make_guild(guild_config_id=1, server_id=100)
    guild.archive_channel_id = 999
    cfg = make_config(server_id=100, guilds=[guild])
    empty_cfg = make_config(server_id=100, guilds=[])

    active_app = _make_app(app_id=10, server_id=100, applicant_user_id=200, status=GuildApplicationStatus.OPEN)
    resolved_app_id = 20
    resolved_thread_id = 800

    # Preload caches with both active app (10) and 7-day resolved app (20).
    await get_guild_applications_config_cache().load_all(loader=AsyncMock(return_value=[cfg]))
    await get_tracked_thread_index().load_all(
        loader=AsyncMock(
            return_value=[
                make_thread(thread_id=700, server_id=100, application_id=10, applicant_user_id=200),
                make_thread(thread_id=resolved_thread_id, server_id=100, application_id=resolved_app_id),
            ]
        )
    )
    await get_active_applicant_index().load_all(
        loader=AsyncMock(
            return_value=[
                make_index_row(application_id=10, server_id=100, applicant_user_id=200, thread_id=700),
                make_index_row(application_id=resolved_app_id, server_id=100, applicant_user_id=200, thread_id=800),
            ]
        )
    )

    transitioned = _make_app(
        app_id=10,
        server_id=100,
        applicant_user_id=200,
        status=GuildApplicationStatus.GUILD_REMOVED,
        thread_id=700,
    )
    call_order: list[str] = []

    async def _transition(**_kwargs: object) -> tuple[GuildApplication, ...]:
        call_order.append("transition")
        return (transitioned,)

    async def _delete_guild(**_kwargs: object) -> None:
        call_order.append("delete_guild")

    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[cfg, empty_cfg]))
    monkeypatch.setattr(
        mutation_executors,
        "select_active_guild_applications_for_update",
        AsyncMock(return_value=[active_app]),
    )
    monkeypatch.setattr(mutation_executors, "transition_applications_to_guild_removed", _transition)
    monkeypatch.setattr(mutation_executors, "delete_application_guild_row", _delete_guild)
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", AsyncMock())

    removed = await remove_application_guild(server_id=100, guild_config_id=1, curr_time=NOW)
    assert removed is not None
    # Active apps MUST transition and flush before deleting parent guild config.
    assert call_order == ["transition", "delete_guild"]
    cached_after_remove = get_guild_applications_config_cache().peek_config(server_id=100)
    assert cached_after_remove is not None and cached_after_remove.guilds == []
    assert get_tracked_thread_index().peek_thread(thread_id=700) is None
    assert get_tracked_thread_index().peek_thread(thread_id=resolved_thread_id) is not None
    assert get_active_applicant_index().peek_applicant_application_ids(
        server_id=100,
        applicant_user_id=200,
    ) == frozenset({resolved_app_id})

    # Reset deletes parent config and invalidates server indexes on ambiguous commit error.
    await get_guild_applications_config_cache().load_all(loader=AsyncMock(return_value=[cfg]))
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))
    monkeypatch.setattr(mutation_executors, "delete_server_application_config_row", AsyncMock(return_value=None))
    reset_result = await reset_server_application_config(server_id=100, curr_time=NOW)
    assert reset_result is not None
    reset_cached = get_guild_applications_config_cache().peek_config(server_id=100)
    assert reset_cached is not None and reset_cached.guilds == [] and reset_cached.landing_channel_id is None
    assert get_tracked_thread_index().peek_thread(thread_id=resolved_thread_id) is not None

    # Ambiguous commit failure invalidates cache and both lookup indexes.
    monkeypatch.setattr(
        mutation_executors,
        "delete_server_application_config_row",
        AsyncMock(side_effect=mark_commit_ambiguous(ConnectionError("lost during commit"))),
    )
    with pytest.raises(ConnectionError):
        await reset_server_application_config(server_id=100, curr_time=NOW)
    assert get_guild_applications_config_cache().peek_config(server_id=100) is None
    assert get_tracked_thread_index().lookup_thread(thread_id=resolved_thread_id) == (False, None)
    assert get_active_applicant_index().lookup_applicant(server_id=100, applicant_user_id=200) == (False, None)


async def test_config_mutation_missing_rows_sorted_locks_and_channel_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
):
    # Missing server/guild returns None cleanly.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=None))
    assert await update_application_guild(server_id=100, guild_config_id=99, curr_time=NOW, is_paused=True) is None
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
    assert await remove_application_guild(server_id=100, guild_config_id=99, curr_time=NOW) is None
    assert await reset_server_application_config(server_id=100, curr_time=NOW) is None

    g1 = make_guild(guild_config_id=1, server_id=100, normalized_guild_name="zeta", guild_name="Zeta")
    g1.open_channel_id = 601
    g1.require_character = False
    g2 = make_guild(guild_config_id=2, server_id=100, normalized_guild_name="alpha", guild_name="Alpha")
    g2.open_channel_id = 701
    cfg = make_config(server_id=100, landing_channel_id=500, guilds=[g1, g2])
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))

    # Same-call intra-guild duplicate channels and archive vs other guild's open channel reject.
    with pytest.raises(GuildApplicationChannelConflictError):
        await update_application_guild(
            server_id=100,
            guild_config_id=1,
            curr_time=NOW,
            waitlist_channel_id=800,
            threads_parent_channel_id=800,
        )
    with pytest.raises(GuildApplicationChannelConflictError):
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, archive_channel_id=701)

    # Setting min_character_level while existing require_character is False rejects.
    with pytest.raises(ValueError, match="min_character_level cannot be set"):
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, min_character_level=50)

    # Reset acquires per-guild advisory locks in sorted (world, normalized_guild_name) order.
    locked_order: list[tuple[str, str]] = []

    async def _record_guild_lock(**kwargs: object) -> None:
        locked_order.append((str(kwargs["world"]), str(kwargs["normalized_guild_name"])))

    monkeypatch.setattr(mutation_executors, "lock_guild_applications_for_update", _record_guild_lock)
    monkeypatch.setattr(mutation_executors, "select_active_guild_applications_for_update", AsyncMock(return_value=[]))
    monkeypatch.setattr(mutation_executors, "transition_applications_to_guild_removed", AsyncMock(return_value=()))
    monkeypatch.setattr(mutation_executors, "delete_server_application_config_row", AsyncMock(return_value=None))
    assert await reset_server_application_config(server_id=100, curr_time=NOW) is not None
    assert locked_order == [("windia", "alpha"), ("windia", "zeta")]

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
