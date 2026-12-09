from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from data.config.constants import DEFAULT_EMBED_COLOR, EmbedColor, ServerConfigRoleType
from data.config.models import ServerConfig, ServerConfigRole
from data.party.constants import PartyAccess, PartyCategory, PartyMembershipType
from data.party.models import Party, PartyLeader, PartyMember
from data.timeout.models import UserTimeout

_DEFAULT_CREATED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def make_server_config(
    *,
    server_id: int = 111,
    embed_color: EmbedColor = DEFAULT_EMBED_COLOR,
    admin_role_ids: tuple[int, ...] | list[int] = (),
    blocked_role_ids: tuple[int, ...] | list[int] = (),
    party_divider_role_id: int | None = None,
    fame_emoji_id: str | None = None,
    defame_emoji_id: str | None = None,
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> ServerConfig:
    """Builds an in-memory `ServerConfig` ORM model with explicit defaults and roles."""
    roles = [
        ServerConfigRole(
            server_id=server_id,
            role_id=role_id,
            role_type=ServerConfigRoleType.ADMIN,
            sort_order=idx,
            created_at=created_at,
        )
        for idx, role_id in enumerate(admin_role_ids)
    ] + [
        ServerConfigRole(
            server_id=server_id,
            role_id=role_id,
            role_type=ServerConfigRoleType.BLOCKED,
            sort_order=len(admin_role_ids) + idx,
            created_at=created_at,
        )
        for idx, role_id in enumerate(blocked_role_ids)
    ]
    return ServerConfig(
        server_id=server_id,
        embed_color=embed_color,
        party_divider_role_id=party_divider_role_id,
        fame_emoji_id=fame_emoji_id,
        defame_emoji_id=defame_emoji_id,
        roles=roles,
        created_at=created_at,
        updated_at=updated_at,
    )


def make_user_timeout(
    *,
    server_id: int = 111,
    user_id: int = 222,
    moderator_id: int = 333,
    created_at: datetime = _DEFAULT_CREATED_AT,
    expires_at: datetime | None = None,
) -> UserTimeout:
    """Builds an in-memory `UserTimeout` ORM model."""
    resolved_expires_at = created_at + timedelta(hours=1) if expires_at is None else expires_at
    return UserTimeout(
        server_id=server_id,
        user_id=user_id,
        moderator_id=moderator_id,
        created_at=created_at,
        expires_at=resolved_expires_at,
    )


def make_party_member(
    *,
    party_id: UUID | None = None,
    user_id: int = 222,
    membership_type: PartyMembershipType = PartyMembershipType.PERMANENT,
    bio: str | None = None,
    joined_at: datetime = _DEFAULT_CREATED_AT,
    expires_at: datetime | None = None,
) -> PartyMember:
    """Builds an in-memory `PartyMember` ORM model."""
    resolved_party_id = uuid4() if party_id is None else party_id
    return PartyMember(
        party_id=resolved_party_id,
        user_id=user_id,
        membership_type=membership_type,
        bio=bio,
        joined_at=joined_at,
        expires_at=expires_at,
    )


def make_party(
    *,
    id: UUID | None = None,
    server_id: int = 111,
    name: str = "Test Party",
    alias: str = "tp",
    category: PartyCategory = PartyCategory.TRAINING,
    access: PartyAccess = PartyAccess.PUBLIC,
    description: str | None = None,
    role_id: int | None = None,
    created_by: int = 100,
    leader_ids: tuple[int, ...] | list[int] = (),
    members: tuple[PartyMember, ...] | list[PartyMember] = (),
    created_at: datetime = _DEFAULT_CREATED_AT,
    updated_at: datetime = _DEFAULT_CREATED_AT,
) -> Party:
    """Builds an in-memory `Party` ORM model with explicit leaders and members."""
    party_id = uuid4() if id is None else id
    leaders = [
        PartyLeader(
            party_id=party_id,
            user_id=uid,
            promoted_at=created_at,
            sort_order=idx,
        )
        for idx, uid in enumerate(leader_ids)
    ]
    resolved_members = [
        PartyMember(
            party_id=party_id,
            user_id=member.user_id,
            membership_type=member.membership_type,
            bio=member.bio,
            joined_at=member.joined_at,
            expires_at=member.expires_at,
        )
        for member in members
    ]
    return Party(
        id=party_id,
        server_id=server_id,
        name=name,
        alias=alias,
        category=category,
        access=access,
        description=description,
        role_id=role_id,
        created_by=created_by,
        leaders=leaders,
        members=resolved_members,
        created_at=created_at,
        updated_at=updated_at,
    )
