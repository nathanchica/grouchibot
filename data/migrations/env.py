from logging.config import fileConfig

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import create_engine, pool

from data.migrations.config import (
    build_migration_connect_args,
    render_migration_item,
    resolve_migration_database_url,
)
from data.models import Base

load_dotenv()

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in offline SQL-script generation mode."""
    context.configure(
        target_metadata=target_metadata,
        dialect_name="postgresql",
        literal_binds=True,
        compare_type=True,
        compare_server_default=True,
        render_item=render_migration_item,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live PostgreSQL connection using a NullPool sync engine."""
    url = resolve_migration_database_url(
        config_url=config.get_main_option("sqlalchemy.url"),
        allow_missing=False,
    )
    if url is None:
        raise RuntimeError("Migration database URL resolved to None")
    connect_args = build_migration_connect_args(url)
    connectable = create_engine(
        url,
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )

    try:
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
                compare_server_default=True,
                render_item=render_migration_item,
            )

            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
