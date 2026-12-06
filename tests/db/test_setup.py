from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pymongo.errors import OperationFailure

from db.constants import (
    COLLECTION_FAME_CARDS,
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_PARTIES,
    COLLECTION_SERVER_CONFIGS,
    COLLECTION_USER_FAME_TOTALS,
    COLLECTION_USER_TIMEOUTS,
    PARTY_MAX_MEMBERS,
)
from db.schemas import (
    FAME_CARDS_INDEXES,
    FAME_CARDS_VALIDATOR,
    FAME_TRANSACTIONS_INDEXES,
    FAME_TRANSACTIONS_VALIDATOR,
    PARTIES_INDEXES,
    PARTIES_VALIDATOR,
    SERVER_CONFIGS_INDEXES,
    SERVER_CONFIGS_VALIDATOR,
    USER_FAME_TOTALS_INDEXES,
    USER_FAME_TOTALS_VALIDATOR,
    USER_TIMEOUTS_INDEXES,
    USER_TIMEOUTS_VALIDATOR,
)
from db.setup import cli_main, ensure_collection_schema, init_db


async def test_ensure_collection_schema_creates_when_missing():
    mock_db = MagicMock()
    mock_db.list_collection_names = AsyncMock(return_value=["other_col"])
    mock_db.create_collection = AsyncMock()
    mock_db.command = AsyncMock()

    await ensure_collection_schema(
        database=mock_db,
        collection_name=COLLECTION_SERVER_CONFIGS,
        validator=SERVER_CONFIGS_VALIDATOR,
    )

    mock_db.create_collection.assert_awaited_once_with(COLLECTION_SERVER_CONFIGS, validator=SERVER_CONFIGS_VALIDATOR)
    mock_db.command.assert_not_awaited()


async def test_ensure_collection_schema_updates_existing_and_handles_operation_failure():
    mock_db = MagicMock()
    mock_db.list_collection_names = AsyncMock(return_value=[COLLECTION_SERVER_CONFIGS])
    mock_db.create_collection = AsyncMock()
    mock_db.command = AsyncMock(return_value={"ok": 1})

    await ensure_collection_schema(
        database=mock_db,
        collection_name=COLLECTION_SERVER_CONFIGS,
        validator=SERVER_CONFIGS_VALIDATOR,
    )

    mock_db.create_collection.assert_not_awaited()
    mock_db.command.assert_awaited_once_with(
        {
            "collMod": COLLECTION_SERVER_CONFIGS,
            "validator": SERVER_CONFIGS_VALIDATOR,
            "validationLevel": "moderate",
        }
    )

    # Insufficient permissions / unsupported collMod logs warning without failing setup
    mock_db.command = AsyncMock(side_effect=OperationFailure("not authorized"))
    await ensure_collection_schema(
        database=mock_db,
        collection_name=COLLECTION_SERVER_CONFIGS,
        validator=SERVER_CONFIGS_VALIDATOR,
    )

    # Unexpected non-OperationFailure errors still propagate
    mock_db.command = AsyncMock(side_effect=RuntimeError("connection dropped"))
    with pytest.raises(RuntimeError, match="connection dropped"):
        await ensure_collection_schema(
            database=mock_db,
            collection_name=COLLECTION_SERVER_CONFIGS,
            validator=SERVER_CONFIGS_VALIDATOR,
        )


async def test_init_db_initializes_all_collections_schemas_and_indexes():
    mock_db = MagicMock()
    mock_db.name = "grouchibot_test"
    mock_db.list_collection_names = AsyncMock(return_value=[COLLECTION_USER_FAME_TOTALS])
    mock_db.create_collection = AsyncMock()
    mock_db.command = AsyncMock(return_value={"ok": 1})

    expected_specs = [
        (COLLECTION_USER_FAME_TOTALS, USER_FAME_TOTALS_VALIDATOR, USER_FAME_TOTALS_INDEXES, ["uniq_server_user"]),
        (
            COLLECTION_FAME_TRANSACTIONS,
            FAME_TRANSACTIONS_VALIDATOR,
            FAME_TRANSACTIONS_INDEXES,
            ["uniq_server_source_source_id_giver_receiver"],
        ),
        (COLLECTION_FAME_CARDS, FAME_CARDS_VALIDATOR, FAME_CARDS_INDEXES, ["uniq_card_id"]),
        (COLLECTION_SERVER_CONFIGS, SERVER_CONFIGS_VALIDATOR, SERVER_CONFIGS_INDEXES, ["uniq_server_id"]),
        (COLLECTION_USER_TIMEOUTS, USER_TIMEOUTS_VALIDATOR, USER_TIMEOUTS_INDEXES, ["uniq_server_user"]),
        (
            COLLECTION_PARTIES,
            PARTIES_VALIDATOR,
            PARTIES_INDEXES,
            ["uniq_server_alias", "idx_member_expires_at"],
        ),
    ]

    index_map = {idx.document["name"]: idx.document for idx in PARTIES_INDEXES}
    assert index_map["uniq_server_alias"]["unique"] is True
    assert index_map["idx_member_expires_at"]["partialFilterExpression"] == {"members.expires_at": {"$type": "date"}}
    assert "quest" in PARTIES_VALIDATOR["$jsonSchema"]["properties"]["category"]["enum"]
    assert PARTIES_VALIDATOR["$jsonSchema"]["properties"]["members"]["maxItems"] == PARTY_MAX_MEMBERS == 1000
    assert "leader_ids" in PARTIES_VALIDATOR["$jsonSchema"]["required"]
    assert PARTIES_VALIDATOR["$jsonSchema"]["properties"]["leader_ids"]["maxItems"] == 25
    assert PARTIES_VALIDATOR["$jsonSchema"]["properties"]["leader_ids"]["uniqueItems"] is True
    assert "blocked_role_ids" in SERVER_CONFIGS_VALIDATOR["$jsonSchema"]["properties"]
    assert "blocked_role_ids" not in SERVER_CONFIGS_VALIDATOR["$jsonSchema"]["required"]

    collections = {}
    for name, _validator, _indexes, idx_names in expected_specs:
        col = MagicMock()
        col.create_indexes = AsyncMock(return_value=idx_names)
        collections[name] = col
    mock_db.__getitem__.side_effect = collections.__getitem__

    results = await init_db(mock_db)

    assert results == {name: idx_names for name, _v, _i, idx_names in expected_specs}
    mock_db.command.assert_awaited_once_with(
        {
            "collMod": COLLECTION_USER_FAME_TOTALS,
            "validator": USER_FAME_TOTALS_VALIDATOR,
            "validationLevel": "moderate",
        }
    )
    for name, validator, indexes, _idx_names in expected_specs:
        if name != COLLECTION_USER_FAME_TOTALS:
            mock_db.create_collection.assert_any_await(name, validator=validator)
        collections[name].create_indexes.assert_awaited_once_with(indexes)


async def test_cli_main_exits_when_mongo_uri_missing():
    with (
        patch("db.setup.load_dotenv") as mock_load_dotenv,
        patch("db.setup.is_configured_mongo_uri", return_value=False),
        patch("db.setup.get_database") as mock_get_db,
        patch("db.setup.close_mongo_client", new=AsyncMock()) as mock_close,
        pytest.raises(SystemExit) as exc_info,
    ):
        await cli_main()

    assert exc_info.value.code == 1
    mock_load_dotenv.assert_called_once_with()
    mock_get_db.assert_not_called()
    mock_close.assert_not_awaited()


async def test_cli_main_runs_init_and_always_closes_client():
    fake_db = MagicMock()
    fake_db.name = "grouchibot"

    with (
        patch("db.setup.load_dotenv") as mock_load_dotenv,
        patch("db.setup.is_configured_mongo_uri", return_value=True),
        patch("db.setup.get_database", return_value=fake_db),
        patch("db.setup.ping_database", new=AsyncMock(return_value=True)) as mock_ping,
        patch(
            "db.setup.init_db",
            new=AsyncMock(return_value={COLLECTION_SERVER_CONFIGS: ["uniq_server_id"]}),
        ) as mock_init,
        patch("db.setup.close_mongo_client", new=AsyncMock()) as mock_close,
    ):
        await cli_main()

    mock_load_dotenv.assert_called_once_with()
    mock_ping.assert_awaited_once_with(fake_db)
    mock_init.assert_awaited_once_with(fake_db)
    mock_close.assert_awaited_once_with()

    with (
        patch("db.setup.load_dotenv"),
        patch("db.setup.is_configured_mongo_uri", return_value=True),
        patch("db.setup.get_database", return_value=fake_db),
        patch("db.setup.ping_database", new=AsyncMock(side_effect=RuntimeError("ping failed"))),
        patch("db.setup.init_db", new=AsyncMock()) as mock_init_skipped,
        patch("db.setup.close_mongo_client", new=AsyncMock()) as mock_close_on_err,
        pytest.raises(SystemExit) as exc_info,
    ):
        await cli_main()

    assert exc_info.value.code == 1
    mock_init_skipped.assert_not_awaited()
    mock_close_on_err.assert_awaited_once_with()
