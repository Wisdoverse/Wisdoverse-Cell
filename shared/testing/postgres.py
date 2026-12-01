"""Schema isolation for tests against PostgreSQL."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from sqlalchemy import MetaData, event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema


@asynccontextmanager
async def isolated_postgres_schema(engine: AsyncEngine) -> AsyncIterator[None]:
    """Own a fresh asyncpg engine and give all its connections a private schema."""
    schema = f"test_owner_{uuid4().hex}"

    def set_search_path(dialect, connection_record, cargs, cparams):
        # Apply the path on reconnects and keep asyncpg's existing startup settings.
        cparams["server_settings"] = {**cparams.get("server_settings", {}), "search_path": schema}

    event.listen(engine.sync_engine, "do_connect", set_search_path)
    try:
        async with engine.begin() as conn:
            await conn.execute(CreateSchema(schema))
        try:
            yield
        finally:
            async with engine.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True))
    finally:
        await engine.dispose()
        event.remove(engine.sync_engine, "do_connect", set_search_path)


@asynccontextmanager
async def postgres_test_session(metadata: MetaData) -> AsyncIterator[AsyncSession]:
    """Create the owner tables and open a session in a private PostgreSQL schema."""
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5433")
    database = os.environ.get("POSTGRES_DB", "wisdoverse-cell_test")
    user = os.environ.get("POSTGRES_USER", "test")
    password = os.environ.get("POSTGRES_PASSWORD", "test")
    engine = create_async_engine(f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{database}")
    async with isolated_postgres_schema(engine):
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session
