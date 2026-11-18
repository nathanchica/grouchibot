from db.client import close_mongo_client, get_database, get_mongo_client, ping_database
from db.constants import (
    COLLECTION_FAME_TRANSACTIONS,
    COLLECTION_SERVER_CONFIGS,
    COLLECTION_USER_FAME_TOTALS,
    DEFAULT_DATABASE_NAME,
    DEFAULT_EMBED_COLOR,
    EMBED_COLOR_VALUES,
    EmbedColor,
    TransactionType,
)
from db.fame import (
    FameResult,
    UserFameProfile,
    drop_user_fame,
    get_user_fame_profile,
    modify_user_fame,
    raise_user_fame,
    set_user_fame_as_admin,
)
from db.models import FameTransaction, ServerConfig, UserFameTotal
from db.schemas import (
    FAME_TRANSACTIONS_INDEXES,
    FAME_TRANSACTIONS_VALIDATOR,
    SERVER_CONFIGS_INDEXES,
    SERVER_CONFIGS_VALIDATOR,
    USER_FAME_TOTALS_INDEXES,
    USER_FAME_TOTALS_VALIDATOR,
)
from db.server_config import (
    add_admin_role,
    get_server_config,
    remove_admin_role,
    set_admin_roles,
    set_embed_color,
)
from db.setup import init_db

__all__ = [
    "COLLECTION_FAME_TRANSACTIONS",
    "COLLECTION_SERVER_CONFIGS",
    "COLLECTION_USER_FAME_TOTALS",
    "DEFAULT_DATABASE_NAME",
    "DEFAULT_EMBED_COLOR",
    "EMBED_COLOR_VALUES",
    "FAME_TRANSACTIONS_INDEXES",
    "FAME_TRANSACTIONS_VALIDATOR",
    "SERVER_CONFIGS_INDEXES",
    "SERVER_CONFIGS_VALIDATOR",
    "USER_FAME_TOTALS_INDEXES",
    "USER_FAME_TOTALS_VALIDATOR",
    "EmbedColor",
    "FameResult",
    "FameTransaction",
    "ServerConfig",
    "TransactionType",
    "UserFameProfile",
    "UserFameTotal",
    "add_admin_role",
    "close_mongo_client",
    "drop_user_fame",
    "get_database",
    "get_mongo_client",
    "get_server_config",
    "get_user_fame_profile",
    "init_db",
    "modify_user_fame",
    "ping_database",
    "raise_user_fame",
    "remove_admin_role",
    "set_admin_roles",
    "set_embed_color",
    "set_user_fame_as_admin",
]
