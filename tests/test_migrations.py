import pytest
import sqlalchemy as sa

from monobase import migrations


def test_metadata_without_schema_is_rejected():
    with pytest.raises(AssertionError, match="needs a schema"):
        migrations.run_migrations_online(
            sa.MetaData(), "postgresql+asyncpg://app:app@localhost/app"
        )
