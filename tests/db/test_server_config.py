import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bson import ObjectId
from pydantic import ValidationError
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_SERVER_CONFIGS, DEFAULT_EMBED_COLOR, EmbedColor
from db.errors import RoleOverlapError
from db.server_config import (
    SERVER_CONFIG_CACHE_TTL_SECONDS,
    add_admin_role,
    clear_server_config_cache,
    get_server_config,
    invalidate_server_config_cache,
    remove_admin_role,
    set_admin_roles,
    set_blocked_roles,
    set_embed_color,
    set_fame_emojis,
    upsert_server_config,
)


def _mock_server_configs_db(collection: MagicMock) -> MagicMock:
    mock_db = MagicMock()
    mock_db.__getitem__.side_effect = lambda name: collection if name == COLLECTION_SERVER_CONFIGS else MagicMock()
    return mock_db


@pytest.fixture(autouse=True)
def _reset_server_config_cache():
    clear_server_config_cache()
    yield
    clear_server_config_cache()


async def test_get_server_config_missing_and_existing():
    col = MagicMock()
    col.find_one = AsyncMock(return_value=None)
    col.insert_one = AsyncMock()
    col.find_one_and_update = AsyncMock()
    mock_db = _mock_server_configs_db(col)

    default_config = await get_server_config(db=mock_db, server_id=" guild_1 ")
    assert default_config.server_id == "guild_1"
    assert default_config.embed_color == DEFAULT_EMBED_COLOR
    assert default_config.embed_color.hex_value == 0x00FFFF
    assert default_config.admin_role_ids == []
    assert default_config.blocked_role_ids == []
    assert default_config.fame_emoji_id is None
    assert default_config.defame_emoji_id is None
    col.find_one.assert_awaited_once_with({"server_id": "guild_1"})
    col.insert_one.assert_not_called()
    col.find_one_and_update.assert_not_called()

    col.find_one = AsyncMock(
        return_value={
            "server_id": "guild_2",
            "embed_color": "blurple",
            "admin_role_ids": ["role_1", "role_2"],
            "blocked_role_ids": ["role_3"],
            "fame_emoji_id": "⭐",
            "defame_emoji_id": "👎",
        }
    )
    existing = await get_server_config(db=mock_db, server_id="guild_2")
    assert existing.embed_color == EmbedColor.BLURPLE
    assert existing.embed_color.hex_value == 0x5865F2
    assert existing.admin_role_ids == ["role_1", "role_2"]
    assert existing.blocked_role_ids == ["role_3"]
    assert existing.fame_emoji_id == "⭐"
    assert existing.defame_emoji_id == "👎"


@pytest.mark.parametrize("color_input", [EmbedColor.ORANGE, "orange", "  ORANGE "])
async def test_set_embed_color_upserts_and_returns_config(color_input: EmbedColor | str):
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={"server_id": "guild_1", "embed_color": "orange", "admin_role_ids": []}
    )
    mock_db = _mock_server_configs_db(col)

    config = await set_embed_color(db=mock_db, server_id="guild_1", embed_color=color_input)

    assert config.embed_color == EmbedColor.ORANGE
    col.find_one_and_update.assert_awaited_once_with(
        {"server_id": "guild_1"},
        {
            "$set": {"embed_color": "orange"},
            "$setOnInsert": {"server_id": "guild_1", "admin_role_ids": [], "blocked_role_ids": []},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def test_set_embed_color_rejects_invalid_before_db_write():
    col = MagicMock()
    col.find_one_and_update = AsyncMock()
    mock_db = _mock_server_configs_db(col)

    with pytest.raises(ValueError, match="embed_color"):
        await set_embed_color(db=mock_db, server_id="guild_1", embed_color="cyan")

    col.find_one_and_update.assert_not_called()


async def test_add_remove_and_set_admin_roles():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={"server_id": "guild_1", "embed_color": "aqua", "admin_role_ids": ["role_1"]}
    )
    mock_db = _mock_server_configs_db(col)

    added = await add_admin_role(db=mock_db, server_id="guild_1", role_id=" role_1 ")
    assert added.admin_role_ids == ["role_1"]
    col.find_one_and_update.assert_awaited_with(
        {"server_id": "guild_1", "blocked_role_ids": {"$nin": ["role_1"]}},
        {"$addToSet": {"admin_role_ids": "role_1"}},
        return_document=ReturnDocument.AFTER,
    )

    col.find_one_and_update.return_value = {
        "server_id": "guild_1",
        "embed_color": "gold",
        "admin_role_ids": ["role_2"],
    }
    removed = await remove_admin_role(db=mock_db, server_id="guild_1", role_id="role_1")
    assert removed.admin_role_ids == ["role_2"]
    col.find_one_and_update.assert_awaited_with(
        {"server_id": "guild_1"},
        {"$pull": {"admin_role_ids": "role_1"}},
        return_document=ReturnDocument.AFTER,
    )

    col.find_one_and_update.return_value = None
    removed_missing = await remove_admin_role(db=mock_db, server_id="guild_1", role_id="role_1")
    assert removed_missing.embed_color == DEFAULT_EMBED_COLOR
    assert removed_missing.admin_role_ids == []

    col.find_one_and_update.return_value = {
        "server_id": "guild_1",
        "embed_color": "aqua",
        "admin_role_ids": ["role_1", "role_2"],
    }
    replaced = await set_admin_roles(db=mock_db, server_id="guild_1", role_ids=["role_1", "role_2", "role_1"])
    assert replaced.admin_role_ids == ["role_1", "role_2"]
    col.find_one_and_update.assert_awaited_with(
        {"server_id": "guild_1", "blocked_role_ids": {"$nin": ["role_1", "role_2"]}},
        {"$set": {"admin_role_ids": ["role_1", "role_2"]}},
        return_document=ReturnDocument.AFTER,
    )

    col.find_one_and_update.return_value = {
        "server_id": "guild_1",
        "embed_color": "aqua",
        "admin_role_ids": [],
    }
    cleared = await set_admin_roles(db=mock_db, server_id="guild_1", role_ids=[])
    assert cleared.admin_role_ids == []
    col.find_one_and_update.assert_awaited_with(
        {"server_id": "guild_1"},
        {
            "$set": {"admin_role_ids": []},
            "$setOnInsert": {"server_id": "guild_1", "embed_color": "aqua", "blocked_role_ids": []},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def test_set_blocked_roles():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "aqua",
            "admin_role_ids": [],
            "blocked_role_ids": ["role_3", "role_4"],
        }
    )
    mock_db = _mock_server_configs_db(col)

    replaced = await set_blocked_roles(
        db=mock_db,
        server_id="guild_1",
        role_ids=["role_3", "role_4", "role_3"],
    )
    assert replaced.blocked_role_ids == ["role_3", "role_4"]
    col.find_one_and_update.assert_awaited_with(
        {"server_id": "guild_1", "admin_role_ids": {"$nin": ["role_3", "role_4"]}},
        {"$set": {"blocked_role_ids": ["role_3", "role_4"]}},
        return_document=ReturnDocument.AFTER,
    )

    col.find_one_and_update.return_value = {
        "server_id": "guild_1",
        "embed_color": "aqua",
        "admin_role_ids": [],
        "blocked_role_ids": [],
    }
    cleared = await set_blocked_roles(db=mock_db, server_id="guild_1", role_ids=[])
    assert cleared.blocked_role_ids == []
    col.find_one_and_update.assert_awaited_with(
        {"server_id": "guild_1"},
        {
            "$set": {"blocked_role_ids": []},
            "$setOnInsert": {"server_id": "guild_1", "embed_color": "aqua", "admin_role_ids": []},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def test_admin_and_blocked_role_mutations_reject_bad_inputs_without_db_write():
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
    with pytest.raises(ValueError, match="role_id"):
        await set_blocked_roles(db=mock_db, server_id="guild_1", role_ids=["role_1", ""])
    with pytest.raises(TypeError, match="role_ids"):
        await set_blocked_roles(db=mock_db, server_id="guild_1", role_ids="role_1")

    col.find_one_and_update.assert_not_called()


async def test_set_fame_emojis_and_upsert_server_config():
    col = MagicMock()
    col.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "aqua",
            "admin_role_ids": [],
            "fame_emoji_id": "⭐",
            "defame_emoji_id": "999888777",
        }
    )
    mock_db = _mock_server_configs_db(col)

    emoji_cfg = await set_fame_emojis(
        db=mock_db,
        server_id="guild_1",
        fame_emoji_id=" ⭐ ",
        defame_emoji_id="<:boo:999888777>",
    )
    assert emoji_cfg.fame_emoji_id == "⭐"
    assert emoji_cfg.defame_emoji_id == "999888777"
    col.find_one_and_update.assert_awaited_with(
        {"server_id": "guild_1"},
        {
            "$set": {"fame_emoji_id": "⭐", "defame_emoji_id": "999888777"},
            "$setOnInsert": {
                "server_id": "guild_1",
                "embed_color": "aqua",
                "admin_role_ids": [],
                "blocked_role_ids": [],
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )

    col.find_one_and_update.return_value = {
        "server_id": "guild_1",
        "embed_color": "red",
        "admin_role_ids": ["111", "222"],
        "blocked_role_ids": ["333", "444"],
        "fame_emoji_id": "333",
        "defame_emoji_id": None,
    }
    full_cfg = await upsert_server_config(
        db=mock_db,
        server_id="guild_1",
        embed_color="RED",
        admin_role_ids=["111", "222", "111"],
        blocked_role_ids=["333", "444", "333"],
        fame_emoji_id=" 333 ",
        defame_emoji_id=None,
    )
    assert full_cfg.embed_color == EmbedColor.RED
    assert full_cfg.admin_role_ids == ["111", "222"]
    assert full_cfg.blocked_role_ids == ["333", "444"]
    assert full_cfg.fame_emoji_id == "333"
    assert full_cfg.defame_emoji_id is None
    col.find_one_and_update.assert_awaited_with(
        {"server_id": "guild_1"},
        {
            "$set": {
                "embed_color": "red",
                "admin_role_ids": ["111", "222"],
                "blocked_role_ids": ["333", "444"],
                "fame_emoji_id": "333",
                "defame_emoji_id": None,
            },
            "$setOnInsert": {"server_id": "guild_1"},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def test_set_fame_emojis_and_upsert_validate_and_guard_none_doc():
    col = MagicMock()
    col.find_one_and_update = AsyncMock()
    mock_db = _mock_server_configs_db(col)

    with pytest.raises(ValueError, match="different"):
        await set_fame_emojis(db=mock_db, server_id="guild_1", fame_emoji_id="⭐", defame_emoji_id="⭐️")
    with pytest.raises(ValueError, match="embed_color"):
        await upsert_server_config(db=mock_db, server_id="guild_1", embed_color="invalid")
    with pytest.raises(RoleOverlapError) as overlap_exc:
        await upsert_server_config(
            db=mock_db,
            server_id="guild_1",
            admin_role_ids=["111", "222"],
            blocked_role_ids=["222", "333"],
        )
    assert overlap_exc.value.overlapping_role_ids == ("222",)
    col.find_one_and_update.assert_not_called()

    col.find_one_and_update.return_value = None
    with pytest.raises(RuntimeError, match="Failed to upsert server config"):
        await set_embed_color(db=mock_db, server_id="guild_1", embed_color=EmbedColor.RED)


async def test_disjoint_role_insert_overlap_rejection_and_concurrency_retries():
    col = MagicMock()
    mock_db = _mock_server_configs_db(col)
    inserted_id = ObjectId()

    # Missing document inserts cleanly and invalidates cache.
    col.find_one = AsyncMock(side_effect=[{"server_id": "guild_1", "embed_color": "aqua"}, None])
    await get_server_config(db=mock_db, server_id="guild_1")
    col.find_one_and_update = AsyncMock(return_value=None)
    col.insert_one = AsyncMock(return_value=SimpleNamespace(inserted_id=inserted_id))

    created = await set_admin_roles(db=mock_db, server_id="guild_1", role_ids=["111", "222"])
    assert created._id == inserted_id
    assert created.admin_role_ids == ["111", "222"]
    assert created.blocked_role_ids == []
    col.insert_one.assert_awaited_once_with(
        {
            "server_id": "guild_1",
            "embed_color": "aqua",
            "admin_role_ids": ["111", "222"],
            "blocked_role_ids": [],
        }
    )
    assert invalidate_server_config_cache(db=mock_db, server_id="guild_1") is False

    # Overlap rejection for add_admin_role, set_admin_roles, and set_blocked_roles invalidates cache without insert.
    for fn, existing_doc, expected_overlap in (
        (
            lambda: add_admin_role(db=mock_db, server_id="guild_1", role_id="222"),
            {"server_id": "guild_1", "admin_role_ids": ["111"], "blocked_role_ids": ["222"]},
            ("222",),
        ),
        (
            lambda: set_admin_roles(db=mock_db, server_id="guild_1", role_ids=["111", "222", "333"]),
            {"server_id": "guild_1", "admin_role_ids": [], "blocked_role_ids": ["333", "222"]},
            ("222", "333"),
        ),
        (
            lambda: set_blocked_roles(db=mock_db, server_id="guild_1", role_ids=["111", "444"]),
            {"server_id": "guild_1", "admin_role_ids": ["444", "111"], "blocked_role_ids": []},
            ("444", "111"),
        ),
    ):
        col.find_one = AsyncMock(return_value={"server_id": "guild_1", "embed_color": "aqua"})
        await get_server_config(db=mock_db, server_id="guild_1")
        col.find_one_and_update = AsyncMock(return_value=None)
        col.find_one = AsyncMock(return_value=existing_doc)
        col.insert_one = AsyncMock()
        with pytest.raises(RoleOverlapError) as exc_info:
            await fn()
        assert exc_info.value.overlapping_role_ids == expected_overlap
        col.insert_one.assert_not_awaited()
        assert invalidate_server_config_cache(db=mock_db, server_id="guild_1") is False

    # Concurrent DuplicateKeyError on insert retries cleanly and succeeds on second attempt.
    async def mutating_dup_insert(doc: dict) -> SimpleNamespace:
        doc["_id"] = ObjectId()
        raise DuplicateKeyError("E11000 duplicate key error")

    col.find_one_and_update = AsyncMock(
        side_effect=[
            None,
            {"server_id": "guild_1", "embed_color": "aqua", "admin_role_ids": [], "blocked_role_ids": ["999"]},
        ]
    )
    col.find_one = AsyncMock(return_value=None)
    col.insert_one = AsyncMock(side_effect=mutating_dup_insert)
    retried = await set_blocked_roles(db=mock_db, server_id="guild_1", role_ids=["999"])
    assert retried.blocked_role_ids == ["999"]
    assert col.find_one_and_update.await_count == 2

    # TransientTransactionError DuplicateKeyError is not retried.
    col.find_one_and_update = AsyncMock(return_value=None)
    col.find_one = AsyncMock(return_value=None)
    col.insert_one = AsyncMock(
        side_effect=DuplicateKeyError(
            "E11000 duplicate key error",
            11000,
            {"code": 11000, "errorLabels": ["TransientTransactionError"]},
        )
    )
    with pytest.raises(DuplicateKeyError):
        await set_admin_roles(db=mock_db, server_id="guild_1", role_ids=["111"])
    assert col.insert_one.await_count == 1

    # Concurrent overlap cleared between find_one_and_update and find_one retries and succeeds.
    col.find_one_and_update = AsyncMock(
        side_effect=[
            None,
            {"server_id": "guild_1", "embed_color": "aqua", "admin_role_ids": ["111"], "blocked_role_ids": []},
        ]
    )
    col.find_one = AsyncMock(return_value={"server_id": "guild_1", "admin_role_ids": [], "blocked_role_ids": []})
    col.insert_one = AsyncMock()
    recovered = await set_admin_roles(db=mock_db, server_id="guild_1", role_ids=["111"])
    assert recovered.admin_role_ids == ["111"]
    col.insert_one.assert_not_awaited()
    assert col.find_one_and_update.await_count == 2

    # Exhausted retries raise RuntimeError.
    col.find_one_and_update = AsyncMock(return_value=None)
    col.find_one = AsyncMock(return_value={"server_id": "guild_1", "admin_role_ids": [], "blocked_role_ids": []})
    with pytest.raises(RuntimeError, match="concurrent modifications"):
        await set_admin_roles(db=mock_db, server_id="guild_1", role_ids=["111"])


@pytest.mark.parametrize(
    "doc",
    [
        None,
        {
            "server_id": "guild_1",
            "embed_color": "gold",
            "admin_role_ids": ["111"],
            "fame_emoji_id": "777",
            "defame_emoji_id": "888",
        },
    ],
)
async def test_get_server_config_caches_within_ttl(doc: dict | None):
    col = MagicMock()
    col.find_one = AsyncMock(return_value=doc)
    mock_db = _mock_server_configs_db(col)

    first = await get_server_config(db=mock_db, server_id="guild_1")
    second = await get_server_config(db=mock_db, server_id=" guild_1 ")

    assert first == second
    col.find_one.assert_awaited_once_with({"server_id": "guild_1"})


async def test_get_server_config_coalesces_concurrent_misses_and_does_not_cache_errors():
    col = MagicMock()
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_find_one(_query: dict) -> dict:
        started.set()
        await release.wait()
        return {"server_id": "guild_1", "embed_color": "green", "admin_role_ids": []}

    col.find_one = AsyncMock(side_effect=slow_find_one)
    mock_db = _mock_server_configs_db(col)

    task1 = asyncio.create_task(get_server_config(db=mock_db, server_id="guild_1"))
    await started.wait()
    task2 = asyncio.create_task(get_server_config(db=mock_db, server_id="guild_1"))
    release.set()

    res1, res2 = await asyncio.gather(task1, task2)
    assert res1 == res2
    assert res1.embed_color == EmbedColor.GREEN
    col.find_one.assert_awaited_once_with({"server_id": "guild_1"})

    clear_server_config_cache()
    col.find_one = AsyncMock(
        side_effect=[
            RuntimeError("Mongo timeout"),
            {"server_id": "guild_1", "embed_color": "blue", "admin_role_ids": []},
        ]
    )
    with pytest.raises(RuntimeError, match="Mongo timeout"):
        await get_server_config(db=mock_db, server_id="guild_1")

    recovered = await get_server_config(db=mock_db, server_id="guild_1")
    assert recovered.embed_color == EmbedColor.BLUE
    assert col.find_one.await_count == 2


async def test_get_server_config_use_cache_false_and_ttl_expiry(monkeypatch: pytest.MonkeyPatch):
    col = MagicMock()
    col.find_one = AsyncMock(
        side_effect=[
            {"server_id": "guild_1", "embed_color": "aqua", "admin_role_ids": []},
            {"server_id": "guild_1", "embed_color": "pink", "admin_role_ids": []},
        ]
    )
    mock_db = _mock_server_configs_db(col)

    assert (await get_server_config(db=mock_db, server_id="guild_1", use_cache=False)).embed_color == EmbedColor.AQUA
    assert (await get_server_config(db=mock_db, server_id="guild_1", use_cache=False)).embed_color == EmbedColor.PINK
    assert col.find_one.await_count == 2

    loop = asyncio.get_running_loop()
    orig_call_later = loop.call_later
    scheduled: list[tuple[float, object, tuple[object, ...]]] = []

    def spy_call_later(delay, callback, *args, context=None):
        scheduled.append((delay, callback, args))
        return orig_call_later(delay, callback, *args, context=context)

    monkeypatch.setattr(loop, "call_later", spy_call_later)
    col.find_one = AsyncMock(
        side_effect=[
            {"server_id": "guild_1", "embed_color": "aqua", "admin_role_ids": []},
            {"server_id": "guild_1", "embed_color": "gold", "admin_role_ids": []},
        ]
    )

    assert (await get_server_config(db=mock_db, server_id="guild_1")).embed_color == EmbedColor.AQUA
    assert len(scheduled) == 1
    delay, callback, args = scheduled[0]
    assert delay == SERVER_CONFIG_CACHE_TTL_SECONDS
    callback(*args)  # type: ignore[operator]

    assert (await get_server_config(db=mock_db, server_id="guild_1")).embed_color == EmbedColor.GOLD
    assert col.find_one.await_count == 2


@pytest.mark.parametrize(
    "mutate_fn",
    [
        lambda db: set_embed_color(db=db, server_id="guild_1", embed_color=EmbedColor.RED),
        lambda db: add_admin_role(db=db, server_id="guild_1", role_id="999"),
        lambda db: remove_admin_role(db=db, server_id="guild_1", role_id="999"),
        lambda db: set_admin_roles(db=db, server_id="guild_1", role_ids=["999"]),
        lambda db: set_blocked_roles(db=db, server_id="guild_1", role_ids=["888"]),
        lambda db: set_fame_emojis(db=db, server_id="guild_1", fame_emoji_id="777"),
        lambda db: upsert_server_config(db=db, server_id="guild_1", embed_color=EmbedColor.RED),
    ],
)
async def test_server_config_mutations_invalidate_cache(mutate_fn):
    col = MagicMock()
    col.find_one = AsyncMock(
        side_effect=[
            {"server_id": "guild_1", "embed_color": "aqua", "admin_role_ids": []},
            {"server_id": "guild_1", "embed_color": "red", "admin_role_ids": ["999"], "fame_emoji_id": "777"},
        ]
    )
    col.find_one_and_update = AsyncMock(
        return_value={"server_id": "guild_1", "embed_color": "red", "admin_role_ids": ["999"], "fame_emoji_id": "777"}
    )
    mock_db = _mock_server_configs_db(col)

    initial = await get_server_config(db=mock_db, server_id="guild_1")
    assert initial.embed_color == EmbedColor.AQUA

    await mutate_fn(mock_db)

    refreshed = await get_server_config(db=mock_db, server_id="guild_1")
    assert refreshed.embed_color == EmbedColor.RED
    assert col.find_one.await_count == 2


async def test_cache_invalidation_isolation_and_no_bool_evaluation():
    col = MagicMock()
    col.find_one = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "embed_color": "gold",
            "admin_role_ids": ["111"],
            "fame_emoji_id": "777",
            "defame_emoji_id": "888",
        }
    )

    class FakeMongoDb:
        def __bool__(self):
            raise NotImplementedError("Database objects do not implement truth value testing or bool()")

        def __getitem__(self, name: str):
            return col if name == COLLECTION_SERVER_CONFIGS else MagicMock()

    fake_db = FakeMongoDb()

    first = await get_server_config(db=fake_db, server_id="guild_1")  # type: ignore[arg-type]
    first.admin_role_ids.append("999")
    second = await get_server_config(db=fake_db, server_id="guild_1")  # type: ignore[arg-type]
    assert second is not first
    assert second.admin_role_ids == ["111"]
    assert col.find_one.await_count == 1
    with pytest.raises(ValidationError, match="frozen"):
        second.fame_emoji_id = "000"  # type: ignore[misc]

    assert invalidate_server_config_cache(db=fake_db, server_id="guild_1") is True  # type: ignore[arg-type]
    assert invalidate_server_config_cache(db=fake_db, server_id="guild_1") is False  # type: ignore[arg-type]

    await get_server_config(db=fake_db, server_id="guild_1")  # type: ignore[arg-type]
    assert col.find_one.await_count == 2

    clear_server_config_cache()
    await get_server_config(db=fake_db, server_id="guild_1")  # type: ignore[arg-type]
    assert col.find_one.await_count == 3
