"""Everything monobase runs on SQLite, on a throwaway file (no Docker)."""

import asyncio
import collections.abc as cabc
import contextlib
import pathlib
import sqlite3

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from monobase.db import make_engine
from monobase.migrations import run_migrations_online
from monobase.outbox import OutboxRepository, outbox_table, run_relay
from monobase.uow import SqlAlchemyUnitOfWork

metadata = sa.MetaData(schema="it")
counters = sa.Table("counters", metadata, sa.Column("n", sa.Integer))
parents = sa.Table("parents", metadata, sa.Column("id", sa.Integer, primary_key=True))
children = sa.Table("children", metadata, sa.Column("id", sa.ForeignKey(parents.c.id)))
outbox = outbox_table(metadata, "it")


@pytest.fixture
async def engine(tmp_path: pathlib.Path) -> cabc.AsyncIterator[AsyncEngine]:
    engine = make_engine(
        f"sqlite+aiosqlite:///{tmp_path}/it.db",
        execution_options={"schema_translate_map": {"it": None}},
    )
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    yield engine
    await engine.dispose()


async def test_concurrent_units_of_work_lose_no_update(engine):
    async with engine.begin() as conn:
        await conn.execute(sa.insert(counters).values(n=0))

    async def increment() -> None:
        async with SqlAlchemyUnitOfWork(engine) as uow:
            n = (await uow.connection.scalars(sa.select(counters.c.n))).one()
            await asyncio.sleep(0.01)
            await uow.connection.execute(sa.update(counters).values(n=n + 1))
            await uow.commit()

    await asyncio.gather(*(increment() for _ in range(5)))

    async with engine.connect() as conn:
        assert await conn.scalar(sa.select(counters.c.n)) == 5


async def test_a_connection_works_again_after_a_lock_timeout(engine):
    impatient = make_engine(f"{engine.url}?timeout=0.1")
    insert = sa.text("INSERT INTO counters VALUES (1)")
    async with engine.connect() as holder, impatient.connect() as conn:
        await holder.begin()
        with pytest.raises(OperationalError, match="database is locked"):
            await conn.execute(insert)
        await holder.rollback()
        await conn.execute(insert)
        await conn.commit()
    await impatient.dispose()

    async with engine.connect() as conn:
        assert (await conn.scalars(sa.select(counters.c.n))).all() == [1]


async def test_leaving_without_commit_rolls_back_ddl_too(engine):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.connection.execute(sa.text("CREATE TABLE late (x INTEGER)"))

    async with engine.connect() as conn:
        assert not await conn.run_sync(lambda c: sa.inspect(c).has_table("late"))


async def test_autocommit_keeps_each_statement(engine):
    autocommit = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with autocommit.connect() as conn:
        await conn.execute(sa.insert(counters).values(n=7))

    async with engine.connect() as conn:
        assert await conn.scalar(sa.select(counters.c.n)) == 7


async def test_foreign_keys_are_enforced(engine):
    with pytest.raises(IntegrityError):
        async with engine.begin() as conn:
            await conn.execute(sa.insert(children).values(id=1))


async def test_journal_mode_is_wal(engine):
    async with engine.connect() as conn:
        assert await conn.scalar(sa.text("PRAGMA journal_mode")) == "wal"


async def test_relay_delivers_the_outbox(engine):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await OutboxRepository(uow.connection, outbox).add(
            [{"event_id": "e", "event_type": "t", "destination": "d", "payload": "{}"}]
        )
        await uow.commit()
    delivered = asyncio.Event()

    async def deliver(row: dict) -> None:
        delivered.set()

    relay = asyncio.create_task(run_relay(engine, outbox, deliver, 0.01))
    try:
        async with asyncio.timeout(5):
            await delivered.wait()
            while True:
                async with engine.connect() as conn:
                    if not await OutboxRepository(conn, outbox).fetch_unpublished():
                        break
                await asyncio.sleep(0.01)
    finally:
        relay.cancel()


@pytest.mark.parametrize("path", ["", "/:memory:", "/file::memory:?uri=true"])
def test_an_in_memory_database_is_refused(path):
    with pytest.raises(ValueError, match="in-memory"):
        make_engine(f"sqlite+aiosqlite://{path}")


def test_a_named_in_memory_database_is_refused_on_any_pool():
    # SQLAlchemy 2.1 deprecates choosing a StaticPool for this DSN.
    dsn = "sqlite+aiosqlite:///file:x?mode=memory&cache=shared&uri=true"
    with pytest.raises(ValueError, match="in-memory"):
        make_engine(dsn, poolclass=AsyncAdaptedQueuePool)


ENV = """
from alembic import context
from monobase.migrations import run_migrations_online

run_migrations_online(**context.config.attributes)
"""

CREATE = """
import sqlalchemy as sa
from alembic import op

revision, down_revision = "1", None


def upgrade():
    op.create_table(
        "p",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String),
    )
    op.create_table(
        "c",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("p_id", sa.Integer, sa.ForeignKey("p.id", ondelete="CASCADE")),
    )
    op.execute("INSERT INTO p VALUES (1, 'x')")
    op.execute("INSERT INTO c VALUES (1, 1)")
"""

REBUILD = """
import sqlalchemy as sa
from alembic import op

revision, down_revision = "2", "1"


def upgrade(nullable=False):
    with op.batch_alter_table("p") as batch:
        batch.alter_column("name", existing_type=sa.String, nullable=nullable)


def downgrade():
    upgrade(nullable=True)
"""

ORPHAN = """
from alembic import op

revision, down_revision = "3", "2"


def upgrade():
    op.execute("DELETE FROM p")
"""


TEMPLATE = """
import sqlalchemy as sa
from alembic import op

revision, down_revision = ${repr(up_revision)}, ${repr(down_revision)}


def upgrade():
    ${upgrades}
"""


@pytest.fixture
def service(tmp_path: pathlib.Path) -> Config:
    """A service at revision 1, a parent and its child row, with a rebuild to run."""
    migrated = sa.MetaData()
    sa.Table(
        "p",
        migrated,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String, nullable=False),
    )
    sa.Table(
        "c",
        migrated,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("p_id", sa.ForeignKey("p.id", ondelete="CASCADE")),
    )
    (tmp_path / "versions").mkdir()
    (tmp_path / "env.py").write_text(ENV)
    (tmp_path / "versions" / "create.py").write_text(CREATE)
    config = Config()
    config.set_main_option("script_location", str(tmp_path))
    config.attributes["target_metadata"] = migrated
    config.attributes["dsn"] = f"sqlite+aiosqlite:///{tmp_path}/it.db"
    command.upgrade(config, "head")
    (tmp_path / "versions" / "rebuild.py").write_text(REBUILD)
    return config


def rows(path: pathlib.Path, table: str) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(path / "it.db")) as conn:
        return conn.execute(f"SELECT * FROM {table}").fetchall()


def test_rebuilding_a_table_keeps_its_child_rows(service, tmp_path):
    command.upgrade(service, "head")
    command.upgrade(service, "head")  # again, as on every redeploy
    assert rows(tmp_path, "c") == [(1, 1)]
    command.check(service)  # raises if it finds a change

    command.downgrade(service, "1")
    assert rows(tmp_path, "c") == [(1, 1)]
    assert rows(tmp_path, "alembic_version") == [("1",)]


def test_an_orphaned_row_rolls_back_every_revision(service, tmp_path):
    (tmp_path / "versions" / "orphan.py").write_text(ORPHAN)
    with pytest.raises(RuntimeError, match="missing parent"):
        command.upgrade(service, "head")
    assert rows(tmp_path, "p") == [(1, "x")]
    assert rows(tmp_path, "alembic_version") == [("1",)]


def test_a_row_orphaned_earlier_is_refused(service, tmp_path):
    with contextlib.closing(sqlite3.connect(tmp_path / "it.db")) as conn:
        conn.execute("DELETE FROM p")  # foreign keys are off by default
        conn.commit()
    with pytest.raises(RuntimeError, match="missing parent"):
        command.current(service)


def test_autogenerate_writes_batch_operations(service, tmp_path):
    (tmp_path / "versions" / "rebuild.py").unlink()
    (tmp_path / "script.py.mako").write_text(TEMPLATE)
    command.revision(service, autogenerate=True, rev_id="auto")
    assert "batch_alter_table('p'" in (tmp_path / "versions" / "auto_.py").read_text()
    command.upgrade(service, "head")
    command.check(service)


@pytest.mark.parametrize("default, own", [("it", None), (None, "it"), ("", None)])
def test_migrations_refuse_a_schema(tmp_path, default, own):
    metadata = sa.MetaData(schema=default)
    if own:
        sa.Table("t", metadata, sa.Column("id", sa.Integer), schema=own)
    with pytest.raises(ValueError, match="no schemas"):
        run_migrations_online(metadata, f"sqlite+aiosqlite:///{tmp_path}/it.db")
    assert not list(tmp_path.iterdir())
