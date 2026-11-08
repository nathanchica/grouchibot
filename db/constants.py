from typing import Final, Literal

COLLECTION_USER_FAME_TOTALS: Final[str] = "user_fame_totals"
COLLECTION_FAME_TRANSACTIONS: Final[str] = "fame_transactions"
DEFAULT_DATABASE_NAME: Final[str] = "grouchibot"

TransactionType = Literal["standard", "admin_override"]
