"""Alembic environment for Rolvez.

Supports two execution paths:

1. Standalone CLI (``alembic upgrade head``): builds its own async engine
   from ``DATABASE_URL`` / ``Settings`` and runs migrations via ``asyncio.run``.
2. Programmatic use from ``JobDatabase.init()``: the application passes an
   existing sync connection (via ``config.attributes["connection"]``) inside
   its async transaction, so no second event loop or engine is needed.
"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

from job_agent.db import Base  # noqa: E402

target_metadata = Base.metadata


def _normalize_async_url(url: str) -> str:
    """Normalize plain sync URLs to their async driver equivalents."""
    if url.startswith(("postgresql://", "postgres://")):
        return "postgresql+asyncpg://" + url.split("://", 1)[1]
    if url.startswith("sqlite://") and "+aiosqlite" not in url:
        return "sqlite+aiosqlite://" + url[len("sqlite://") :]
    return url


def get_database_url() -> str:
    """Resolve the migration URL: programmatic attribute, env, Settings, ini."""
    configured = config.attributes.get("database_url") if hasattr(config, "attributes") else None
    if configured:
        return _normalize_async_url(str(configured))

    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return _normalize_async_url(env_url)

    try:
        from job_agent.config import Settings

        return _normalize_async_url(Settings().database_url)
    except Exception:
        return _normalize_async_url(config.get_main_option("sqlalchemy.url", ""))


def run_migrations_offline() -> None:
    url = get_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    url = get_database_url()
    configuration = {"sqlalchemy.url": url}
    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    try:
        async with connectable.begin() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection") if hasattr(config, "attributes") else None
    if connection is not None:
        do_run_migrations(connection)
        return
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
