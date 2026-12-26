import asyncio

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import ResourceClosedError
from sqlalchemy.ext.asyncio import AsyncEngine

from monobase.uow import SqlAlchemyUnitOfWork, retry_serialization

pytestmark = pytest.mark.integration


async def count(engine: AsyncEngine, table: sa.Table) -> int:
    async with engine.connect() as conn:
        result = await conn.execute(sa.select(sa.func.count()).select_from(table))
        return result.scalar_one()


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


async def test_engine_option_sets_the_isolation_level(engine):
    show = sa.text("SHOW transaction_isolation")
    serializable = engine.execution_options(isolation_level="SERIALIZABLE")

    async with SqlAlchemyUnitOfWork(serializable) as uow:
        assert await uow.connection.scalar(show) == "serializable"
    # Both engines share one pool, and the connection goes back to the default.
    assert serializable.pool is engine.pool
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await uow.connection.scalar(show) == "read committed"


async def test_retry_after_a_serialization_failure_at_commit(engine, items):
    serializable = engine.execution_options(isolation_level="SERIALIZABLE")
    count_items = sa.select(sa.func.count()).select_from(items)
    runs = 0

    async def use_case() -> int | None:
        nonlocal runs
        runs += 1
        async with SqlAlchemyUnitOfWork(serializable) as uow:
            seen = await uow.connection.scalar(count_items)
            await uow.connection.execute(sa.insert(items).values(x=10))
            if runs == 1:
                # Reads and writes what `uow` does, and commits first.
                async with SqlAlchemyUnitOfWork(serializable) as other:
                    await other.connection.scalar(count_items)
                    await other.connection.execute(sa.insert(items).values(x=1))
                    await other.commit()
            await uow.commit()
            return seen

    assert await retry_serialization(use_case) == 1
    assert runs == 2
    assert engine.pool.checkedout() == 0
    assert await count(engine, items) == 2


async def test_retry_after_a_deadlock(engine, items):
    async with engine.begin() as conn:
        await conn.execute(sa.insert(items), [{"x": 1}, {"x": 2}])
    both_locked = asyncio.Barrier(2)
    runs = 0

    async def lock(first: int, second: int) -> None:
        nonlocal runs
        runs += 1
        collide = runs <= 2
        async with SqlAlchemyUnitOfWork(engine) as uow:
            for x in (first, second):
                await uow.connection.execute(
                    sa.select(items).where(items.c.x == x).with_for_update()
                )
                if collide and x == first:
                    await both_locked.wait()
            await uow.commit()

    await asyncio.gather(
        retry_serialization(lambda: lock(1, 2)),
        retry_serialization(lambda: lock(2, 1)),
    )
    assert runs == 3
    assert engine.pool.checkedout() == 0
