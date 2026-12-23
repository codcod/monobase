import pathlib

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from monobase import migrations

pytestmark = pytest.mark.integration

ENV = """
import sqlalchemy as sa
from alembic import context
from monobase.migrations import run_migrations_online

attrs = context.config.attributes
metadata = sa.MetaData(schema=attrs["schema"])
sa.Table("things", metadata, sa.Column("id", sa.Integer))
run_migrations_online(metadata, attrs["dsn"])
"""

REVISION = """
import sqlalchemy as sa
from alembic import op

revision = "{revision}"
down_revision = None


def upgrade():
    op.create_table("things", sa.Column("id", sa.Integer), schema="{schema}")
"""


def upgrade(path: pathlib.Path, dsn: str, schema: str) -> Config:
    """Run `alembic upgrade head` for a one-revision service owning `schema`."""
    script = path / schema
    (script / "versions").mkdir(parents=True)
    (script / "env.py").write_text(ENV)
    (script / "versions" / "first.py").write_text(
        REVISION.format(revision=f"{schema}_1", schema=schema)
    )
    config = Config()
    config.set_main_option("script_location", str(script))
    config.attributes.update(dsn=dsn, schema=schema)
    command.upgrade(config, "head")
    # Again, as on every redeploy: the schema already exists.
    command.upgrade(config, "head")
    return config


@pytest.fixture
async def schemas(engine: AsyncEngine):
    """Names of two schemas that don't exist yet, dropped after the test."""
    names = ("mig_a", "mig_b")
    yield names
    async with engine.begin() as conn:
        for name in names:
            await conn.execute(sa.schema.DropSchema(name, cascade=True, if_exists=True))


@pytest.fixture
def migrated(tmp_path, dsn, schemas, monkeypatch):
    # Sync fixture: run_migrations_online calls asyncio.run itself, which
    # can't be nested in an async test's running loop.
    engines = []
    make_engine = migrations.make_engine

    def spy(url):
        engines.append(make_engine(url))
        return engines[-1]

    monkeypatch.setattr(migrations, "make_engine", spy)
    configs = {schema: upgrade(tmp_path, dsn, schema) for schema in schemas}
    # Each run disposed its engine, so no connection is left in a pool.
    assert engines and not any(e.pool.checkedin() for e in engines)
    return configs


async def test_each_schema_keeps_its_own_version_table(engine, migrated):
    async with engine.connect() as conn:
        tables = await conn.execute(
            sa.text(
                "SELECT table_schema, table_name FROM information_schema.tables"
                " WHERE table_name IN ('things', 'alembic_version')"
            )
        )
        found = {tuple(row) for row in tables}
        versions = {
            s: (await conn.scalars(sa.text(f"SELECT * FROM {s}.alembic_version"))).all()
            for s in migrated
        }

    assert found == {
        (s, t) for s in ("mig_a", "mig_b") for t in ("things", "alembic_version")
    }
    assert versions == {"mig_a": ["mig_a_1"], "mig_b": ["mig_b_1"]}


@pytest.mark.parametrize("search_path", ["public", "mig_a"])
def test_check_sees_only_the_services_own_tables(migrated, monkeypatch, search_path):
    settings = {"server_settings": {"search_path": search_path}}
    monkeypatch.setattr(
        migrations,
        "make_engine",
        lambda dsn: create_async_engine(dsn, connect_args=settings),
    )
    for config in migrated.values():
        command.check(config)  # raises if it finds a change
