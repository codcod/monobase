# monobase

Shared infrastructure library featuring the Repository and Unit of Work bases
(Percival & Gregory, *Architecture Patterns with Python*, on SQLAlchemy Core),
an async engine factory, an Alembic online-migration runner, and a TOML config
reader with logging setup.

Depends on SQLAlchemy, asyncpg and Alembic only. Python 3.13+. Runs on Postgres
and on [SQLite](#sqlite).

## What's in it

| Module | Contents |
|---|---|
| `monobase.repository` | `AbstractRepository[T, K = str]` (`add`, `get`), where `K` is the type of the key |
| `monobase.uow` | `AbstractUnitOfWork`, `SqlAlchemyUnitOfWork`: leaving `async with uow:` without `commit()` rolls back; `retry_serialization(fn, attempts=3)` reruns a use case after a serialization failure or a deadlock |
| `monobase.db` | `make_engine(dsn, **options) -> AsyncEngine` (`pool_pre_ping=True`); `options` go to `create_async_engine` |
| `monobase.migrations` | `run_migrations_online(target_metadata, dsn)`: creates the schema if missing and keeps `alembic_version` in it; on SQLite, upgrades without losing the child rows of a rebuilt table |
| `monobase.outbox` | `outbox_table(metadata, schema)`, `OutboxRepository`, `run_relay(engine, table, deliver)`: transactional outbox, at-least-once delivery |
| `monobase.config` | `load_config(path, table, cls, env_prefix=None)`, which reads a TOML table into a dataclass or raises `ConfigError`; `read_config(path) -> dict[str, Any]`, `setup_logging(level)` (ISO 8601 UTC timestamps, `WARNING` fallback) |

## Depending on it

Releases are git tags. Pin a tag's archive URL, which needs no `git` binary
wherever `uv sync` runs (e.g. the `ghcr.io/astral-sh/uv` builder images):

```toml
[project]
dependencies = ["monobase"]

[tool.uv.sources]
monobase = { url = "https://github.com/codcod/monobase/archive/refs/tags/v0.4.0.tar.gz" }
```

To upgrade, change the tag in the URL and run `uv lock`. For an unreleased
change, point the source at a sibling checkout
(`{ path = "../monobase", editable = true }`) and don't commit that.

## Usage

```python
import typing as tp

from monobase.uow import SqlAlchemyUnitOfWork


class OrderUnitOfWork(SqlAlchemyUnitOfWork):
    orders: SqlAlchemyOrderRepository  # your AbstractRepository[Order] subclass

    @tp.override
    async def _bind(self) -> None:
        self.orders = SqlAlchemyOrderRepository(self.connection)
```

`_bind` runs once the transaction has begun, and if it raises, the connection
is closed. Overriding `__aenter__` still works, but wiring that raises there
leaks the connection.

`commit()` ends the unit of work. It closes the connection, so a later read or
write in the same block raises `ResourceClosedError`, and what was committed
stays committed. Read what you need before `commit()`, or open a new unit of
work.

In `migrations/env.py`, with `metadata = sa.MetaData(schema="orders")`:

```python
from monobase.migrations import run_migrations_online

run_migrations_online(metadata, dsn)
```

`alembic revision --autogenerate` and `alembic check` compare `metadata` with
its own schema only. Declare every table of that schema in `metadata`:
autogenerate proposes dropping one that is missing.

## Config

Declare a service's config as a dataclass and load it at startup:

```python
import dataclasses

from monobase.config import load_config


@dataclasses.dataclass(frozen=True, kw_only=True)
class Config:
    db: str
    workers: int = 1
    log_level: str | None = None


config = load_config("config.toml", "inbox", Config, env_prefix="INBOX")
```

This reads the `[inbox]` table. A field can be `str`, `int`, `float`, `bool`,
another dataclass, `list[X]`, `dict[str, X]` or `X | None`. An unknown key, a
missing key without a default, or a wrong type raises `ConfigError`, which lists
every problem and never quotes a value, so it is safe to log.

With `env_prefix="INBOX"`, the environment variable `INBOX_DB` overrides `db`.
Only the table's own `str`, `int`, `float` and `bool` keys can be overridden, and
a `bool` must be `true` or `false`. A variable that names a table or an array
raises `ConfigError`, and a prefixed variable that matches no field is ignored.

On Kubernetes, a Service named `inbox` sets `INBOX_PORT=tcp://...` in the pods of
its namespace, which collides with a top-level `port` field. Choose another
prefix, or set `enableServiceLinks: false` in the pod spec.

## Saving a changed aggregate

SQLAlchemy Core doesn't track changes, so a repository that saves changed
aggregates needs its own method for it. A plain read followed by an `UPDATE`
loses a change that another transaction commits in between. There are two ways
to prevent that.

**Lock the row** when you read it, in the same unit of work as the update:

```python
async def get_for_update(self, id: str) -> Order | None:
    result = await self.connection.execute(
        sa.select(orders).where(orders.c.id == id).with_for_update()
    )
    ...
```

The second transaction waits, then reads the first one's result. Every unit of
work that changes the row has to read it this way: a plain `get` doesn't wait,
and its `UPDATE` overwrites the other change. To lock several rows, use one
statement with `.order_by(orders.c.id)`, so that two transactions take the
locks in the same order and don't deadlock on them.

**Check a version column** when you write:

```python
async def update(self, order: Order) -> None:
    result = await self.connection.execute(
        sa.update(orders)
        .where(orders.c.id == order.id, orders.c.version == order.version)
        .values(status=order.status, version=order.version + 1)
    )
    if result.rowcount != 1:
        raise OrderChanged(order.id)  # your own exception
```

The second transaction fails and has to run again in a new unit of work. Every
writer has to check and increment the version. Save an aggregate once per unit
of work: the example doesn't update `order.version`, so a second save of the
same object raises.

## Isolation level and retries

A unit of work runs at the engine's default isolation level, `READ COMMITTED`
on Postgres. For a stricter one, pass it an engine with that option:

```python
serializable = engine.execution_options(isolation_level="SERIALIZABLE")
```

Both engines share one connection pool. Don't use `AUTOCOMMIT`: each statement
then commits by itself, and nothing rolls back.

At `REPEATABLE READ` or `SERIALIZABLE`, Postgres aborts a transaction that
conflicts with another one, and the use case has to run again.
`retry_serialization` does that, and also covers deadlocks, which can happen at
any level:

```python
from monobase.uow import retry_serialization


async def place_order() -> None:
    async with OrderUnitOfWork(serializable) as uow:
        ...
        await uow.commit()


await retry_serialization(place_order)
```

It runs the function up to `attempts=3` times, with a short random wait in
between, and raises the last error. The function has to open its own unit of
work, and let SQLAlchemy's `DBAPIError` through: an error inside another
exception, your own or an `asyncio.TaskGroup`'s `ExceptionGroup`, isn't retried.
Neither is `OrderChanged` from the version check above. Anything the function
does outside the database is repeated on each run, so send messages through the
outbox. `SERIALIZABLE` only protects against other transactions that also run at
`SERIALIZABLE`.

The patterns in "Saving a changed aggregate" are described for
`READ COMMITTED`. At a stricter level the second transaction gets the
serialization failure instead: the locked read raises rather than returning
the first one's result, and the versioned `UPDATE` raises `DBAPIError` rather
than matching no row.

## Outbox

Bind an `OutboxRepository` in your unit of work and add rows before
`commit()`, so events commit with the state change:

```python
from monobase.outbox import OutboxRepository, outbox_table, run_relay

outbox = outbox_table(metadata, "orders")


class OrderUnitOfWork(SqlAlchemyUnitOfWork):
    @tp.override
    async def _bind(self) -> None:
        self.outbox = OutboxRepository(self.connection, outbox)

# inside `async with uow:`, before `await uow.commit()`:
await uow.outbox.add([{"event_id": ..., "event_type": "OrderPlaced",
                       "destination": "risk", "payload": json.dumps(...)}])

# at startup, with your own transport; keep the task referenced (the event
# loop holds tasks only weakly) and cancel it on shutdown:
relay = asyncio.create_task(run_relay(engine, outbox, deliver))
```

`deliver(row)` receives the row as a dict. A row is marked published once
`deliver` returns; raise from `deliver` to leave a row unpublished (e.g. an
unknown destination) and it is retried with backoff (capped at 60 s). Each
poll reads at most `batch_size=100` rows, and a `deliver` that runs past
`deliver_timeout=30.0` seconds counts as failed. Run one relay per outbox
table: a second relay on the same table delivers every row twice.

## SQLite

For a small service on one machine, or for tests without Docker. Depend on
`monobase[sqlite]`, which adds `aiosqlite`, and name a file in the DSN:

```python
engine = make_engine(
    "sqlite+aiosqlite:////var/lib/orders/orders.db",  # four slashes: absolute path
    execution_options={"schema_translate_map": {"orders": None}},
)
async with engine.begin() as conn:
    await conn.run_sync(metadata.create_all)
```

SQLite has no schemas, so `schema_translate_map` drops the one your tables
declare.

`make_engine` turns on WAL and foreign keys, and opens every transaction with
`BEGIN IMMEDIATE`. Transactions run one at a time, reads included, so a read
followed by a write loses no update. Keep them short: one that waits more than
5 seconds raises `OperationalError: database is locked`. Append `?timeout=30` to
the DSN to wait longer. `asyncio.timeout()` doesn't cut that wait short. WAL
doesn't work on a network filesystem.

`create_all` creates missing tables but never changes an existing one. To change
tables, use Alembic with the same `migrations/env.py` as on Postgres, and
metadata without a schema (`outbox_table(metadata, None)` for the outbox). A schema
raises `ValueError`, because autogenerate would propose creating every table again.
Postgres revisions that name a schema need separate ones for SQLite. If `create_all`
made the file, first run `alembic stamp` with the revision that matches its tables.

SQLite changes most columns by rebuilding the table, so autogenerate writes
`op.batch_alter_table`. `run_migrations_online` turns foreign keys off meanwhile,
because dropping the old table would delete the child rows of an
`ON DELETE CASCADE`. When you write a revision:

- Give every CHECK constraint a name. A rebuild drops an unnamed one, and
  `alembic check` doesn't notice.
- Restore the table's triggers, expression indexes and column collations. A rebuild
  drops them too. It also drops `AUTOINCREMENT`, unless you pass
  `table_kwargs={"sqlite_autoincrement": True}` to `op.batch_alter_table`. Even
  then, the counter restarts at the highest id left in the table.
- Restore the `ON DELETE` of a foreign key written on the column itself
  (`p_id INTEGER REFERENCES p(id) ON DELETE CASCADE`). A rebuild drops it. Tables
  that SQLAlchemy creates keep theirs.
- Don't change a column's type to a date or time in place, which is what
  autogenerate writes. The rebuild copies the values with a `CAST`, which turns
  `'2027-01-01 10:00:00'` into `2027`, and neither the upgrade nor `alembic check`
  notices. Add a new column, fill it with an `UPDATE`, drop the old column and
  rename the new one. Write the values exactly as SQLAlchemy stores them
  (`2027-01-01 10:00:00.000000`, `2027-01-01` or `10:00:00.000000`), because SQLite
  compares them as text: `day || ' 00:00:00.000000'` turns a date into a datetime,
  and `date(at)` does the reverse. If the column is in the primary key, move
  the key to the new column before you drop the old one, in an
  `op.batch_alter_table` of its own (`batch.create_primary_key`).
- Check the values before changing text to a number or a boolean. The `CAST` keeps
  only a leading number: `'12abc'` becomes `12`, and `'abc'` or `'true'` becomes `0`.
- Drop any view on the table first, and any trigger on another table that uses it,
  and recreate them afterwards. Otherwise the upgrade fails.
- Delete child rows yourself: cascades don't run.

All pending revisions run in one transaction. If a row is then left without its
parent, `run_migrations_online` raises `RuntimeError` and rolls them all back,
except what a revision committed itself, for example with `autocommit_block()`. It
raises as well, for any Alembic command that connects, if the database already had
such a row. Delete it or repair it first.

What differs from Postgres:

- `DateTime(timezone=True)` columns read back without a timezone, the outbox's
  `created_at` included. The offset is dropped, not converted, so write UTC, as
  the outbox does.
- `with_for_update()` does nothing, and isn't needed: transactions already run
  one at a time.
- `retry_serialization` never retries, because SQLite doesn't raise the errors it
  looks for.
- The outbox relay can't mark a row published while other transactions hold the
  lock for longer than the timeout, and then delivers it again.
- An in-memory database raises `ValueError`: units of work would share one
  connection or each see an empty database. Use a temporary file in tests.

See [`PACKAGING.md`](PACKAGING.md), [`RELEASING.md`](RELEASING.md) and
[`CHANGELOG.md`](CHANGELOG.md). MIT licensed.
