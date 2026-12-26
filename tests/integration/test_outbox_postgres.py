import asyncio

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError

from monobase.outbox import OutboxRepository, OutboxRow, outbox_table, run_relay

pytestmark = pytest.mark.integration


def row(event_id: str) -> OutboxRow:
    return {
        "event_id": event_id,
        "event_type": "OrderPlaced",
        "destination": "risk",
        "payload": "{}",
    }


@pytest.fixture
async def table(engine):
    metadata = sa.MetaData()
    table = outbox_table(metadata, "it")
    async with engine.begin() as conn:
        await conn.execute(sa.text("CREATE SCHEMA IF NOT EXISTS it"))
        await conn.run_sync(metadata.create_all)
        await OutboxRepository(conn, table).add([row("e1"), row("e2"), row("e3")])
    yield table
    async with engine.begin() as conn:
        await conn.run_sync(metadata.drop_all)


async def unpublished(engine, table, **kwargs) -> list[int]:
    async with engine.connect() as conn:
        rows = await OutboxRepository(conn, table).fetch_unpublished(**kwargs)
    return [r["id"] for r in rows]


async def test_add_stamps_rows_and_ignores_an_empty_list(engine, table):
    async with engine.begin() as conn:
        repo = OutboxRepository(conn, table)
        await repo.add([])
        rows = await repo.fetch_unpublished()

    assert [r["event_id"] for r in rows] == ["e1", "e2", "e3"]
    assert all(type(r) is dict for r in rows)
    assert all(r["created_at"].tzinfo is not None for r in rows)
    assert all(r["published_at"] is None for r in rows)


async def test_fetch_unpublished_orders_limits_and_excludes(engine, table):
    # An update moves row 1 to the end of the heap, so without ORDER BY a
    # sequential scan returns it last.
    async with engine.begin() as conn:
        await conn.execute(sa.update(table).where(table.c.id == 1).values(payload="x"))

    assert await unpublished(engine, table) == [1, 2, 3]
    assert await unpublished(engine, table, limit=2) == [1, 2]
    assert await unpublished(engine, table, limit=2, exclude=[1]) == [2, 3]


async def test_exclude_is_capped_by_asyncpgs_bind_limit(engine, table):
    """The ceiling named in run_relay: 32767 binds, one of them the LIMIT."""
    ids = range(2, 32768)  # 32766 ids
    assert await unpublished(engine, table, limit=9, exclude=ids) == [1]
    with pytest.raises(DBAPIError, match="32767"):
        await unpublished(engine, table, limit=9, exclude=range(2, 32769))


async def test_mark_published_updates_only_that_row(engine, table):
    async with engine.begin() as conn:
        await OutboxRepository(conn, table).mark_published(2)

    assert await unpublished(engine, table) == [1, 3]


async def test_relay_marks_a_row_only_after_deliver_returns(engine, table):
    seen: list[tuple[int, list[int]]] = []
    polled_again = asyncio.Event()

    async def deliver(row):
        if row["id"] == 2 and any(i == 2 for i, _ in seen):
            polled_again.set()  # the retry: rows 1 and 3 are settled by now
        seen.append((row["id"], await unpublished(engine, table)))
        if row["id"] == 2:
            raise RuntimeError("down")

    relay = asyncio.create_task(run_relay(engine, table, deliver, poll_interval=0.01))
    await asyncio.wait_for(polled_again.wait(), 10)
    relay.cancel()
    with pytest.raises(asyncio.CancelledError):
        await relay

    assert seen[:3] == [(1, [1, 2, 3]), (2, [2, 3]), (3, [2, 3])]
    assert await unpublished(engine, table) == [2]
