from __future__ import annotations

from logging.config import fileConfig
from typing import TYPE_CHECKING, Any

from alembic import context
from dotenv import load_dotenv
from sqlalchemy import create_engine, pool

from data.client import validate_postgresql_server_version
from data.migrations.config import (
    build_migration_connect_args,
    get_migration_report_path,
    logger,
    render_migration_item,
    resolve_migration_database_url,
    write_migration_report,
)
from data.models import Base

if TYPE_CHECKING:
    from alembic.runtime.migration import MigrationInfo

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

    report_path = get_migration_report_path()
    before_heads: list[str] = []
    after_heads: list[str] = []
    applied_revisions: list[str] = []

    def _on_version_apply(
        *,
        ctx: object,
        step: MigrationInfo,
        heads: set[str],
        run_args: dict[str, Any],
    ) -> None:
        # Only track real schema upgrades so stamp or downgrade runs are excluded.
        if step.is_migration and step.is_upgrade and step.up_revision_id:
            applied_revisions.append(step.up_revision_id)

    try:
        with connectable.connect() as connection:
            # Verify PostgreSQL 15+ before running migrations or autogenerate against a live server.
            validate_postgresql_server_version(connection.dialect)
            configure_kwargs: dict[str, Any] = {
                "connection": connection,
                "target_metadata": target_metadata,
                "compare_type": True,
                "compare_server_default": True,
                "render_item": render_migration_item,
            }
            if report_path is not None:
                configure_kwargs["on_version_apply"] = _on_version_apply

            context.configure(**configure_kwargs)

            with context.begin_transaction():
                if report_path is not None:
                    mig_ctx = context.get_context()
                    before_heads = list(mig_ctx.get_current_heads())
                    context.run_migrations()
                    after_heads = list(mig_ctx.get_current_heads())
                else:
                    context.run_migrations()

        # Report emission runs only after commit and must never fail an already-applied migration.
        if report_path is not None:
            try:
                write_migration_report(
                    path=report_path,
                    before_heads=before_heads,
                    applied_revisions=applied_revisions,
                    after_heads=after_heads,
                )
            except Exception as exc:
                logger.warning("Could not emit Alembic migration report to %s: %s", report_path, exc)
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
