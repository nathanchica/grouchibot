import asyncio
import logging
import sys
from typing import Any

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import OperationFailure

from db.client import close_mongo_client, get_database, is_configured_mongo_uri, ping_database
from db.constants import (
    COLLECTION_FAME_CARDS,
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_PARTIES,
    COLLECTION_SERVER_CONFIGS,
    COLLECTION_USER_FAME_TOTALS,
    COLLECTION_USER_TIMEOUTS,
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

logger = logging.getLogger("grouchibot.db.setup")


async def ensure_collection_schema(
    *,
    database: AsyncIOMotorDatabase,
    collection_name: str,
    validator: dict[str, Any],
) -> None:
    """Creates a collection with a JSON Schema validator, or updates it if it exists."""
    existing_collections = await database.list_collection_names()
    if collection_name not in existing_collections:
        logger.info("Creating collection '%s' with schema validation...", collection_name)
        await database.create_collection(collection_name, validator=validator)
    else:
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


async def init_db(database: AsyncIOMotorDatabase) -> dict[str, list[str]]:
    """Initializes schemas and indexes for all database collections.

    Returns a mapping of collection name to list of active index names.
    """
    logger.info("Initializing database collections and indexes for database '%s'...", database.name)

    collections = [
        (COLLECTION_USER_FAME_TOTALS, USER_FAME_TOTALS_VALIDATOR, USER_FAME_TOTALS_INDEXES),
        (COLLECTION_FAME_TRANSACTIONS, FAME_TRANSACTIONS_VALIDATOR, FAME_TRANSACTIONS_INDEXES),
        (COLLECTION_FAME_CARDS, FAME_CARDS_VALIDATOR, FAME_CARDS_INDEXES),
        (COLLECTION_SERVER_CONFIGS, SERVER_CONFIGS_VALIDATOR, SERVER_CONFIGS_INDEXES),
        (COLLECTION_USER_TIMEOUTS, USER_TIMEOUTS_VALIDATOR, USER_TIMEOUTS_INDEXES),
        (COLLECTION_PARTIES, PARTIES_VALIDATOR, PARTIES_INDEXES),
    ]

    results: dict[str, list[str]] = {}
    for collection_name, validator, indexes in collections:
        await ensure_collection_schema(
            database=database,
            collection_name=collection_name,
            validator=validator,
        )
        collection = database[collection_name]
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

    if not is_configured_mongo_uri():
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
