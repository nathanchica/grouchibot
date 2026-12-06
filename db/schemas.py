from typing import Any

import pymongo
from pymongo import IndexModel

from db.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_ALIAS_PATTERN,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    PARTY_NAME_MAX_LENGTH,
    EmbedColor,
    FameSource,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)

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
            "idempotency_key": {
                "bsonType": ["string", "null"],
                "description": (
                    "Optional action-independent idempotency key (e.g. shared across fame/defame mention edits)"
                ),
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
            "blocked_role_ids": {
                "bsonType": "array",
                "uniqueItems": True,
                "items": {
                    "bsonType": "string",
                },
                "description": "Optional list of Discord role ID strings blocked from interacting with the bot",
            },
            "party_divider_role_id": {
                "bsonType": ["string", "null"],
                "description": "Optional Discord role ID under which newly created party roles are positioned",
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
    # Unique compound index per source instance and receiver (e.g. 1 button click or reaction per receiver)
    IndexModel(
        [
            ("server_id", pymongo.ASCENDING),
            ("source", pymongo.ASCENDING),
            ("source_id", pymongo.ASCENDING),
            ("giver_id", pymongo.ASCENDING),
            ("receiver_id", pymongo.ASCENDING),
        ],
        unique=True,
        partialFilterExpression={"source_id": {"$type": "string"}},
        name="uniq_server_source_source_id_giver_receiver",
    ),
    # Action-independent unique index per idempotency_key (e.g. prevents fame -> defame edit on same mention message)
    IndexModel(
        [
            ("server_id", pymongo.ASCENDING),
            ("idempotency_key", pymongo.ASCENDING),
            ("giver_id", pymongo.ASCENDING),
            ("receiver_id", pymongo.ASCENDING),
        ],
        unique=True,
        partialFilterExpression={"idempotency_key": {"$type": "string"}},
        name="uniq_server_idempotency_key_giver_receiver",
    ),
    # Query optimizations for time-windowed fame board stats and user activity
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("timestamp", pymongo.DESCENDING)],
        name="idx_server_timestamp",
    ),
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

USER_TIMEOUTS_VALIDATOR: dict[str, Any] = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": ["server_id", "user_id", "moderator_id", "created_at", "expires_at"],
        "properties": {
            "server_id": {
                "bsonType": "string",
                "description": "Discord guild/server ID (string)",
            },
            "user_id": {
                "bsonType": "string",
                "description": "Timed-out Discord user ID (string)",
            },
            "moderator_id": {
                "bsonType": "string",
                "description": "Discord admin/moderator user ID who issued the timeout (string)",
            },
            "created_at": {
                "bsonType": "date",
                "description": "Timestamp when the timeout was created or overwritten (ISODate)",
            },
            "expires_at": {
                "bsonType": "date",
                "description": "Timestamp when the timeout ends (ISODate)",
            },
        },
    }
}

USER_TIMEOUTS_INDEXES: list[IndexModel] = [
    # Unique compound index: at most one active timeout document per user per server
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("user_id", pymongo.ASCENDING)],
        unique=True,
        name="uniq_server_user",
    ),
    # Query optimization for listing active server timeouts sorted by soonest expiration
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("expires_at", pymongo.ASCENDING)],
        name="idx_server_expires",
    ),
    # Background TTL cleanup once expires_at passes (runtime checks still filter expires_at > now)
    IndexModel(
        [("expires_at", pymongo.ASCENDING)],
        expireAfterSeconds=0,
        name="ttl_expires_at",
    ),
]

FAME_CARDS_VALIDATOR: dict[str, Any] = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": [
            "card_id",
            "server_id",
            "actor_id",
            "target_ids",
            "action",
            "created_at",
            "expires_at",
        ],
        "properties": {
            "card_id": {
                "bsonType": "string",
                "description": "Opaque 32-character UUID hex identifier for the fame card",
            },
            "server_id": {
                "bsonType": "string",
                "description": "Discord guild/server ID (string)",
            },
            "actor_id": {
                "bsonType": "string",
                "description": "Discord user ID who triggered the card (string)",
            },
            "target_ids": {
                "bsonType": "array",
                "minItems": 1,
                "uniqueItems": True,
                "items": {
                    "bsonType": "string",
                },
                "description": "Deduplicated list of eligible target Discord user IDs on the card",
            },
            "action": {
                "bsonType": "string",
                "enum": ["raise"],
                "description": "Fame button action type ('raise')",
            },
            "created_at": {
                "bsonType": "date",
                "description": "Timestamp when the card was created (ISODate)",
            },
            "expires_at": {
                "bsonType": "date",
                "description": "Timestamp when the card button expires (ISODate)",
            },
        },
    }
}

FAME_CARDS_INDEXES: list[IndexModel] = [
    # Unique index: lookup persisted card metadata by UUID card_id
    IndexModel(
        [("card_id", pymongo.ASCENDING)],
        unique=True,
        name="uniq_card_id",
    ),
    # Background TTL cleanup once expires_at passes (runtime checks still filter expires_at > now)
    IndexModel(
        [("expires_at", pymongo.ASCENDING)],
        expireAfterSeconds=0,
        name="ttl_expires_at",
    ),
]

PARTIES_VALIDATOR: dict[str, Any] = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": [
            "server_id",
            "name",
            "alias",
            "category",
            "access",
            "leader_ids",
            "members",
            "created_by",
            "created_at",
            "updated_at",
        ],
        "properties": {
            "server_id": {
                "bsonType": "string",
                "description": "Discord guild/server ID (string)",
            },
            "name": {
                "bsonType": "string",
                "minLength": 1,
                "maxLength": PARTY_NAME_MAX_LENGTH,
                "description": "Party display name (1-50 characters, single-line)",
            },
            "alias": {
                "bsonType": "string",
                "minLength": 1,
                "maxLength": PARTY_ALIAS_MAX_LENGTH,
                "pattern": PARTY_ALIAS_PATTERN,
                "description": "Unique lowercase short party identifier (1-8 chars, [a-z0-9_-])",
            },
            "category": {
                "bsonType": "string",
                "enum": [category.value for category in PartyCategory],
                "description": "Party category",
            },
            "access": {
                "bsonType": "string",
                "enum": [access.value for access in PartyAccess],
                "description": "Party join access mode ('public' or 'private')",
            },
            "description": {
                "bsonType": ["string", "null"],
                "maxLength": PARTY_DESCRIPTION_MAX_LENGTH,
                "description": "Optional single-line party description (max 50 characters)",
            },
            "role_id": {
                "bsonType": ["string", "null"],
                "description": "Optional Discord role ID managed for this party",
            },
            "leader_ids": {
                "bsonType": "array",
                "maxItems": PARTY_MAX_LEADERS,
                "uniqueItems": True,
                "items": {
                    "bsonType": "string",
                },
                "description": f"Deduplicated list of party leader Discord user IDs (max {PARTY_MAX_LEADERS})",
            },
            "members": {
                "bsonType": "array",
                "maxItems": PARTY_MAX_MEMBERS,
                "items": {
                    "bsonType": "object",
                    "required": ["user_id", "membership_type", "joined_at"],
                    "properties": {
                        "user_id": {
                            "bsonType": "string",
                            "description": "Discord user ID of party member (string)",
                        },
                        "membership_type": {
                            "bsonType": "string",
                            "enum": [membership_type.value for membership_type in PartyMembershipType],
                            "description": "Member duration type ('permanent' or 'temporary')",
                        },
                        "bio": {
                            "bsonType": ["string", "null"],
                            "maxLength": PARTY_BIO_MAX_LENGTH,
                            "description": "Optional single-line member bio/note (max 50 characters)",
                        },
                        "joined_at": {
                            "bsonType": "date",
                            "description": "Timestamp when the member joined (ISODate)",
                        },
                        "expires_at": {
                            "bsonType": ["date", "null"],
                            "description": "Expiration timestamp for temporary members (ISODate or null)",
                        },
                    },
                },
                "description": f"Ordered list of party members by join order (max {PARTY_MAX_MEMBERS})",
            },
            "created_by": {
                "bsonType": "string",
                "description": "Discord user ID of original party creator (string)",
            },
            "created_at": {
                "bsonType": "date",
                "description": "Timestamp when the party was created (ISODate)",
            },
            "updated_at": {
                "bsonType": "date",
                "description": "Timestamp when the party was last updated (ISODate)",
            },
        },
    }
}

PARTIES_INDEXES: list[IndexModel] = [
    # Unique compound index: per-server alias uniqueness, lookups, prefix autocomplete, and alphabetical pagination
    IndexModel(
        [("server_id", pymongo.ASCENDING), ("alias", pymongo.ASCENDING)],
        unique=True,
        name="uniq_server_alias",
    ),
    # Partial index on temporary member expiration dates for the 60s background sweep
    IndexModel(
        [("members.expires_at", pymongo.ASCENDING)],
        partialFilterExpression={"members.expires_at": {"$type": "date"}},
        name="idx_member_expires_at",
    ),
]
