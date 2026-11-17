import asyncio
import logging
import os
import sys
from typing import Any

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import OperationFailure

from db.client import close_mongo_client, get_database, ping_database
from db.constants import COLLECTION_FAME_TRANSACTIONS, COLLECTION_USER_FAME_TOTALS
from db.schemas import (
    FAME_TRANSACTIONS_INDEXES,
    FAME_TRANSACTIONS_VALIDATOR,
    USER_FAME_TOTALS_INDEXES,
    USER_FAME_TOTALS_VALIDATOR,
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
    """Initializes schemas and compound indexes for both fame collections.

    Returns a mapping of collection name to list of active index names.
    """
    logger.info("Initializing database collections and indexes for database '%s'...", database.name)

    # 1. Setup user_fame_totals collection & indexes
    await ensure_collection_schema(
        database=database,
        collection_name=COLLECTION_USER_FAME_TOTALS,
        validator=USER_FAME_TOTALS_VALIDATOR,
    )
    user_totals_col = database[COLLECTION_USER_FAME_TOTALS]
    created_user_indexes = await user_totals_col.create_indexes(USER_FAME_TOTALS_INDEXES)
    logger.info(
        "Ensured indexes on '%s': %s",
        COLLECTION_USER_FAME_TOTALS,
        created_user_indexes,
    )

    # 2. Setup fame_transactions collection & indexes
    await ensure_collection_schema(
        database=database,
        collection_name=COLLECTION_FAME_TRANSACTIONS,
        validator=FAME_TRANSACTIONS_VALIDATOR,
    )
    transactions_col = database[COLLECTION_FAME_TRANSACTIONS]
    created_tx_indexes = await transactions_col.create_indexes(FAME_TRANSACTIONS_INDEXES)
    logger.info(
        "Ensured indexes on '%s': %s",
        COLLECTION_FAME_TRANSACTIONS,
        created_tx_indexes,
    )

    return {
        COLLECTION_USER_FAME_TOTALS: created_user_indexes,
        COLLECTION_FAME_TRANSACTIONS: created_tx_indexes,
    }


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
