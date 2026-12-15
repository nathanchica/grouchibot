from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Identity, Index, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from data.common.models import Base, CreatedAtMixin, OptionalSnowflake, TimestampMixin, str_enum_column
from data.server_config.constants import (
    DEFAULT_EMBED_COLOR,
    EmbedColor,
    ServerConfigRoleType,
)


class ServerConfig(TimestampMixin, Base):
    """Per-server bot configuration persisted in `server_configs`."""

    __tablename__ = "server_configs"

    server_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    embed_color: Mapped[EmbedColor] = mapped_column(
        str_enum_column(EmbedColor, constraint_name="embed_color"),
        nullable=False,
        default=DEFAULT_EMBED_COLOR,
        server_default=text(f"'{DEFAULT_EMBED_COLOR.value}'"),
    )
    party_divider_role_id: Mapped[OptionalSnowflake] = mapped_column(default=None)
    fame_emoji_id: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    defame_emoji_id: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)

    roles: Mapped[list["ServerConfigRole"]] = relationship(
        back_populates="server_config",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="[ServerConfigRole.created_at, ServerConfigRole.sort_order, ServerConfigRole.role_id]",
    )

    __table_args__ = (
        CheckConstraint("server_id > 0", name="server_id_positive"),
        CheckConstraint(
            "party_divider_role_id IS NULL OR party_divider_role_id > 0",
            name="party_divider_role_id_positive",
        ),
        CheckConstraint("fame_emoji_id IS NULL OR fame_emoji_id ~ '[^[:space:]]'", name="fame_emoji_id_nonempty"),
        CheckConstraint("defame_emoji_id IS NULL OR defame_emoji_id ~ '[^[:space:]]'", name="defame_emoji_id_nonempty"),
        CheckConstraint(
            "fame_emoji_id IS NULL OR defame_emoji_id IS NULL OR "
            "replace(replace(fame_emoji_id, chr(65039), ''), chr(65038), '') <> "
            "replace(replace(defame_emoji_id, chr(65039), ''), chr(65038), '')",
            name="distinct_fame_emojis",
        ),
    )

    @property
    def admin_role_ids(self) -> list[int]:
        """Returns configured admin role IDs in loaded order."""
        return [role.role_id for role in self.roles if role.role_type == ServerConfigRoleType.ADMIN]

    @property
    def blocked_role_ids(self) -> list[int]:
        """Returns configured blocked role IDs in loaded order."""
        return [role.role_id for role in self.roles if role.role_type == ServerConfigRoleType.BLOCKED]


class ServerConfigRole(CreatedAtMixin, Base):
    """Per-server admin or blocked Discord role entry (disjoint via composite PK)."""

    __tablename__ = "server_config_roles"

    server_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("server_configs.server_id", ondelete="CASCADE"),
        primary_key=True,
    )
    role_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    role_type: Mapped[ServerConfigRoleType] = mapped_column(
        str_enum_column(ServerConfigRoleType, constraint_name="role_type"),
        nullable=False,
    )
    sort_order: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)

    server_config: Mapped["ServerConfig"] = relationship(back_populates="roles", lazy="raise")

    __table_args__ = (
        CheckConstraint("role_id > 0", name="role_id_positive"),
        Index("ix_server_config_roles_server_type", "server_id", "role_type"),
    )
