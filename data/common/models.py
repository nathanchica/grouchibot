from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, ClassVar, Final
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, Dialect, MetaData, TypeDecorator, func
from sqlalchemy import Enum as SAEnum
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

POSTGRES_NAMING_CONVENTION: Final[dict[str, str]] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def utc_now() -> datetime:
    """Returns the current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def ensure_utc_datetime(value: datetime) -> datetime:
    """Normalizes a datetime to timezone-aware UTC (treating naive datetimes as UTC)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """PostgreSQL `TIMESTAMP WITH TIME ZONE` type normalizing naive and non-UTC datetimes to UTC."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Normalizes bound Python datetimes to timezone-aware UTC (naive treated as UTC)."""
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"Expected datetime or None, got {type(value).__name__}")
        return ensure_utc_datetime(value)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Normalizes retrieved datetimes to timezone-aware UTC."""
        if value is None:
            return None
        return ensure_utc_datetime(value)


Snowflake = Annotated[int, mapped_column(BigInteger, nullable=False)]
OptionalSnowflake = Annotated[int | None, mapped_column(BigInteger, nullable=True)]


def str_enum_column(
    enum_cls: type[StrEnum],
    *,
    constraint_name: str,
    length: int | None = None,
) -> SAEnum:
    """Creates a non-native CHECK-constrained VARCHAR Enum column storing lowercase StrEnum `.value` strings."""
    max_value_len = max(len(member.value) for member in enum_cls)
    resolved_length = length if length is not None else max(32, max_value_len)
    return SAEnum(
        enum_cls,
        values_callable=lambda cls: [member.value for member in cls],
        native_enum=False,
        create_constraint=True,
        name=constraint_name,
        validate_strings=True,
        length=resolved_length,
    )


class Base(DeclarativeBase):
    """Shared SQLAlchemy 2.0 DeclarativeBase with deterministic PostgreSQL naming and type mappings."""

    metadata = MetaData(naming_convention=POSTGRES_NAMING_CONVENTION)
    type_annotation_map: ClassVar[dict[type[object], object]] = {
        datetime: UTCDateTime(),
        UUID: PG_UUID(as_uuid=True),
    }

    def __repr__(self) -> str:
        """Formats primary key attributes loaded in `__dict__` without triggering lazy loads."""
        mapper = sa_inspect(self).mapper
        pk_parts: list[str] = []
        for column in mapper.primary_key:
            attr_key = mapper.get_property_by_column(column).key
            if attr_key in self.__dict__:
                pk_parts.append(f"{attr_key}={self.__dict__[attr_key]!r}")
        if not pk_parts:
            return f"<{type(self).__name__} (transient)>"
        return f"<{type(self).__name__} {', '.join(pk_parts)}>"


class CreatedAtMixin:
    """Mixin adding a timezone-aware UTC `created_at` column."""

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        server_default=func.now(),
    )


class TimestampMixin(CreatedAtMixin):
    """Mixin adding timezone-aware UTC `created_at` and `updated_at` columns.

    Note: `onupdate=utc_now` applies only to SQLAlchemy ORM/Core `UPDATE` statements
    targeting the owning table directly; it does not fire on PostgreSQL
    `INSERT ... ON CONFLICT DO UPDATE` upserts or child-table mutations, so
    repositories must update `updated_at` explicitly in those paths.
    """

    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=func.now(),
    )
