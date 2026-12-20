from typing import Self

from pydantic import model_validator

from data.common.validators import DataInputModel, SnowflakeId, UtcDatetime


class GetUserTimeoutInput(DataInputModel):
    """Validated input parameters for fetching a single user's timeout."""

    server_id: SnowflakeId
    user_id: SnowflakeId
    curr_time: UtcDatetime
    include_expired: bool = False
    use_cache: bool = True


class GetUserTimeoutsInput(DataInputModel):
    """Validated input parameters for listing server user timeouts."""

    server_id: SnowflakeId
    curr_time: UtcDatetime
    include_expired: bool = False
    use_cache: bool = True


class UpdateUserTimeoutInput(DataInputModel):
    """Validated input parameters for creating or overwriting a user timeout."""

    server_id: SnowflakeId
    user_id: SnowflakeId
    moderator_id: SnowflakeId
    expires_at: UtcDatetime
    curr_time: UtcDatetime

    @model_validator(mode="after")
    def _validate_timeout_rules(self) -> Self:
        if self.user_id == self.moderator_id:
            raise ValueError("user_id and moderator_id must be different")
        if self.expires_at <= self.curr_time:
            raise ValueError("expires_at must be in the future")
        return self


class DeleteUserTimeoutInput(DataInputModel):
    """Validated input parameters for deleting a user's timeout."""

    server_id: SnowflakeId
    user_id: SnowflakeId
    curr_time: UtcDatetime
    include_expired: bool = False
