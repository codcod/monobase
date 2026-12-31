import typing as tp

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import StaticPool


def make_engine(dsn: str, **options: tp.Any) -> AsyncEngine:
    """
    Build an async SQLAlchemy core engine for a service's database.
    `options` go to `create_async_engine`.

    Services may share one physical database; each keeps its own schema and
    defines its own `sqlalchemy.Table` objects (with `schema=<name>`)
    against this engine.

    A SQLite DSN has to name a file. Its transactions run one at a time, so
    that a read followed by a write never loses another transaction's change.
    """
    engine = create_async_engine(dsn, **{"pool_pre_ping": True, **options})
    if engine.dialect.name == "sqlite":
        _configure_sqlite(engine)
    return engine


def _configure_sqlite(engine: AsyncEngine) -> None:
    # Every unit of work would share one connection, where one's rollback undoes
    # another's writes, or get an empty database of its own.
    url = engine.url
    in_memory = ":memory:" in (url.database or "") or url.query.get("mode") == "memory"
    if in_memory or isinstance(engine.pool, StaticPool):
        raise ValueError("an in-memory SQLite database is not supported; use a file")

    @event.listens_for(engine.sync_engine, "connect")
    def connect(dbapi_connection: tp.Any, _record: object) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode = WAL")
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()

    def begin(dbapi_connection: tp.Any) -> None:
        # The driver begins a transaction only before a write, which would leave
        # the reads that precede it outside.
        # shortcut: takes the write lock for reads too, so transactions run one
        # at a time; add a deferred BEGIN for read-only ones if that's too slow.
        # The driver's level is None under AUTOCOMMIT, which wants no transaction.
        if dbapi_connection.isolation_level is not None:
            cursor = dbapi_connection.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            cursor.close()

    # Not a "begin" event: when a listener raises, as on a lock timeout,
    # SQLAlchemy never begins a transaction on that connection again.
    engine.dialect.do_begin = begin
