from unittest.mock import AsyncMock, MagicMock

import pytest
from pymongo import ReturnDocument

from db.constants import COLLECTION_SERVER_CONFIGS, DEFAULT_EMBED_COLOR, EmbedColor
from db.server_config import (
    add_admin_role,
    get_server_config,
    remove_admin_role,
    set_admin_roles,
    set_embed_color,
    set_fame_emojis,
    upsert_server_config,
)


def _mock_server_configs_db(collection: MagicMock) -> MagicMock:
    mock_db = MagicMock()
    mock_db.__getitem__.side_effect = lambda name: collection if name == COLLECTION_SERVER_CONFIGS else MagicMock()
    return mock_db


async def test_get_server_config_no_data_returns_defaults_read_only():
    col = MagicMock()
    col.find_one = AsyncMock(return_value=None)
    col.insert_one = AsyncMock()
    col.find_one_and_update = AsyncMock()
    mock_db = _mock_server_configs_db(col)

    config = await get_server_config(db=mock_db, server_id="guild_1")

    assert config.server_id == "guild_1"
    assert config.embed_color == DEFAULT_EMBED_COLOR
    assert config.embed_color.hex_value == 0x00FFFF
    assert config.admin_role_ids == []
    assert config.fame_emoji_id is None
    assert config.defame_emoji_id is None

    col.find_one.assert_awaited_once_with({"server_id": "guild_1"})
    col.insert_one.assert_not_called()
    col.find_one_and_update.assert_not_called()


async def test_get_server_config_with_existing_data():
    col = MagicMock()
    col.find_one = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "blurple",
            "admin_role_ids": ["role_1", "role_2"],
            "fame_emoji_id": "emoji_up",
            "defame_emoji_id": "emoji_down",
        }
    )
    mock_db = _mock_server_configs_db(col)

    config = await get_server_config(db=mock_db, server_id="guild_1")

    assert config.server_id == "guild_1"
    assert config.embed_color == EmbedColor.BLURPLE
    assert config.embed_color.hex_value == 0x5865F2
    assert config.admin_role_ids == ["role_1", "role_2"]
    assert config.fame_emoji_id == "emoji_up"
    assert config.defame_emoji_id == "emoji_down"


@pytest.mark.parametrize("color_input", [EmbedColor.ORANGE, "orange", "  ORANGE "])
async def test_set_embed_color_upserts_and_returns_config(color_input):
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "orange",
            "admin_role_ids": [],
        }
    )
    mock_db = _mock_server_configs_db(col)

    config = await set_embed_color(db=mock_db, server_id="guild_1", embed_color=color_input)

    assert config.server_id == "guild_1"
    assert config.embed_color == EmbedColor.ORANGE
    assert config.admin_role_ids == []

    col.find_one_and_update.assert_awaited_once_with(
        {"server_id": "guild_1"},
        {
            "$set": {"embed_color": "orange"},
            "$setOnInsert": {"server_id": "guild_1", "admin_role_ids": []},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


@pytest.mark.parametrize("invalid_color", ["", "cyan", "#00FFFF", 0x00FFFF, True, None])
async def test_set_embed_color_rejects_invalid_color_without_db_write(invalid_color):
    col = MagicMock()
    col.find_one_and_update = AsyncMock()
    mock_db = _mock_server_configs_db(col)

    with pytest.raises(ValueError, match="embed_color"):
        await set_embed_color(db=mock_db, server_id="guild_1", embed_color=invalid_color)  # type: ignore[arg-type]

    col.find_one_and_update.assert_not_called()


async def test_add_admin_role_upserts_with_add_to_set():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "aqua",
            "admin_role_ids": ["role_1"],
        }
    )
    mock_db = _mock_server_configs_db(col)

    config = await add_admin_role(db=mock_db, server_id="guild_1", role_id="role_1")

    assert config.embed_color == DEFAULT_EMBED_COLOR
    assert config.admin_role_ids == ["role_1"]

    col.find_one_and_update.assert_awaited_once_with(
        {"server_id": "guild_1"},
        {
            "$addToSet": {"admin_role_ids": "role_1"},
            "$setOnInsert": {"server_id": "guild_1", "embed_color": "aqua"},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def test_remove_admin_role_existing_config():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "gold",
            "admin_role_ids": ["role_2"],
        }
    )
    mock_db = _mock_server_configs_db(col)

    config = await remove_admin_role(db=mock_db, server_id="guild_1", role_id="role_1")

    assert config.embed_color == EmbedColor.GOLD
    assert config.admin_role_ids == ["role_2"]
    col.find_one_and_update.assert_awaited_once_with(
        {"server_id": "guild_1"},
        {"$pull": {"admin_role_ids": "role_1"}},
        return_document=ReturnDocument.AFTER,
    )


async def test_remove_admin_role_missing_config_returns_defaults_without_upsert():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(return_value=None)
    mock_db = _mock_server_configs_db(col)

    config = await remove_admin_role(db=mock_db, server_id="guild_1", role_id="role_1")

    assert config.server_id == "guild_1"
    assert config.embed_color == DEFAULT_EMBED_COLOR
    assert config.admin_role_ids == []
    assert "upsert" not in col.find_one_and_update.call_args[1]


async def test_set_admin_roles_deduplicates_and_upserts():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "aqua",
            "admin_role_ids": ["role_1", "role_2"],
        }
    )
    mock_db = _mock_server_configs_db(col)

    config = await set_admin_roles(
        db=mock_db,
        server_id="guild_1",
        role_ids=["role_1", "role_2", "role_1"],
    )

    assert config.admin_role_ids == ["role_1", "role_2"]
    col.find_one_and_update.assert_awaited_once_with(
        {"server_id": "guild_1"},
        {
            "$set": {"admin_role_ids": ["role_1", "role_2"]},
            "$setOnInsert": {"server_id": "guild_1", "embed_color": "aqua"},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def test_set_admin_roles_allows_clearing_with_empty_list():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "purple",
            "admin_role_ids": [],
        }
    )
    mock_db = _mock_server_configs_db(col)

    config = await set_admin_roles(db=mock_db, server_id="guild_1", role_ids=[])

    assert config.embed_color == EmbedColor.PURPLE
    assert config.admin_role_ids == []


async def test_admin_role_validation_rejects_bad_inputs():
    col = MagicMock()
    col.find_one_and_update = AsyncMock()
    mock_db = _mock_server_configs_db(col)

    with pytest.raises(ValueError, match="role_id"):
        await add_admin_role(db=mock_db, server_id="guild_1", role_id="   ")

    with pytest.raises(ValueError, match="role_id"):
        await remove_admin_role(db=mock_db, server_id="guild_1", role_id="")

    with pytest.raises(ValueError, match="role_id"):
        await set_admin_roles(db=mock_db, server_id="guild_1", role_ids=["role_1", ""])

    with pytest.raises(TypeError, match="role_ids"):
        await set_admin_roles(db=mock_db, server_id="guild_1", role_ids="role_1")

    col.find_one_and_update.assert_not_called()


async def test_set_fame_emojis_upserts_and_clears():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "aqua",
            "admin_role_ids": [],
            "fame_emoji_id": "123",
            "defame_emoji_id": None,
        }
    )
    mock_db = _mock_server_configs_db(col)

    config = await set_fame_emojis(
        db=mock_db,
        server_id="guild_1",
        fame_emoji_id=" 123 ",
        defame_emoji_id=None,
    )

    assert config.fame_emoji_id == "123"
    assert config.defame_emoji_id is None
    col.find_one_and_update.assert_awaited_once_with(
        {"server_id": "guild_1"},
        {
            "$set": {
                "fame_emoji_id": "123",
                "defame_emoji_id": None,
            },
            "$setOnInsert": {
                "server_id": "guild_1",
                "embed_color": "aqua",
                "admin_role_ids": [],
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def test_set_fame_emojis_validates_before_db_write():
    col = MagicMock()
    col.find_one_and_update = AsyncMock()
    mock_db = _mock_server_configs_db(col)

    with pytest.raises(ValueError, match="fame_emoji_id"):
        await set_fame_emojis(db=mock_db, server_id="guild_1", fame_emoji_id="   ")

    with pytest.raises(ValueError, match="defame_emoji_id"):
        await set_fame_emojis(db=mock_db, server_id="guild_1", defame_emoji_id="")

    with pytest.raises(ValueError, match="different"):
        await set_fame_emojis(db=mock_db, server_id="guild_1", fame_emoji_id="999", defame_emoji_id="999")

    col.find_one_and_update.assert_not_called()


async def test_upsert_server_config_replaces_existing_fields_and_deduplicates():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "red",
            "admin_role_ids": ["111", "222"],
            "fame_emoji_id": "333",
            "defame_emoji_id": "444",
        }
    )
    mock_db = _mock_server_configs_db(col)

    config = await upsert_server_config(
        db=mock_db,
        server_id="guild_1",
        embed_color="RED",
        admin_role_ids=["111", "222", "111"],
        fame_emoji_id=" 333 ",
        defame_emoji_id="444",
    )

    assert config.server_id == "guild_1"
    assert config.embed_color == EmbedColor.RED
    assert config.admin_role_ids == ["111", "222"]
    assert config.fame_emoji_id == "333"
    assert config.defame_emoji_id == "444"
    col.find_one_and_update.assert_awaited_once_with(
        {"server_id": "guild_1"},
        {
            "$set": {
                "embed_color": "red",
                "admin_role_ids": ["111", "222"],
                "fame_emoji_id": "333",
                "defame_emoji_id": "444",
            },
            "$setOnInsert": {"server_id": "guild_1"},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def test_upsert_server_config_validates_before_db_write():
    col = MagicMock()
    col.find_one_and_update = AsyncMock()
    mock_db = _mock_server_configs_db(col)

    with pytest.raises(ValueError, match="embed_color"):
        await upsert_server_config(db=mock_db, server_id="guild_1", embed_color="invalid")

    with pytest.raises(ValueError, match="role_id"):
        await upsert_server_config(db=mock_db, server_id="guild_1", admin_role_ids=[""])

    with pytest.raises(ValueError, match="fame_emoji_id"):
        await upsert_server_config(db=mock_db, server_id="guild_1", fame_emoji_id=" ")

    with pytest.raises(ValueError, match="different"):
        await upsert_server_config(db=mock_db, server_id="guild_1", fame_emoji_id="123", defame_emoji_id="123")

    col.find_one_and_update.assert_not_called()
