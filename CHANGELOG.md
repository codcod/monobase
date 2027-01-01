# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), following
[Semantic Versioning](https://semver.org/) (see [`RELEASING.md`](RELEASING.md)).

## [Unreleased]

## [0.4.0] - 2027-01-01

### Added

- `monobase.migrations`: `run_migrations_online` runs on SQLite, for metadata
  without a schema. It keeps the child rows of a table that Alembic rebuilds, and
  rolls back an upgrade that leaves a row without its parent.

### Changed

- `monobase.outbox`: `outbox_table` accepts `None` as the schema, for SQLite.

## [0.3.0] - 2026-12-31

### Added

- `monobase.db`: `make_engine` supports a SQLite file, with the new
  `monobase[sqlite]` extra: WAL, foreign keys on, and transactions that run one at
  a time, so a read followed by a write loses no update. It passes keyword options
  to `create_async_engine`.

### Changed

- `monobase.db`: `make_engine` raises `ValueError` for an in-memory SQLite database.
- `monobase.migrations`: `run_migrations_online` raises `ValueError` on SQLite,
  instead of a syntax error on `CREATE SCHEMA`.

## [0.2.0] - 2026-12-26

### Breaking

- `monobase.uow`: `SqlAlchemyUnitOfWork.commit()` closes the connection, so a
  later statement in the same block raises `ResourceClosedError`. Before, a late
  write was silently rolled back and a late read worked.

### Added

- `monobase.uow`: `SqlAlchemyUnitOfWork._bind`, a hook for constructing
  repositories. Move wiring there from an overridden `__aenter__`, which still
  leaks the connection if the wiring raises.
- `monobase.repository`: `AbstractRepository[T, K = str]` takes the type of the
  key as an optional second parameter.
- `monobase.config`: `load_config` reads one table of a TOML file into a
  dataclass, takes overrides from environment variables, and raises `ConfigError`
  listing every unknown key, missing key and wrong type.
- `monobase.uow`: `retry_serialization` reruns a use case that Postgres aborted
  with a serialization failure or a deadlock.

### Changed

- `monobase.config`: `setup_logging` writes timestamps as `2026-12-24T09:30:00Z`
  instead of `12/24/2026 09:30:00 UTC`. Update anything that parses them.

### Fixed

- `monobase.uow`: `SqlAlchemyUnitOfWork` closes its connection when starting or
  rolling back raises.
- `monobase.migrations`: autogenerate and `alembic check` see the tables already
  in the service's schema, and no longer propose creating them again or dropping
  `alembic_version`. A table in the schema that `target_metadata` doesn't declare
  is now proposed for removal.
- `monobase.config`: `setup_logging` no longer switches every other formatter in
  the process to UTC.

## [0.1.0] - 2026-09-27

### Added

- `monobase.repository`: `AbstractRepository[T]`.
- `monobase.uow`: `AbstractUnitOfWork`, `SqlAlchemyUnitOfWork`.
- `monobase.db`: `make_engine(dsn)`.
- `monobase.migrations`: `run_migrations_online(target_metadata, dsn)`,
  keeping `alembic_version` in the target schema.
- `monobase.config`: `read_config(path)`, `setup_logging(level)`.
- `monobase.outbox`: `outbox_table(metadata, schema)`, `OutboxRow`,
  `OutboxRepository` (bound by a service's unit of work) and
  `run_relay(engine, table, deliver)`, which delivers at-least-once: a row is
  marked published only after `deliver` returns, and a failing row doesn't
  block the rest. It reads at most `batch_size` rows per poll, times out a
  hung `deliver` after `deliver_timeout`, backs off a failing row in memory
  (capped at 60 s), and logs a failed mark separately; run one relay per
  outbox table.
