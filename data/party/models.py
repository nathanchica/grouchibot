from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.common.models import (
    Base,
    OptionalSnowflake,
    Snowflake,
    TimestampMixin,
    UTCDateTime,
    str_enum_column,
)
from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_ALIAS_PATTERN,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
    PartyCategory,
    PartyKind,
    PartyMembershipType,
)


class Party(TimestampMixin, Base):
    """Per-server party record stored in `parties`."""

    __tablename__ = "parties"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    server_id: Mapped[Snowflake]
    name: Mapped[str] = mapped_column(String(PARTY_NAME_MAX_LENGTH), nullable=False)
    alias: Mapped[str] = mapped_column(String(PARTY_ALIAS_MAX_LENGTH, collation="C"), nullable=False)
    category: Mapped[PartyCategory] = mapped_column(
        str_enum_column(PartyCategory, constraint_name="category"),
        nullable=False,
    )
    access: Mapped[PartyAccess] = mapped_column(
        str_enum_column(PartyAccess, constraint_name="access"),
        nullable=False,
        default=PartyAccess.PUBLIC,
        server_default=text(f"'{PartyAccess.PUBLIC.value}'"),
    )
    # Distinguishes standard user parties from channel-bound player rotations.
    party_kind: Mapped[PartyKind] = mapped_column(
        str_enum_column(PartyKind, constraint_name="party_kind"),
        nullable=False,
        default=PartyKind.STANDARD,
        server_default=text(f"'{PartyKind.STANDARD.value}'"),
    )
    description: Mapped[str | None] = mapped_column(String(PARTY_DESCRIPTION_MAX_LENGTH), nullable=True, default=None)
    role_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    # Optional 1:1 Discord text channel or thread link per server (metadata only).
    channel_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    created_by: Mapped[Snowflake]

    leaders: Mapped[list["PartyLeader"]] = relationship(
        back_populates="party",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[PartyLeader.promoted_at, PartyLeader.sort_order, PartyLeader.user_id]",
    )
    members: Mapped[list["PartyMember"]] = relationship(
        back_populates="party",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[PartyMember.joined_at, PartyMember.user_id]",
    )

    __table_args__ = (
        UniqueConstraint("server_id", "alias", name="uq_parties_server_id_alias"),
        # Exposes (id, server_id, party_kind) so rotations can enforce matching server and rotation kind in the DB.
        UniqueConstraint("id", "server_id", "party_kind", name="uq_parties_id_server_id_party_kind"),
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint("created_by > 0", name="created_by_positive"),
        CheckConstraint("role_id IS NULL OR role_id > 0", name="role_id_positive"),
        CheckConstraint("channel_id IS NULL OR channel_id > 0", name="channel_id_positive"),
        CheckConstraint("name ~ '[^[:space:]]'", name="name_nonempty"),
        CheckConstraint(f"alias ~ '{PARTY_ALIAS_PATTERN}'", name="alias_format"),
        CheckConstraint("description IS NULL OR description ~ '[^[:space:]]'", name="description_nonempty"),
        # Every rotation row must stay linked to a Discord channel or thread.
        CheckConstraint("party_kind != 'rotation' OR channel_id IS NOT NULL", name="rotation_channel_required"),
        Index(
            "uq_parties_server_role_id",
            "server_id",
            "role_id",
            unique=True,
            postgresql_where=text("role_id IS NOT NULL"),
        ),
        Index(
            "uq_parties_server_channel_id",
            "server_id",
            "channel_id",
            unique=True,
            postgresql_where=text("channel_id IS NOT NULL"),
        ),
    )

    @property
    def leader_ids(self) -> list[int]:
        """Returns party leader user IDs in loaded promotion order."""
        return [leader.user_id for leader in self.leaders]


class PartyLeader(Base):
    """Party leader association stored in `party_leaders` (independent of membership)."""

    __tablename__ = "party_leaders"

    party_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("parties.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    promoted_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    party: Mapped["Party"] = relationship(back_populates="leaders", lazy="raise")

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        Index("ix_party_leaders_user_party", "user_id", "party_id"),
        Index("ix_party_leaders_party_order", "party_id", "promoted_at", "sort_order", "user_id"),
    )


class PartyMember(Base):
    """Party member row stored in `party_members`."""

    __tablename__ = "party_members"

    party_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("parties.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    membership_type: Mapped[PartyMembershipType] = mapped_column(
        str_enum_column(PartyMembershipType, constraint_name="membership_type"),
        nullable=False,
        default=PartyMembershipType.PERMANENT,
        server_default=text(f"'{PartyMembershipType.PERMANENT.value}'"),
    )
    bio: Mapped[str | None] = mapped_column(String(PARTY_BIO_MAX_LENGTH), nullable=True, default=None)
    joined_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, default=None)

    party: Mapped["Party"] = relationship(back_populates="members", lazy="raise")

    __table_args__ = (
        CheckConstraint("user_id > 0", name="user_id_positive"),
        CheckConstraint("bio IS NULL OR bio ~ '[^[:space:]]'", name="bio_nonempty"),
        CheckConstraint(
            "(membership_type = 'permanent' AND expires_at IS NULL) OR "
            "(membership_type = 'temporary' AND expires_at IS NOT NULL AND expires_at > joined_at)",
            name="membership_expiration_consistency",
        ),
        Index(
            "ix_party_members_user_party",
            "user_id",
            "party_id",
            postgresql_include=["expires_at"],
        ),
        Index("ix_party_members_party_joined_at", "party_id", "joined_at", "user_id"),
        Index(
            "ix_party_members_expires_at",
            "expires_at",
            postgresql_where=text("expires_at IS NOT NULL"),
        ),
    )
