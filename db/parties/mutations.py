from datetime import datetime

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_PARTIES, PartyAccess, PartyCategory, PartyMembershipType
from db.errors import DuplicateRecordError, is_duplicate_key_error
from db.models import Party, PartyMember
from db.parties.common import (
    CasContext,
    CasPlan,
    filter_active_leader_ids,
    normalize_party_object_id,
    resolve_now,
    run_party_cas,
)
from db.parties.types import UNSET, UnsetType
from db.validators import (
    normalize_discord_id,
    normalize_optional_discord_id,
    validate_party_access,
    validate_party_alias,
    validate_party_category,
    validate_party_description,
    validate_party_name,
)


async def create_party(
    *,
    db: AsyncIOMotorDatabase,
    server_id: str,
    name: str,
    alias: str,
    category: PartyCategory | str,
    creator_id: str,
    access: PartyAccess | str = PartyAccess.PUBLIC,
    description: str | None = None,
    creator_bio: str | None = None,
    role_id: str | None = None,
    now: datetime | None = None,
) -> Party:
    """Creates a new server party with `creator_id` as its initial leader and permanent member.

    Raises `DuplicateRecordError` if `(server_id, alias)` already exists.
    """
    current_now = resolve_now(now=now)
    creator = PartyMember(
        user_id=creator_id,
        membership_type=PartyMembershipType.PERMANENT,
        bio=creator_bio,
        joined_at=current_now,
        expires_at=None,
    )
    party = Party(
        server_id=server_id,
        name=name,
        alias=alias,
        category=category,
        access=access,
        description=description,
        role_id=role_id,
        leader_ids=[creator.user_id],
        members=[creator],
        created_by=creator.user_id,
        created_at=current_now,
        updated_at=current_now,
    )
    try:
        result = await db[COLLECTION_PARTIES].insert_one(party.to_dict(include_id=False))
    except DuplicateKeyError as err:
        if is_duplicate_key_error(exc=err):
            raise DuplicateRecordError(
                f"Party alias '{party.alias}' already exists in server '{party.server_id}'"
            ) from err
        raise
    return party.model_copy(update={"id": result.inserted_id})


async def update_party(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
    name: str | UnsetType = UNSET,
    alias: str | UnsetType = UNSET,
    category: PartyCategory | str | UnsetType = UNSET,
    access: PartyAccess | str | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    role_id: str | UnsetType | None = UNSET,
    now: datetime | None = None,
) -> Party | None:
    """Atomically updates editable party metadata while deleting expired members.

    Raises `DuplicateRecordError` if renaming `alias` collides with another party in the server.
    """
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")

    validated_name = validate_party_name(name) if not isinstance(name, UnsetType) else UNSET
    validated_alias = validate_party_alias(alias) if not isinstance(alias, UnsetType) else UNSET
    validated_category = validate_party_category(category) if not isinstance(category, UnsetType) else UNSET
    validated_access = validate_party_access(access) if not isinstance(access, UnsetType) else UNSET
    validated_description = UNSET if isinstance(description, UnsetType) else validate_party_description(description)
    validated_role_id = (
        UNSET if isinstance(role_id, UnsetType) else normalize_optional_discord_id(role_id, field_name="role_id")
    )
    has_metadata_args = any(
        not isinstance(val, UnsetType)
        for val in (
            validated_name,
            validated_alias,
            validated_category,
            validated_access,
            validated_description,
            validated_role_id,
        )
    )

    def _transform(ctx: CasContext) -> CasPlan[Party]:
        if not has_metadata_args and ctx.expired_count == 0:
            return CasPlan(set_fields=None, build_result=lambda p: p)

        next_name = ctx.party.name if isinstance(validated_name, UnsetType) else validated_name
        next_alias = ctx.party.alias if isinstance(validated_alias, UnsetType) else validated_alias
        next_category = ctx.party.category if isinstance(validated_category, UnsetType) else validated_category
        next_access = ctx.party.access if isinstance(validated_access, UnsetType) else validated_access
        next_description = (
            ctx.party.description if isinstance(validated_description, UnsetType) else validated_description
        )
        next_role_id = ctx.party.role_id if isinstance(validated_role_id, UnsetType) else validated_role_id
        next_leader_ids = filter_active_leader_ids(
            leader_ids=ctx.party.leader_ids,
            active_members=ctx.active_members,
        )
        return CasPlan(
            set_fields={
                "name": next_name,
                "alias": next_alias,
                "category": next_category.value,
                "access": next_access.value,
                "description": next_description,
                "role_id": next_role_id,
                "members": [member.to_dict() for member in ctx.active_members],
                "leader_ids": next_leader_ids,
                "updated_at": ctx.now,
            },
            build_result=lambda updated: updated,
        )

    try:
        return await run_party_cas(
            db=db,
            lookup_filter={"_id": party_oid, "server_id": server_id_str},
            transform=_transform,
            now=now,
        )
    except DuplicateKeyError as err:
        if is_duplicate_key_error(exc=err):
            target_alias = "" if isinstance(validated_alias, UnsetType) else validated_alias
            raise DuplicateRecordError(
                f"Party alias '{target_alias}' already exists in server '{server_id_str}'"
            ) from err
        raise


async def delete_party(
    *,
    db: AsyncIOMotorDatabase,
    party_id: ObjectId | str,
    server_id: str,
) -> Party | None:
    """Deletes a party document by `(party_id, server_id)` and returns it, or None if missing."""
    party_oid = normalize_party_object_id(party_id)
    server_id_str = normalize_discord_id(server_id, field_name="server_id")
    doc = await db[COLLECTION_PARTIES].find_one_and_delete(
        {
            "_id": party_oid,
            "server_id": server_id_str,
        }
    )
    if doc is None:
        return None
    return Party.from_dict(doc)
