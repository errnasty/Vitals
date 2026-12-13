"""Async engine + session factory.

Connect straight to Postgres, never through a transaction pooler: those do not support
prepared statements, which asyncpg creates unconditionally.

`VITALS_DB_POOL_MODE=none` swaps the pool for `NullPool`, so every connection is closed
with the request that opened it. On Railway that is the difference between a service
that can sleep and one that cannot — idleness is judged by outbound packets, and a warm
pool never stops producing them. At one user, reconnecting costs a few milliseconds.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from vitals.config import Settings, get_settings


def connect_args(settings: Settings) -> dict[str, Any]:
    """Per-connection settings: resolve tables in this service's schema first.

    Models name their tables unqualified, so the search_path is what puts them in
    `vitals` rather than `public`. Only asyncpg understands server_settings; the
    SQLite engines tests build need nothing.
    """
    if not settings.database_url.startswith("postgresql+asyncpg"):
        return {}
    return {"server_settings": {"search_path": settings.db_search_path}}


@lru_cache
def get_engine() -> AsyncEngine:
    settings = get_settings()
    args = connect_args(settings)
    if not settings.keeps_connections_warm:
        # NullPool takes no pool_size/max_overflow, and pre-ping is pointless on a
        # connection that was opened for this statement.
        return create_async_engine(
            settings.database_url, echo=settings.db_echo, poolclass=NullPool, connect_args=args
        )
    return create_async_engine(
        settings.database_url,
        echo=settings.db_echo,
        connect_args=args,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_pre_ping=True,
        pool_recycle=1800,
    )


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False, autoflush=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, rolled back on error."""
    async with get_sessionmaker()() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def dispose_engine() -> None:
    await get_engine().dispose()
    get_engine.cache_clear()
