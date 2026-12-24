"""Integration tests run against the PostgreSQL from docker compose.

Start it first:

    docker compose up -d postgres

The tests use a database of their own (the configured name with ``_test``
added), created here and rebuilt from the tables in code. Each test runs
inside a transaction that is rolled back, so tests leave no rows and never
see the rows of a real run.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from operator_agent.db import create_engine
from operator_agent.db.base import Base
from operator_agent.settings import Settings


def _test_database(settings: Settings) -> tuple[str, str]:
    """The tests' own database, beside the one in the settings: the same
    server, the name with ``_test`` added. Real runs and tests never mix."""
    base, _, name = settings.database_url.rpartition("/")
    name = name.split("?")[0]
    test_name = name if name.endswith("_test") else f"{name}_test"
    return f"{base}/{test_name}", test_name


@pytest_asyncio.fixture(scope="session")
async def engine() -> AsyncIterator[AsyncEngine]:
    settings = Settings()
    url, name = _test_database(settings)
    admin = create_engine(settings)
    try:
        async with admin.connect() as connection:
            autocommit = await connection.execution_options(isolation_level="AUTOCOMMIT")
            exists = await autocommit.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
            )
            if not exists:
                await autocommit.execute(text(f'CREATE DATABASE "{name}"'))
    except Exception as error:  # noqa: BLE001
        await admin.dispose()
        pytest.skip(f"PostgreSQL is not reachable: {error.__class__.__name__}")
    await admin.dispose()

    engine = create_engine(settings.model_copy(update={"database_url": url}))
    async with engine.begin() as connection:
        # Built from the tables in code, fresh for every test session.
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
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
