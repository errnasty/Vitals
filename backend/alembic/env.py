"""Alembic environment — async, driven by vitals.config.

Runs against whatever DATABASE_URL points at: Railway's private network from inside a
deploy, its public proxy from a laptop, a local container in development. Never point
it at a transaction pooler — asyncpg creates prepared statements unconditionally.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from vitals.config import get_settings
from vitals.db.models import Base  # noqa: F401 - imports every model into the metadata

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

settings = get_settings()
config.set_main_option("sqlalchemy.url", settings.database_url)
target_metadata = Base.metadata

# Vitals shares its Postgres with the Doppelgänger web app, so everything it owns
# lives in its own schema (VITALS_DB_SCHEMA, default `vitals`): the tables, via the
# connection's search_path, and Alembic's version table, via version_table_schema.
SCHEMA = settings.db_schema


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=SCHEMA,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    """`alembic check` should not propose dropping Alembic's own bookkeeping."""
    return not (type_ == "table" and name == "alembic_version")


def do_run_migrations(connection: Connection) -> None:
    # Before the version table is looked for: it lives in this schema. The
    # search_path is set per transaction so it also applies when Alembic opens
    # the migration transaction below on this same connection.
    connection.exec_driver_sql(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"')
    connection.exec_driver_sql(f"SET search_path TO {settings.db_search_path}")
    connection.commit()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_name=include_name,
        version_table_schema=SCHEMA,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
