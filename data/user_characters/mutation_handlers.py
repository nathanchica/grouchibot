from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from data.common.errors import (
    DuplicateRecordError,
    UserCharacterAlreadyRegisteredError,
    UserCharacterCapacityError,
    is_unique_violation,
)
from data.common.retry import run_transaction
from data.common.types import SnowflakeInput
from data.user_characters import executors
from data.user_characters.cache import invalidate_user_characters_cache
from data.user_characters.constants import USER_MAX_CHARACTERS
from data.user_characters.models import UserCharacter
from data.user_characters.validators import CreateUserCharacterInput, DeleteUserCharacterInput


async def handle_create_user_character(
    *,
    user_id: SnowflakeInput,
    name: str,
    curr_time: datetime,
) -> UserCharacter:
    """Validates inputs, enforces global uniqueness and capacity, inserts the character, and invalidates cache."""
    params = CreateUserCharacterInput(
        user_id=user_id,
        name=name,
        curr_time=curr_time,
    )

    async def _write(session: AsyncSession) -> UserCharacter:
        await executors.lock_user_characters_for_update(session=session, user_id=params.user_id)
        existing_by_name = await executors.select_user_character_by_normalized_name(
            session=session,
            normalized_name=params.normalized_name,
        )
        if existing_by_name is not None:
            if existing_by_name.user_id == params.user_id:
                raise DuplicateRecordError(
                    f"Character '{params.name}' already exists for user '{params.user_id}'",
                )
            raise UserCharacterAlreadyRegisteredError(
                name=params.name,
                owner_user_id=existing_by_name.user_id,
            )

        existing = await executors.select_user_characters(session=session, user_id=params.user_id)
        if any(char.normalized_name == params.normalized_name for char in existing):
            raise DuplicateRecordError(
                f"Character '{params.name}' already exists for user '{params.user_id}'",
            )
        if len(existing) >= USER_MAX_CHARACTERS:
            raise UserCharacterCapacityError(
                max_characters=USER_MAX_CHARACTERS,
                current_count=len(existing),
                requested_count=1,
            )
        try:
            return await executors.insert_user_character_row(
                session=session,
                user_id=params.user_id,
                name=params.name,
                normalized_name=params.normalized_name,
                curr_time=params.curr_time,
            )
        except IntegrityError as err:
            if is_unique_violation(
                exc=err,
                constraint_name="uq_user_characters_normalized_name",
            ) or is_unique_violation(exc=err):
                raise UserCharacterAlreadyRegisteredError(
                    name=params.name,
                    owner_user_id=None,
                ) from err
            raise

    try:
        return await run_transaction(_write, idempotent=False)
    finally:
        invalidate_user_characters_cache(user_id=params.user_id)


async def handle_delete_user_character(
    *,
    user_id: SnowflakeInput,
    name: str,
) -> UserCharacter | None:
    """Validates inputs, deletes a user's character by normalized name, and invalidates cache."""
    params = DeleteUserCharacterInput(user_id=user_id, name=name)

    async def _write(session: AsyncSession) -> UserCharacter | None:
        return await executors.delete_user_character_row(
            session=session,
            user_id=params.user_id,
            normalized_name=params.normalized_name,
        )

    try:
        return await run_transaction(_write, idempotent=False)
    finally:
        invalidate_user_characters_cache(user_id=params.user_id)
