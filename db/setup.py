import asyncio
import logging
import os
import sys
from collections.abc import Mapping
from typing import Any

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import OperationFailure

from db.client import close_mongo_client, get_database, ping_database
from db.constants import (
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_SERVER_CONFIGS,
    COLLECTION_USER_FAME_TOTALS,
)
from db.schemas import (
    FAME_TRANSACTIONS_INDEXES,
    FAME_TRANSACTIONS_VALIDATOR,
    SERVER_CONFIGS_INDEXES,
    SERVER_CONFIGS_VALIDATOR,
    USER_FAME_TOTALS_INDEXES,
    USER_FAME_TOTALS_VALIDATOR,
)

logger = logging.getLogger("grouchibot.db.setup")

LEGACY_FAME_TRANSACTIONS_INDEXES: tuple[str, ...] = ("uniq_server_giver_receiver_date_standard",)


async def ensure_collection_schema(
    *,
    database: AsyncIOMotorDatabase,
    collection_name: str,
    validator: dict[str, Any],
) -> bool:
    """Creates a collection with a JSON Schema validator, or updates it if it exists.

    Returns True if the collection already existed before this call.
    """
    existing_collections = await database.list_collection_names()
    if collection_name not in existing_collections:
        logger.info("Creating collection '%s' with schema validation...", collection_name)
        await database.create_collection(collection_name, validator=validator)
        return False

    logger.info("Collection '%s' already exists. Updating schema validator...", collection_name)
    try:
        await database.command(
            {
                "collMod": collection_name,
                "validator": validator,
                "validationLevel": "moderate",
            }
        )
    except OperationFailure as err:
        logger.warning(
            "Could not modify validator for collection '%s' (insufficient permissions or unsupported): %s",
            collection_name,
            err,
        )
    return True


async def _drop_legacy_indexes(
    *,
    collection: Any,
    collection_name: str,
    legacy_index_names: tuple[str, ...],
) -> None:
    """Drops deprecated indexes if they exist on an existing collection."""
    try:
        existing_indexes = await collection.index_information()
    except OperationFailure as err:
        logger.warning("Could not inspect indexes for collection '%s': %s", collection_name, err)
        return

    if not isinstance(existing_indexes, Mapping):
        return

    for index_name in legacy_index_names:
        if index_name in existing_indexes:
            logger.info("Dropping legacy index '%s' from '%s'...", index_name, collection_name)
            try:
                await collection.drop_index(index_name)
            except OperationFailure as err:
                logger.warning(
                    "Could not drop legacy index '%s' from '%s': %s",
                    index_name,
                    collection_name,
                    err,
                )


async def init_db(database: AsyncIOMotorDatabase) -> dict[str, list[str]]:
    """Initializes schemas and indexes for all database collections.

    Returns a mapping of collection name to list of active index names.
    """
    logger.info("Initializing database collections and indexes for database '%s'...", database.name)

    collections = [
        (COLLECTION_USER_FAME_TOTALS, USER_FAME_TOTALS_VALIDATOR, USER_FAME_TOTALS_INDEXES, ()),
        (
            COLLECTION_FAME_TRANSACTIONS,
            FAME_TRANSACTIONS_VALIDATOR,
            FAME_TRANSACTIONS_INDEXES,
            LEGACY_FAME_TRANSACTIONS_INDEXES,
        ),
        (COLLECTION_SERVER_CONFIGS, SERVER_CONFIGS_VALIDATOR, SERVER_CONFIGS_INDEXES, ()),
    ]

    results: dict[str, list[str]] = {}
    for collection_name, validator, indexes, legacy_indexes in collections:
        already_existed = await ensure_collection_schema(
            database=database,
            collection_name=collection_name,
            validator=validator,
        )
        collection = database[collection_name]
        if already_existed and legacy_indexes:
            await _drop_legacy_indexes(
                collection=collection,
                collection_name=collection_name,
                legacy_index_names=legacy_indexes,
            )
        created_indexes = await collection.create_indexes(indexes)
        logger.info("Ensured indexes on '%s': %s", collection_name, created_indexes)
        results[collection_name] = created_indexes

    return results


async def cli_main() -> None:
    """CLI script to test MongoDB Atlas connection and initialize collections/indexes."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    load_dotenv()

    mongo_uri = os.getenv("MONGODB_URI")
    if not mongo_uri or mongo_uri == "your_mongodb_uri_here":
        print("\n❌ Error: MONGODB_URI is not set in your .env file.")
        print("Please add your MongoDB Atlas connection string to .env, for example:")
        print("MONGODB_URI=mongodb+srv://<username>:<password>@<cluster>.mongodb.net/?retryWrites=true&w=majority")
        print("MONGODB_DATABASE=grouchibot\n")
        sys.exit(1)

    print("Connecting to MongoDB Atlas...")
    try:
        db = get_database()
        await ping_database(db)
        print(f"Connected successfully to database: '{db.name}'")

        print("Configuring collections and compound indexes...")
        results = await init_db(db)

        print("\nSuccessfully initialized MongoDB Atlas collections and indexes:")
        for col, indexes in results.items():
            print(f"  • Collection: {col}")
            for idx in indexes:
                print(f"      - Index: {idx}")

        print("\nDatabase is ready!")
    except Exception as exc:
        print(f"\n❌ Database initialization failed: {exc}")
        sys.exit(1)
    finally:
        await close_mongo_client()


if __name__ == "__main__":
    asyncio.run(cli_main())
