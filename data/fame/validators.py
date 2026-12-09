from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, TypeAdapter, model_validator

from data.common.validators import (
    BigInt,
    DataInputModel,
    NonEmptyStr,
    NormalizedEmoji,
    PositiveBigInt,
    PositiveTimedelta,
    SnowflakeId,
    SourceId,
    UniqueSnowflakes,
    UtcDatetime,
    str_enum_validator,
)
from data.fame.constants import (
    DEFAULT_FAME_BOARD_LOOKBACK,
    DEFAULT_FAME_BOARD_PAGE_SIZE,
    MENTION_COMMAND_FAME_SOURCES,
    FameSource,
    FameTransactionType,
)

FameSourceField = Annotated[FameSource, str_enum_validator(FameSource)]
FameTransactionTypeField = Annotated[FameTransactionType, str_enum_validator(FameTransactionType)]

_SNOWFLAKE_ADAPTER = TypeAdapter(SnowflakeId)


def build_mention_idempotency_key(*, message_id: int | str) -> str:
    """Returns the action-independent idempotency key shared by mention commands for a message."""
    normalized_message_id = _SNOWFLAKE_ADAPTER.validate_python(message_id)
    return f"mention_command:{normalized_message_id}"


def _resolve_idempotency_key(
    *,
    source: FameSource,
    source_id: str | None,
    idempotency_key: str | None,
) -> str | None:
    if idempotency_key is None and source_id is not None and source in MENTION_COMMAND_FAME_SOURCES:
        return f"mention_command:{source_id}"
    return idempotency_key


def _coerce_fame_by_user_map(value: object) -> dict[int, object]:
    if not isinstance(value, Mapping):
        raise ValueError("fame_by_user_id must be a mapping of user_id to total_fame")
    normalized: dict[int, object] = {}
    for raw_uid, raw_total in value.items():
        uid = _SNOWFLAKE_ADAPTER.validate_python(raw_uid)
        if uid in normalized:
            raise ValueError(f"Duplicate target user_id {uid} in fame_by_user_id")
        normalized[uid] = raw_total
    if not normalized:
        raise ValueError("fame_by_user_id must contain at least one target user")
    return normalized


FameByUserMap = Annotated[dict[int, BigInt], BeforeValidator(_coerce_fame_by_user_map)]


class GetUserFameTotalInput(DataInputModel):
    """Validated input parameters for fetching a single user's fame total."""

    server_id: SnowflakeId
    user_id: SnowflakeId


class GetUserFameTotalsInput(DataInputModel):
    """Validated input parameters for fetching a paginated fame leaderboard."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    page: BigInt = 0
    page_size: PositiveBigInt = DEFAULT_FAME_BOARD_PAGE_SIZE
    lookback: PositiveTimedelta = DEFAULT_FAME_BOARD_LOOKBACK


class HasFameTransactionInput(DataInputModel):
    """Validated input parameters for checking idempotency key existence."""

    server_id: SnowflakeId
    idempotency_key: NonEmptyStr


class GetFameMessageInput(DataInputModel):
    """Validated input parameters for fetching a tracked fame message."""

    message_id: SnowflakeId


class AdjustUsersFameInput(DataInputModel):
    """Validated input parameters for incrementing or decrementing users' fame totals."""

    server_id: SnowflakeId
    giver_id: SnowflakeId
    receiver_ids: Annotated[UniqueSnowflakes, Field(min_length=1)]
    amount: PositiveBigInt
    sign: Literal[1, -1]
    source: FameSourceField
    curr_time: UtcDatetime
    source_id: SourceId | None = None
    idempotency_key: NonEmptyStr | None = None

    @model_validator(mode="after")
    def _validate_no_self_fame(self) -> "AdjustUsersFameInput":
        if self.giver_id in self.receiver_ids:
            raise ValueError("giver_id cannot be included in receiver_ids")
        return self

    @property
    def delta(self) -> int:
        """Signed per-receiver fame delta."""
        return self.sign * self.amount

    @property
    def resolved_idempotency_key(self) -> str | None:
        """Explicit idempotency key or derived mention-command key when applicable."""
        return _resolve_idempotency_key(
            source=self.source,
            source_id=self.source_id,
            idempotency_key=self.idempotency_key,
        )


class SetUsersFameInput(DataInputModel):
    """Validated input parameters for overwriting users' fame totals."""

    server_id: SnowflakeId
    giver_id: SnowflakeId
    fame_by_user_id: FameByUserMap
    source: FameSourceField
    curr_time: UtcDatetime
    transaction_type: FameTransactionTypeField = FameTransactionType.ADMIN_OVERRIDE
    source_id: SourceId | None = None
    idempotency_key: NonEmptyStr | None = None

    @model_validator(mode="after")
    def _validate_standard_no_self_fame(self) -> "SetUsersFameInput":
        if self.transaction_type == FameTransactionType.STANDARD and self.giver_id in self.fame_by_user_id:
            raise ValueError("giver_id cannot be included in fame_by_user_id for standard transactions")
        return self

    @property
    def resolved_idempotency_key(self) -> str | None:
        """Explicit idempotency key or derived mention-command key when applicable."""
        return _resolve_idempotency_key(
            source=self.source,
            source_id=self.source_id,
            idempotency_key=self.idempotency_key,
        )


class CreateFameMessageInput(DataInputModel):
    """Validated input parameters for persisting a tracked fame message."""

    message_id: SnowflakeId
    server_id: SnowflakeId
    channel_id: SnowflakeId
    actor_id: SnowflakeId
    target_ids: Annotated[UniqueSnowflakes, Field(min_length=1)]
    reaction_emoji: NormalizedEmoji
    emoji_display: NonEmptyStr
    curr_time: UtcDatetime
    reply_message_id: SnowflakeId | None = None

    @model_validator(mode="after")
    def _validate_has_non_actor_target(self) -> "CreateFameMessageInput":
        if not any(target_id != self.actor_id for target_id in self.target_ids):
            raise ValueError("target_ids must contain at least one target other than actor_id")
        return self


class RecordFameMessageReactionInput(DataInputModel):
    """Validated input parameters for recording a join-in reaction on a tracked fame message."""

    message_id: SnowflakeId
    server_id: SnowflakeId
    giver_id: SnowflakeId
    curr_time: UtcDatetime
