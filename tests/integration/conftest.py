"""Integration tests run against the PostgreSQL from docker compose.

Start it and apply the migrations first:

    docker compose up -d postgres
    uv run alembic upgrade head

Each test runs inside a transaction that is rolled back, so tests leave no rows.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from operator_agent.db import create_engine
from operator_agent.settings import Settings


@pytest_asyncio.fixture(scope="session")
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_engine(Settings())
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception as error:  # noqa: BLE001
        await engine.dispose()
        pytest.skip(f"PostgreSQL is not reachable: {error.__class__.__name__}")
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def connection(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """One connection inside a transaction that is rolled back after the test."""
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            yield connection
        finally:
            await transaction.rollback()


@pytest_asyncio.fixture
async def sessions(connection: AsyncConnection) -> async_sessionmaker[AsyncSession]:
    """A session factory for code that opens and commits its own sessions.
    Each commit only releases a savepoint, so the test still leaves no rows."""
    return async_sessionmaker(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


@pytest_asyncio.fixture
async def session(
    sessions: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with sessions() as session:
        yield session
