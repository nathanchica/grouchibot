from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import discord

from db.constants import COLLECTION_PARTIES, COLLECTION_SERVER_CONFIGS, EmbedColor
from services.context import GuildContext
from services.party.types import PartyActionContext
from tests.db.parties.fake_collection import InMemoryPartiesCollection, attach_mock_party_transactions
from utils.lock import KeyedAsyncLock

GUILD_ID = 111000000000000001
OTHER_GUILD_ID = 111000000000000002
ADMIN_ROLE_ID = 999000000000000001
LEADER_ID = 200000000000000001
USER_2_ID = 200000000000000002
USER_3_ID = 200000000000000003
USER_4_ID = 200000000000000004
ADMIN_ID = 300000000000000001
BOT_ID = 400000000000000001
DEPARTED_ID = 500000000000000001


def make_member(
    *,
    user_id: int,
    guild_id: int = GUILD_ID,
    role_ids: list[int] | None = None,
    moderate_members: bool = False,
    administrator: bool = False,
    bot: bool = False,
    system: bool = False,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.guild = MagicMock(spec=discord.Guild, id=guild_id)
    member.bot = bot
    member.system = system
    member.display_name = f"User{user_id}"
    roles = []
    for rid in role_ids or []:
        role = MagicMock(spec=discord.Role)
        role.id = rid
        roles.append(role)
    member.roles = roles
    perms = MagicMock(spec=discord.Permissions)
    perms.moderate_members = moderate_members
    perms.administrator = administrator
    member.guild_permissions = perms
    return member


def make_role_obj(*, role_id: int, name: str, position: int) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.position = position
    role.is_default = MagicMock(return_value=False)
    role.__ge__ = lambda self, other: self.position >= other.position
    role.edit = AsyncMock()
    role.delete = AsyncMock()
    return role


def make_fake_db(
    *,
    admin_role_ids: list[str] | None = None,
) -> tuple[MagicMock, InMemoryPartiesCollection]:
    parties_col = InMemoryPartiesCollection()
    config_doc = {
        "server_id": str(GUILD_ID),
        "embed_color": EmbedColor.PINK.value,
        "admin_role_ids": admin_role_ids if admin_role_ids is not None else [str(ADMIN_ROLE_ID)],
    }
    config_col = MagicMock()
    config_col.find_one = AsyncMock(
        side_effect=lambda filt: config_doc if filt.get("server_id") == str(GUILD_ID) else None
    )

    mock_db = MagicMock()
    mock_db.__getitem__.side_effect = lambda name: (
        parties_col if name == COLLECTION_PARTIES else config_col if name == COLLECTION_SERVER_CONFIGS else MagicMock()
    )
    attach_mock_party_transactions(mock_db, parties_col)
    return mock_db, parties_col


def make_party_ctx(
    db: object,
    *,
    guild_id: int = GUILD_ID,
    guild: discord.Guild | None = None,
    bot: discord.Client | None = None,
    now: datetime | None = None,
    locks: KeyedAsyncLock[tuple[str, str]] | None = None,
) -> GuildContext:
    if locks is not None:
        return PartyActionContext(
            db=db,  # type: ignore[arg-type]
            guild_id=guild_id,
            guild=guild,
            bot=bot,
            now=now,
            locks=locks,
        )
    return GuildContext(
        db=db,  # type: ignore[arg-type]
        guild_id=guild_id,
        guild=guild,
        bot=bot,
        now=now,
    )
