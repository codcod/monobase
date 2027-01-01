import asyncio

import sqlalchemy as sa
from alembic import context
from sqlalchemy.ext.asyncio import AsyncEngine

from .db import make_engine


def _do_run_migrations(connection: sa.Connection, target_metadata: sa.MetaData) -> None:
    # Services may share one physical database, so each service's migration
    # history has to live in its own schema's alembic_version table —
    # otherwise every service fights over the same public.alembic_version
    # row and stamps each other's revisions.
    #
    # Autogenerate has to read that schema and no other. Alembic calls the
    # connection's default schema `None`, so a role whose search_path starts
    # with the service's schema would hide it from the filter: with no default,
    # every schema goes by its name.
    connection.dialect.default_schema_name = None
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table_schema=target_metadata.schema,
        include_schemas=True,
        include_name=lambda name, type_, _: (
            type_ != "schema" or name == target_metadata.schema
        ),
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_sqlite_migrations(
    connection: sa.Connection, target_metadata: sa.MetaData
) -> None:
    # SQLite changes most columns by rebuilding the table. With foreign keys on,
    # dropping the old table deletes the child rows of an ON DELETE CASCADE. The
    # pragma does nothing inside a transaction, and `connection.execute` would
    # begin one, so this goes through the driver's connection.
    cursor = connection.connection.cursor()
    cursor.execute("PRAGMA foreign_keys = OFF")
    cursor.close()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
        # One transaction for all revisions, so that the check below can undo them.
        transactional_ddl=True,
    )
    with context.begin_transaction():
        context.run_migrations()
        broken = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        if broken:
            raise RuntimeError(
                "rows reference a missing parent, as (table, rowid, parent, key): "
                f"{broken[:10]}"
            )


async def _run_async_sqlite_migrations(
    engine: AsyncEngine, target_metadata: sa.MetaData
) -> None:
    async with engine.connect() as connection:
        await connection.run_sync(_do_run_sqlite_migrations, target_metadata)
    await engine.dispose()


async def _run_async_migrations(
    engine: AsyncEngine, target_metadata: sa.MetaData
) -> None:
    assert target_metadata.schema is not None, "target_metadata needs a schema"

    async with engine.connect() as connection:
        # The schema has to exist before alembic can even check its
        # version table inside that schema — the first migration's own
        # CREATE SCHEMA runs too late for that first check.
        _ = await connection.execute(
            sa.schema.CreateSchema(target_metadata.schema, if_not_exists=True)
        )
        await connection.commit()
        await connection.run_sync(_do_run_migrations, target_metadata)
    await engine.dispose()


def run_migrations_online(target_metadata: sa.MetaData, dsn: str) -> None:
    """
    Standard Alembic `env.py` online-mode entry point for an async
    SQLAlchemy engine. Every service's `migrations/env.py` calls this the
    same way, passing its own `target_metadata` (one schema, or none on
    SQLite) and its own DSN. `context` is alembic's own global, the same
    singleton every `env.py` already imports.

    On SQLite, all revisions run in one transaction with foreign keys off.
    A row left without its parent raises `RuntimeError` and rolls back all
    but what a revision committed itself.
    """
    run = _run_async_migrations
    if sa.make_url(dsn).get_backend_name() == "sqlite":
        schemas = [table.schema for table in target_metadata.tables.values()]
        if any(schema is not None for schema in [target_metadata.schema, *schemas]):
            raise ValueError("SQLite has no schemas; target_metadata declares one")
        run = _run_async_sqlite_migrations
    engine = make_engine(dsn)
    asyncio.run(run(engine, target_metadata))
