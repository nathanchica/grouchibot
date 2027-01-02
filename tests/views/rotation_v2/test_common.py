"""Tests for `views/rotation_v2/common.py`."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
import pytest

from data.rotation_v2.constants import RotationBlockState, RotationStatus
from data.rotation_v2.types import RotationSlotSummary, RotationTeamSummary
from domain.server_config.constants import EmbedColor
from services.rotation_v2.effects import RotationEffectDispatcher
from tests.views.rotation_v2.helpers import make_rotation, make_summary
from views.rotation_v2.common import (
    GuardedRotationViewMixin,
    RotationV2ViewRuntime,
    build_interaction_membership_snapshot,
    build_server_membership_snapshot,
    clear_rotation_v2_view_runtime,
    collect_summary_display_user_ids,
    edit_view_or_send_fallback_confirmation,
    extract_positive_snowflake,
    get_rotation_v2_view_runtime,
    invoke_optional_interaction_callback,
    invoke_optional_view_callback,
    register_rotation_v2_view_runtime,
    resolve_rotation_actor,
    resolve_rotation_embed_color,
    resolve_rotation_v2_dispatcher,
    run_optional_role_sync_callback,
    safe_edit_view_from_interaction,
)
from views.rotation_v2.formatting.common import ROTATION_EMBED_COLOR


def test_runtime_registry_and_dispatcher_resolution():
    dispatcher = RotationEffectDispatcher(channel_cache=SimpleNamespace())  # type: ignore[arg-type]
    explicit = RotationEffectDispatcher(channel_cache=SimpleNamespace())  # type: ignore[arg-type]
    runtime = RotationV2ViewRuntime(dispatcher=dispatcher)

    assert get_rotation_v2_view_runtime().dispatcher is None
    assert resolve_rotation_v2_dispatcher(dispatcher=None) is None

    register_rotation_v2_view_runtime(runtime)
    assert get_rotation_v2_view_runtime() is runtime
    assert resolve_rotation_v2_dispatcher(dispatcher=None) is dispatcher
    assert resolve_rotation_v2_dispatcher(dispatcher=explicit) is explicit

    clear_rotation_v2_view_runtime()
    assert get_rotation_v2_view_runtime().dispatcher is None


async def test_invoke_optional_view_callback_isolates_errors_and_propagates_cancel():
    interaction = MagicMock(spec=discord.Interaction)
    seen: list[str] = []

    async def _ok(_interaction: discord.Interaction, result: str) -> None:
        seen.append(result)

    async def _boom(_interaction: discord.Interaction, _result: str) -> None:
        raise RuntimeError("boom")

    async def _cancel(_interaction: discord.Interaction, _result: str) -> None:
        raise asyncio.CancelledError()

    await invoke_optional_view_callback(callback=None, interaction=interaction, result="x", label="none")
    await invoke_optional_view_callback(callback=_ok, interaction=interaction, result="ok", label="ok")
    assert seen == ["ok"]

    await invoke_optional_view_callback(callback=_boom, interaction=interaction, result="err", label="boom")

    with pytest.raises(asyncio.CancelledError):
        await invoke_optional_view_callback(callback=_cancel, interaction=interaction, result="c", label="cancel")


async def test_invoke_optional_interaction_callback_and_safe_edit():
    interaction = MagicMock(spec=discord.Interaction)
    seen: list[discord.Interaction] = []

    async def _ok(inter: discord.Interaction) -> None:
        seen.append(inter)

    async def _boom(_inter: discord.Interaction) -> None:
        raise RuntimeError("boom")

    async def _cancel(_inter: discord.Interaction) -> None:
        raise asyncio.CancelledError()

    await invoke_optional_interaction_callback(callback=None, interaction=interaction, label="none")
    await invoke_optional_interaction_callback(callback=_ok, interaction=interaction, label="ok")
    assert seen == [interaction]
    await invoke_optional_interaction_callback(callback=_boom, interaction=interaction, label="boom")
    with pytest.raises(asyncio.CancelledError):
        await invoke_optional_interaction_callback(callback=_cancel, interaction=interaction, label="cancel")

    fake_view = MagicMock(spec=discord.ui.LayoutView)
    response = MagicMock()
    response.status = 404
    response.reason = "Not Found"
    with patch("views.rotation_v2.common.edit_view_from_interaction", new=AsyncMock()):
        assert (
            await safe_edit_view_from_interaction(interaction=interaction, view=fake_view, context_label="test") is True
        )
    with patch(
        "views.rotation_v2.common.edit_view_from_interaction",
        new=AsyncMock(side_effect=discord.NotFound(response, "gone")),
    ):
        assert (
            await safe_edit_view_from_interaction(interaction=interaction, view=fake_view, context_label="test")
            is False
        )
    with patch(
        "views.rotation_v2.common.edit_view_from_interaction",
        new=AsyncMock(side_effect=discord.HTTPException(response, "err")),
    ):
        assert (
            await safe_edit_view_from_interaction(interaction=interaction, view=fake_view, context_label="test")
            is False
        )


async def test_role_sync_callback_isolation_and_snowflake_list_roles():
    interaction = MagicMock(spec=discord.Interaction)

    async def _ok(_inter: discord.Interaction, _res: str):
        return ("role_missing",)

    async def _boom(_inter: discord.Interaction, _res: str):
        raise RuntimeError("boom")

    async def _cancel(_inter: discord.Interaction, _res: str):
        raise asyncio.CancelledError()

    assert await run_optional_role_sync_callback(callback=None, interaction=interaction, result="x", label="none") == ()
    assert await run_optional_role_sync_callback(callback=_ok, interaction=interaction, result="x", label="ok") == (
        "role_missing",
    )
    assert (
        await run_optional_role_sync_callback(callback=_boom, interaction=interaction, result="x", label="boom") == ()
    )
    with pytest.raises(asyncio.CancelledError):
        await run_optional_role_sync_callback(callback=_cancel, interaction=interaction, result="x", label="cancel")

    # Prefer _roles SnowflakeList (including @everyone == guild.id) without touching .roles.
    class _SnowflakeMember:
        id = 50
        _roles = discord.utils.SnowflakeList([7, 9])

        @property
        def roles(self):
            raise AssertionError("should not allocate member.roles when _roles is available")

    guild = SimpleNamespace(id=100, chunked=False, members=[_SnowflakeMember()])
    snap = build_interaction_membership_snapshot(
        guild=guild,  # type: ignore[arg-type]
        server_id=100,
        user=SimpleNamespace(id=999),
    )
    assert snap is not None
    assert snap.member_role_ids_by_user[50] == frozenset({7, 9, 100})
    assert 999 not in snap.member_role_ids_by_user


async def test_resolve_rotation_actor_uses_server_admin_config():
    user = SimpleNamespace(
        id=55,
        guild_permissions=SimpleNamespace(administrator=False),
        roles=[SimpleNamespace(id=99)],
    )
    config = SimpleNamespace(admin_role_ids=(99,))
    with patch("views.rotation_v2.common.get_server_config", new=AsyncMock(return_value=config)):
        actor = await resolve_rotation_actor(server_id=100, user=user)  # type: ignore[arg-type]
    assert actor.user_id == 55
    assert actor.is_server_admin is True

    config_non_admin = SimpleNamespace(admin_role_ids=(123,))
    with patch("views.rotation_v2.common.get_server_config", new=AsyncMock(return_value=config_non_admin)):
        actor2 = await resolve_rotation_actor(server_id=100, user=user)  # type: ignore[arg-type]
    assert actor2.is_server_admin is False


def test_build_server_membership_snapshot_chunked_and_extra_members():
    assert build_server_membership_snapshot(guild=None, server_id=100) is None

    cached = SimpleNamespace(id=10, roles=[SimpleNamespace(id=1), SimpleNamespace(id=2)])
    invalid = SimpleNamespace(id=True, roles=[SimpleNamespace(id=1)])
    extra = SimpleNamespace(id=20, roles=[SimpleNamespace(id=3)])
    guild = SimpleNamespace(chunked=False, members=[cached, invalid])

    snap = build_server_membership_snapshot(
        guild=guild,  # type: ignore[arg-type]
        server_id=100,
        extra_members=(extra,),  # type: ignore[arg-type]
    )
    assert snap is not None
    assert snap.server_id == 100
    assert snap.is_complete is False
    assert snap.member_role_ids_by_user[10] == frozenset({1, 2})
    assert snap.member_role_ids_by_user[20] == frozenset({3})

    chunked_guild = SimpleNamespace(chunked=True, members=[cached])
    chunked_snap = build_server_membership_snapshot(guild=chunked_guild, server_id=100)  # type: ignore[arg-type]
    assert chunked_snap is not None
    assert chunked_snap.is_complete is True


def test_extract_positive_snowflake_and_collect_summary_display_user_ids():
    assert extract_positive_snowflake(value=123) == 123
    assert extract_positive_snowflake(value=0) is None
    assert extract_positive_snowflake(value=-1) is None
    assert extract_positive_snowflake(value=True) is None
    assert extract_positive_snowflake(value="123") is None

    rot = make_rotation(status=RotationStatus.RUNNING)
    t1, t2 = uuid4(), uuid4()
    summary = make_summary(
        rotation=rot,
        leader_ids=(1, 2),
        teams=(
            RotationTeamSummary(
                team_id=t1,
                name="T1",
                sort_order=0,
                slot_count=1,
                slots=(
                    RotationSlotSummary(
                        slot_id=uuid4(),
                        team_id=t1,
                        name="S1",
                        sort_order=0,
                        active_user_id=10,
                        active_state=RotationBlockState.CONFIRMED,
                    ),
                ),
            ),
            RotationTeamSummary(
                team_id=t2,
                name="T2",
                sort_order=1,
                slot_count=1,
                slots=(
                    RotationSlotSummary(
                        slot_id=uuid4(),
                        team_id=t2,
                        name="S2",
                        sort_order=0,
                        seeded_user_id=20,
                    ),
                ),
            ),
        ),
    )
    assert collect_summary_display_user_ids(summary=summary) == (1, 2, 10, 20)
    assert collect_summary_display_user_ids(summary=summary, team_id=t2) == (1, 2, 20)

    # Large rotations (>25 total slots) skip inline slot holders unless a specific team_id is requested.
    many_slots = tuple(
        RotationSlotSummary(
            slot_id=uuid4(),
            team_id=t1,
            name=f"Slot {i}",
            sort_order=i,
            active_user_id=100 + i,
            active_state=RotationBlockState.CONFIRMED,
        )
        for i in range(26)
    )
    large_summary = make_summary(
        rotation=rot,
        leader_ids=(1,),
        teams=(RotationTeamSummary(team_id=t1, name="T1", sort_order=0, slot_count=26, slots=many_slots),),
    )
    assert collect_summary_display_user_ids(summary=large_summary) == (1,)
    assert len(collect_summary_display_user_ids(summary=large_summary, team_id=t1)) == 27


async def test_edit_view_or_send_fallback_confirmation_and_embed_color():
    interaction = MagicMock(spec=discord.Interaction)
    fake_view = MagicMock(spec=discord.ui.LayoutView)

    with (
        patch("views.rotation_v2.common.safe_edit_view_from_interaction", new=AsyncMock(return_value=True)),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        assert (
            await edit_view_or_send_fallback_confirmation(
                interaction=interaction,
                view=fake_view,
                context_label="test card",
                confirmation="Done!",
            )
            is True
        )
    mock_notice.assert_not_awaited()

    with (
        patch("views.rotation_v2.common.safe_edit_view_from_interaction", new=AsyncMock(return_value=False)),
        patch("views.rotation_v2.common.send_ephemeral_notice", new=AsyncMock()) as mock_notice,
    ):
        assert (
            await edit_view_or_send_fallback_confirmation(
                interaction=interaction,
                view=fake_view,
                context_label="test card",
                confirmation="Done!",
            )
            is False
        )
    mock_notice.assert_awaited_once()
    assert mock_notice.await_args is not None
    assert "Done!" in mock_notice.await_args.kwargs["message"]

    custom_cfg = SimpleNamespace(embed_color=EmbedColor.GOLD)
    with patch("views.rotation_v2.common.get_server_config", new=AsyncMock(return_value=custom_cfg)):
        assert await resolve_rotation_embed_color(server_id=123) == EmbedColor.GOLD.hex_value
    with patch("views.rotation_v2.common.get_server_config", new=AsyncMock(side_effect=RuntimeError("db down"))):
        assert await resolve_rotation_embed_color(server_id=123) == ROTATION_EMBED_COLOR


async def test_guarded_rotation_view_mixin_defers_and_flushes_timeout():
    class _DummyGuardedView(GuardedRotationViewMixin):
        def __init__(self) -> None:
            self.is_ephemeral = True
            self._init_guard_state()
            self.timeouts = 0

        async def _apply_timeout(self) -> None:
            self._mark_resolved()
            self.timeouts += 1

    # Timeout fired while busy is deferred until _finish_busy_guard runs.
    v1 = _DummyGuardedView()
    v1._is_busy = True
    await v1.on_timeout()
    assert v1._timeout_pending is True
    assert v1.timeouts == 0
    await v1._finish_busy_guard()
    assert v1._timeout_pending is False
    assert v1.timeouts == 1

    # Once resolved, on_timeout is a no-op.
    await v1.on_timeout()
    assert v1.timeouts == 1
