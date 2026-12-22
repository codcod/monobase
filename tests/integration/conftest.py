import collections.abc as cabc

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine
from testcontainers.community.postgres import PostgresContainer

from monobase.db import make_engine


@pytest.fixture(scope="session")
def dsn() -> cabc.Iterator[str]:
    """One Postgres container for the whole run."""
    pg = PostgresContainer("postgres:18-alpine", driver="asyncpg")
    # A leaked transaction keeps its table locks: fail the fixture's DROP
    # instead of hanging the run.
    with pg.with_command("postgres -c lock_timeout=5s"):
        yield pg.get_connection_url()


@pytest.fixture
async def engine(dsn: str) -> cabc.AsyncIterator[AsyncEngine]:
    """A fresh engine per test, so it lives on that test's event loop."""
    engine = make_engine(dsn)
    yield engine
    await engine.dispose()


@pytest.fixture
async def items(engine: AsyncEngine) -> cabc.AsyncIterator[sa.Table]:
    """A throwaway table in its own schema, dropped after the test."""
    metadata = sa.MetaData(schema="it")
    table = sa.Table("items", metadata, sa.Column("x", sa.Integer, primary_key=True))
    async with engine.begin() as conn:
        await conn.execute(sa.text("CREATE SCHEMA IF NOT EXISTS it"))
        await conn.run_sync(metadata.create_all)
    yield table
    async with engine.begin() as conn:
        await conn.run_sync(metadata.drop_all)
