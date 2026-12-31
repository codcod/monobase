from sqlalchemy.ext.asyncio import AsyncEngine

from monobase.db import make_engine


def test_make_engine_returns_async_engine_without_connecting():
    engine = make_engine("postgresql+asyncpg://app:app@localhost/app")

    assert isinstance(engine, AsyncEngine)


def test_make_engine_passes_options_on():
    engine = make_engine(
        "postgresql+asyncpg://app:app@localhost/app", hide_parameters=True
    )

    assert engine.sync_engine.hide_parameters
