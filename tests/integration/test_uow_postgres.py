import pytest
import sqlalchemy as sa
from sqlalchemy.exc import ResourceClosedError
from sqlalchemy.ext.asyncio import AsyncEngine

from monobase.uow import SqlAlchemyUnitOfWork

pytestmark = pytest.mark.integration


async def count(engine: AsyncEngine, table: sa.Table) -> int:
    async with engine.connect() as conn:
        return await conn.scalar(sa.select(sa.func.count()).select_from(table))


async def test_commit_persists(engine, items):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.connection.execute(sa.insert(items).values(x=1))
        await uow.commit()
    assert engine.pool.checkedout() == 0
    assert await count(engine, items) == 1


async def test_leaving_without_commit_rolls_back(engine, items):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.connection.execute(sa.insert(items).values(x=1))
    assert engine.pool.checkedout() == 0
    assert await count(engine, items) == 0


async def test_exception_rolls_back(engine, items):
    with pytest.raises(RuntimeError):
        async with SqlAlchemyUnitOfWork(engine) as uow:
            await uow.connection.execute(sa.insert(items).values(x=1))
            raise RuntimeError("boom")
    assert engine.pool.checkedout() == 0
    assert await count(engine, items) == 0


async def test_statements_after_commit_raise(engine, items):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.connection.execute(sa.insert(items).values(x=1))
        await uow.commit()
        for late in (sa.insert(items).values(x=2), sa.select(items)):
            with pytest.raises(ResourceClosedError):
                await uow.connection.execute(late)
    assert engine.pool.checkedout() == 0
    assert await count(engine, items) == 1


async def test_failed_bind_returns_the_connection(engine):
    class Broken(SqlAlchemyUnitOfWork):
        async def _bind(self):
            raise RuntimeError("repository wiring failed")

    with pytest.raises(RuntimeError, match="wiring"):
        async with Broken(engine):
            pass
    assert engine.pool.checkedout() == 0
