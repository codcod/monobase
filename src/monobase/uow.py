import abc
import asyncio
import collections.abc as cabc
import random
import typing as tp

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncTransaction


class AbstractUnitOfWork(abc.ABC):
    """
    One business transaction: `async with uow: ...; await uow.commit()`.
    Exiting the block without calling `commit()` — whether the body raised
    or just forgot — rolls back, same as the book's UoW: correctness doesn't
    depend on every caller remembering to handle the failure path.
    """

    async def __aenter__(self) -> tp.Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.rollback()

    @abc.abstractmethod
    async def commit(self) -> None: ...

    @abc.abstractmethod
    async def rollback(self) -> None: ...


class SqlAlchemyUnitOfWork(AbstractUnitOfWork):
    """
    Owns one `AsyncConnection` + transaction for the lifetime of the `async
    with` block. Service-specific subclasses override `_bind` to construct
    their repositories on `self.connection` — the book's per-context
    `SqlAlchemyUnitOfWork.__enter__` attaching `self.batches = ...`. Wiring
    that raises in an overridden `__aenter__` instead leaks the connection.
    `commit()` closes the connection, so any later statement raises.
    """

    engine: AsyncEngine
    connection: AsyncConnection
    transaction: AsyncTransaction
    _committed: bool

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    @tp.override
    async def __aenter__(self) -> tp.Self:
        self.connection = await self.engine.connect()
        # Python skips `__aexit__` when `__aenter__` raises, so close here.
        # BaseException: a cancelled task must return its connection too.
        try:
            self.transaction = await self.connection.begin()
            self._committed = False
            await self._bind()
            return await super().__aenter__()
        except BaseException:
            await self.connection.close()
            raise

    async def _bind(self) -> None:
        """Construct repositories on `self.connection`; a no-op by default."""

    @tp.override
    async def __aexit__(self, *exc: object) -> None:
        try:
            await super().__aexit__(*exc)
        finally:
            await self.connection.close()

    @tp.override
    async def commit(self) -> None:
        await self.transaction.commit()
        self._committed = True
        # Left open, the connection would begin a new transaction on the next
        # statement, and leaving the block would silently roll it back.
        await self.connection.close()

    @tp.override
    async def rollback(self) -> None:
        # A transaction already committed can't be rolled back too — only
        # roll back if `commit()` was never reached (exception or a caller
        # that just forgot).
        if not self._committed:
            await self.transaction.rollback()


async def retry_serialization[R](
    fn: cabc.Callable[[], cabc.Awaitable[R]], attempts: int = 3
) -> R:
    """
    Await `fn()`, and run it again when Postgres aborts its transaction with a
    serialization failure or a deadlock, up to `attempts` runs in total. `fn`
    must open a new unit of work each time: the aborted transaction is gone.
    Any other error, and the last run's, propagates.
    """
    attempt = 1
    while True:
        try:
            return await fn()
        except DBAPIError as exc:
            # serialization_failure, deadlock_detected
            retryable = getattr(exc.orig, "sqlstate", None) in {"40001", "40P01"}
            if not retryable or attempt >= attempts:
                raise
        # Random, so that transactions that collided don't collide again.
        await asyncio.sleep(random.uniform(0, min(1.0, 0.05 * 2**attempt)))
        attempt += 1
