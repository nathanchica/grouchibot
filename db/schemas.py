from typing import Any

import pymongo
from pymongo import IndexModel

from db.constants import EmbedColor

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
            "date",
            "giver_id",
            "receiver_id",
            "amount",
            "transaction_type",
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
            "date": {
                "bsonType": "string",
                "pattern": r"^\d{4}-\d{2}-\d{2}$",
                "description": "YYYY-MM-DD UTC date string for daily uniqueness",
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
    # Unique compound index: (server_id, giver_id, receiver_id, date) with filter { transaction_type: 'standard' }
    IndexModel(
        [
            ("server_id", pymongo.ASCENDING),
            ("giver_id", pymongo.ASCENDING),
            ("receiver_id", pymongo.ASCENDING),
            ("date", pymongo.ASCENDING),
        ],
        unique=True,
        partialFilterExpression={"transaction_type": "standard"},
        name="uniq_server_giver_receiver_date_standard",
    ),
    # Query optimizations for recent activity and user stats
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("timestamp", pymongo.DESCENDING)],
        name="idx_server_timestamp",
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
