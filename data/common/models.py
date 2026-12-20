from datetime import datetime
from enum import StrEnum
from typing import Annotated, ClassVar, Final
from uuid import UUID

from sqlalchemy import BigInteger, Connection, DateTime, Dialect, MetaData, TypeDecorator, event, func
from sqlalchemy import Enum as SAEnum
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from data.client import validate_postgresql_server_version
from data.common.validators import ensure_utc_datetime
from utils.validation import is_datetime

POSTGRES_NAMING_CONVENTION: Final[dict[str, str]] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class UTCDateTime(TypeDecorator[datetime]):
    """PostgreSQL `TIMESTAMP WITH TIME ZONE` type normalizing naive and non-UTC datetimes to UTC."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        """Normalizes bound Python datetimes to timezone-aware UTC (naive treated as UTC)."""
        if value is None:
            return None
        if not is_datetime(value):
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
    constraint_name: str | None = None,
    length: int | None = None,
    create_constraint: bool = True,
) -> SAEnum:
    """Creates a non-native VARCHAR Enum column storing lowercase StrEnum `.value` strings.

    When `create_constraint` is True, attaches a CHECK constraint using `constraint_name`.
    """
    if create_constraint and not constraint_name:
        raise ValueError("constraint_name is required when create_constraint is True")
    max_value_len = max(len(member.value) for member in enum_cls)
    resolved_length = length if length is not None else max(32, max_value_len)
    return SAEnum(
        enum_cls,
        values_callable=lambda cls: [member.value for member in cls],
        native_enum=False,
        create_constraint=create_constraint,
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


@event.listens_for(Base.metadata, "before_create")
def _validate_postgresql_version_before_create(
    target: MetaData,
    connection: Connection,
    **kwargs: object,
) -> None:
    """Blocks metadata-driven table creation on PostgreSQL servers older than version 15."""
    # Column-scoped actions like ON DELETE SET NULL (shift_id) require PostgreSQL 15 or newer.
    validate_postgresql_server_version(connection.dialect)


class CreatedAtMixin:
    """Mixin adding a timezone-aware UTC `created_at` column."""

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )


class TimestampMixin(CreatedAtMixin):
    """Mixin adding timezone-aware UTC `created_at` and `updated_at` columns.

    Executors must set `created_at` and `updated_at` explicitly from `curr_time`.
    """

    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
    )
