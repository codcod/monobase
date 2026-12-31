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
    same way, passing its own `target_metadata` (one schema) and its own
    DSN. `context` is alembic's own global, the same singleton every
    `env.py` already imports. Postgres only: SQLite has no schemas.
    """
    if sa.make_url(dsn).get_backend_name() == "sqlite":
        raise ValueError(
            "run_migrations_online is for Postgres only; "
            "on SQLite, create the tables with metadata.create_all"
        )
    engine = make_engine(dsn)
    asyncio.run(_run_async_migrations(engine, target_metadata))
