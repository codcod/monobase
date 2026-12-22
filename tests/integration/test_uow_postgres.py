import pytest
import sqlalchemy as sa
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


async def test_write_after_commit_is_lost(engine, items):
    """Pins today's behaviour (MB-010): the second insert vanishes silently."""
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.connection.execute(sa.insert(items).values(x=1))
        await uow.commit()
        await uow.connection.execute(sa.insert(items).values(x=2))
    assert await count(engine, items) == 1


async def test_failed_subclass_enter_leaks_the_connection(engine, items):
    """Pins today's behaviour (MB-007): the pool keeps the connection checked out."""

    class Broken(SqlAlchemyUnitOfWork):
        async def __aenter__(self):
            await super().__aenter__()
            raise RuntimeError("repository wiring failed")

    uow = Broken(engine)
    with pytest.raises(RuntimeError):
        async with uow:
            pass
    assert engine.pool.checkedout() == 1
    await uow.connection.close()  # or the leak warns at garbage collection
