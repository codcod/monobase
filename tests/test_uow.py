import asyncio
import typing as tp

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncTransaction

from monobase.uow import (
    AbstractUnitOfWork,
    SqlAlchemyUnitOfWork,
    retry_serialization,
)


class FakeTransaction(AsyncTransaction):
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    @tp.override
    async def start(self, is_ctxmanager: bool = False) -> AsyncTransaction:
        return self

    @tp.override
    async def commit(self) -> None:
        self.committed = True

    @tp.override
    async def rollback(self) -> None:
        self.rolled_back = True


class FakeConnection(AsyncConnection):
    def __init__(self) -> None:
        self._closed = False
        self.transaction = FakeTransaction()

    @tp.override
    async def start(self, is_ctxmanager: bool = False) -> AsyncConnection:
        return self

    @tp.override
    def begin(self) -> AsyncTransaction:
        return self.transaction

    @tp.override
    async def close(self) -> None:
        self._closed = True

    @property
    @tp.override
    def closed(self) -> bool:
        return self._closed


class FakeEngine(AsyncEngine):
    def __init__(self) -> None:
        self.connection = FakeConnection()

    @tp.override
    def connect(self) -> AsyncConnection:
        return self.connection


async def test_exiting_without_commit_rolls_back():
    engine = FakeEngine()
    uow = SqlAlchemyUnitOfWork(engine)
    async with uow:
        pass

    assert not engine.connection.transaction.committed
    assert engine.connection.transaction.rolled_back
    assert uow.connection.closed


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
@pytest.mark.parametrize("step", ["begin", "_bind"])
async def test_failing_to_start_closes_the_connection(monkeypatch, step, error):
    async def fail() -> None:
        raise error

    engine = FakeEngine()
    uow = SqlAlchemyUnitOfWork(engine)
    target = engine.connection if step == "begin" else uow
    monkeypatch.setattr(target, step, fail)
    with pytest.raises(error):
        async with uow:
            pass

    assert uow.connection.closed


async def test_failing_to_roll_back_closes_the_connection(monkeypatch):
    async def fail() -> None:
        raise RuntimeError("boom")

    uow = SqlAlchemyUnitOfWork(FakeEngine())
    with pytest.raises(RuntimeError, match="boom"):
        async with uow:
            monkeypatch.setattr(uow.transaction, "rollback", fail)

    assert uow.connection.closed


async def test_commit_closes_the_connection():
    engine = FakeEngine()
    uow = SqlAlchemyUnitOfWork(engine)
    async with uow:
        await uow.commit()
        assert engine.connection.transaction.committed
        assert uow.connection.closed


async def test_rollback_after_commit_is_not_attempted_again():
    # e.g. an unrelated cleanup path calling rollback() defensively
    engine = FakeEngine()
    uow = SqlAlchemyUnitOfWork(engine)
    async with uow:
        await uow.commit()
        await uow.rollback()

    assert not engine.connection.transaction.rolled_back


def test_abstract_unit_of_work_cannot_be_instantiated():
    with pytest.raises(TypeError):
        AbstractUnitOfWork()  # ty: ignore[abstract-class-instantiation]


class DriverError(Exception):
    def __init__(self, sqlstate: str) -> None:
        self.sqlstate = sqlstate


class FailingUseCase:
    """Raises a database error with `sqlstate` on its first `failures` runs."""

    def __init__(self, sqlstate: str, failures: int) -> None:
        self.sqlstate = sqlstate
        self.failures = failures
        self.runs = 0

    async def __call__(self) -> str:
        self.runs += 1
        if self.runs > self.failures:
            return "done"
        raise DBAPIError("COMMIT", None, DriverError(self.sqlstate))


@pytest.mark.parametrize("sqlstate", ["40001", "40P01"])
async def test_retry_serialization_runs_an_aborted_use_case_again(sqlstate):
    use_case = FailingUseCase(sqlstate, failures=2)

    assert await retry_serialization(use_case) == "done"
    assert use_case.runs == 3


async def test_retry_serialization_raises_after_the_last_attempt():
    use_case = FailingUseCase("40001", failures=2)

    with pytest.raises(DBAPIError):
        await retry_serialization(use_case, attempts=2)
    assert use_case.runs == 2


async def test_retry_serialization_does_not_retry_other_errors():
    use_case = FailingUseCase("23505", failures=1)  # unique_violation

    with pytest.raises(DBAPIError):
        await retry_serialization(use_case)
    assert use_case.runs == 1
