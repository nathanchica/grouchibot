from datetime import UTC, datetime

import pytest

from services.context import GuildContext
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.leaders import demote_rotation_leaders, promote_rotation_leaders
from services.rotation.rotations import create_server_rotation
from services.rotation.types import CreateRotationInput, RotationRef
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    BOT_ID,
    CHANNEL_ID_1,
    DEPARTED_ID,
    GUILD_ID,
    USER_2_ID,
    InMemoryRotationDataStore,
    make_guild_with_roles,
    make_member,
    make_text_channel,
    patch_rotation_data_layer,
)

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


async def test_promote_and_demote_rotation_leaders(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    u2 = make_member(user_id=USER_2_ID)
    ch1 = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin, u2], channels=[ch1])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    await create_server_rotation(
        ctx=ctx,
        creator=admin,
        channel=ch1,
        data=CreateRotationInput(name="Henesys", alias="hene"),
    )

    # Promote u2 without requiring roster membership.
    promoted = await promote_rotation_leaders(
        ctx=ctx,
        actor=admin,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        targets=[u2, admin],
    )
    assert promoted.promoted_user_ids == (USER_2_ID,)
    assert promoted.skipped_leader_ids == (ADMIN_ID,)

    # Demote both leaders -> leaderless rotations are allowed.
    demoted = await demote_rotation_leaders(
        ctx=ctx,
        actor=admin,
        rotation=RotationRef.by_channel(CHANNEL_ID_1),
        targets=[ADMIN_ID, USER_2_ID, DEPARTED_ID],
    )
    assert demoted.demoted_user_ids == (ADMIN_ID, USER_2_ID)
    assert demoted.skipped_non_leader_ids == (DEPARTED_ID,)
    assert demoted.became_leaderless is True


async def test_demote_rotation_leaders_validates_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryRotationDataStore()
    patch_rotation_data_layer(monkeypatch=monkeypatch, store=store)

    admin = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    bot_user = make_member(user_id=BOT_ID, bot=True)
    ch1 = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    guild = make_guild_with_roles(members=[admin], channels=[ch1])
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, curr_time=NOW)

    with pytest.raises(ValueError, match="at least one target"):
        await demote_rotation_leaders(
            ctx=ctx,
            actor=admin,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            targets=[],
        )

    with pytest.raises(RotationError) as bot_err:
        await demote_rotation_leaders(
            ctx=ctx,
            actor=admin,
            rotation=RotationRef.by_channel(CHANNEL_ID_1),
            targets=[bot_user],
        )
    assert bot_err.value.code == RotationErrorCode.BOT_TARGET
