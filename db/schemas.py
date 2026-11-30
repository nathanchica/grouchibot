from typing import Any

import pymongo
from pymongo import IndexModel

from db.constants import EmbedColor, FameSource

USER_FAME_TOTALS_VALIDATOR: dict[str, Any] = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": ["server_id", "user_id", "total_fame", "last_famed_at"],
        "properties": {
            "server_id": {
                "bsonType": "string",
                "description": "Discord guild/server ID (string)",
            },
            "user_id": {
                "bsonType": "string",
                "description": "Discord user ID (string)",
            },
            "total_fame": {
                "bsonType": ["int", "long"],
                "description": "Net running total of fame points (integer)",
            },
            "last_famed_at": {
                "bsonType": "date",
                "description": "Timestamp of most recent fame update (ISODate)",
            },
        },
    }
}

FAME_TRANSACTIONS_VALIDATOR: dict[str, Any] = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": [
            "server_id",
            "timestamp",
            "giver_id",
            "receiver_id",
            "amount",
            "transaction_type",
            "source",
        ],
        "properties": {
            "server_id": {
                "bsonType": "string",
                "description": "Discord guild/server ID (string)",
            },
            "timestamp": {
                "bsonType": "date",
                "description": "Timestamp of transaction (ISODate)",
            },
            "giver_id": {
                "bsonType": "string",
                "description": "Discord user ID initiating the action (string)",
            },
            "receiver_id": {
                "bsonType": "string",
                "description": "Target discord user ID (string)",
            },
            "amount": {
                "bsonType": ["int", "long"],
                "description": "Fame amount delta (+1, -1, or override delta)",
            },
            "transaction_type": {
                "enum": ["standard", "admin_override"],
                "description": "Transaction type ('standard' or 'admin_override')",
            },
            "source": {
                "bsonType": "string",
                "enum": [source.value for source in FameSource],
                "description": "Specific trigger source for the fame transaction",
            },
            "source_id": {
                "bsonType": ["string", "null"],
                "description": "Optional identifier for the source instance (e.g. Discord message ID)",
            },
        },
    }
}

SERVER_CONFIGS_VALIDATOR: dict[str, Any] = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": ["server_id", "embed_color", "admin_role_ids"],
        "properties": {
            "server_id": {
                "bsonType": "string",
                "description": "Discord guild/server ID (string)",
            },
            "embed_color": {
                "bsonType": "string",
                "enum": [color.value for color in EmbedColor],
                "description": "Preset embed color name for the server",
            },
            "admin_role_ids": {
                "bsonType": "array",
                "uniqueItems": True,
                "items": {
                    "bsonType": "string",
                },
                "description": "List of Discord role ID strings granted admin permissions",
            },
            "fame_emoji_id": {
                "bsonType": ["string", "null"],
                "description": "Optional custom emoji ID or Unicode emoji used to raise fame via reaction",
            },
            "defame_emoji_id": {
                "bsonType": ["string", "null"],
                "description": "Optional custom emoji ID or Unicode emoji used to drop fame via reaction",
            },
        },
    }
}

USER_FAME_TOTALS_INDEXES: list[IndexModel] = [
    # Unique compound index: (server_id, user_id)
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("user_id", pymongo.ASCENDING)],
        unique=True,
        name="uniq_server_user",
    ),
    # Leaderboard ranking query optimization
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("total_fame", pymongo.DESCENDING)],
        name="idx_server_total_fame",
    ),
]

FAME_TRANSACTIONS_INDEXES: list[IndexModel] = [
    # Unique compound index per source instance (e.g. 1 button click or reaction per user per message)
    IndexModel(
        [
            ("server_id", pymongo.ASCENDING),
            ("source", pymongo.ASCENDING),
            ("source_id", pymongo.ASCENDING),
            ("giver_id", pymongo.ASCENDING),
        ],
        unique=True,
        partialFilterExpression={"source_id": {"$type": "string"}},
        name="uniq_server_source_source_id_giver",
    ),
    # Query optimizations for time-windowed fame board stats and user activity
    IndexModel(
        [
            ("server_id", pymongo.ASCENDING),
            ("transaction_type", pymongo.ASCENDING),
            ("timestamp", pymongo.DESCENDING),
        ],
        name="idx_server_type_timestamp",
    ),
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("receiver_id", pymongo.ASCENDING), ("timestamp", pymongo.DESCENDING)],
        name="idx_server_receiver_timestamp",
    ),
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("giver_id", pymongo.ASCENDING), ("timestamp", pymongo.DESCENDING)],
        name="idx_server_giver_timestamp",
    ),
]

SERVER_CONFIGS_INDEXES: list[IndexModel] = [
    # Unique index: one configuration document per server
    IndexModel(
        [("server_id", pymongo.ASCENDING)],
        unique=True,
        name="uniq_server_id",
    ),
]
