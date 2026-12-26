import dataclasses
import logging
import os
import time
import tomllib
import typing as tp

if tp.TYPE_CHECKING:
    from _typeshed import DataclassInstance


def read_config(path: str) -> dict[str, tp.Any]:
    """
    Read a TOML configuration file. Each service declares its own TypedDict
    over the result.
    """
    with open(path, "rb") as f:
        return tomllib.load(f)


class ConfigError(ValueError):
    """Every problem found in a service's config, one per line."""


def load_config[C: DataclassInstance](
    path: str, table: str, cls: type[C], env_prefix: str | None = None
) -> C:
    """
    Read `[table]` of the TOML file at `path` into the dataclass `cls`; other
    tables are ignored. Fields may be `str`, `int`, `float`, `bool`, another
    dataclass, `list[X]`, `dict[str, X]` or `X | None`.

    With `env_prefix="INBOX"`, the environment variable `INBOX_DB` overrides
    the key `db`. Only the table's own scalar keys can be overridden.

    An unknown key, a missing required key or a wrong type raises
    `ConfigError`, which lists all of them and never quotes a value.
    """
    data = read_config(path).get(table)
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: no [{table}] table")
    problems: list[str] = []
    if env_prefix is not None:
        data = data | _read_env(cls, env_prefix, problems)
    config = _build(cls, data, table, problems)
    if problems:
        raise ConfigError("\n".join(problems))
    return config


_FROM_ENV: dict[tp.Any, tp.Callable[[str], tp.Any]] = {
    str: str,
    int: int,
    float: float,
    bool: {"true": True, "false": False}.__getitem__,
}


def _read_env(cls: type, prefix: str, problems: list[str]) -> dict[str, tp.Any]:
    # Prefixed variables that match no field are ignored: Kubernetes sets
    # INBOX_SERVICE_HOST and the like for a service named inbox.
    values: dict[str, tp.Any] = {}
    for key, declared in tp.get_type_hints(cls).items():
        name = f"{prefix}_{key}".upper()
        if name not in os.environ:
            continue
        hint = _not_none(declared)
        if hint not in _FROM_ENV:
            problems.append(f"invalid {name}: {key} can only be set in the file")
            continue
        try:
            values[key] = _FROM_ENV[hint](os.environ[name])
        except (KeyError, ValueError):
            problems.append(f"invalid {name}: not {_describe(hint)}")
    return values


def _build(cls: tp.Any, data: dict[str, tp.Any], path: str, problems: list[str]):
    """`cls` built from `data`. Once there are problems, the result is unused."""
    fields = {f.name: f for f in dataclasses.fields(cls)}
    problems += [f"unknown key {path}.{k}" for k in data if k not in fields]
    problems += [
        f"{path}.{f.name} is required"
        for f in fields.values()
        if f.name not in data
        and f.default is dataclasses.MISSING
        and f.default_factory is dataclasses.MISSING
    ]
    hints = tp.get_type_hints(cls)
    values = {
        k: _check(hints[k], v, f"{path}.{k}", problems)
        for k, v in data.items()
        if k in fields
    }
    return None if problems else cls(**values)


def _check(hint: tp.Any, value: tp.Any, key: str, problems: list[str]) -> tp.Any:
    hint = _not_none(hint)
    if dataclasses.is_dataclass(hint) and isinstance(value, dict):
        return _build(hint, value, key, problems)
    if tp.get_origin(hint) is dict and isinstance(value, dict):
        item = tp.get_args(hint)[1]
        return {k: _check(item, v, f"{key}.{k}", problems) for k, v in value.items()}
    if tp.get_origin(hint) is list and isinstance(value, list):
        [item] = tp.get_args(hint)
        return [_check(item, v, f"{key}[{i}]", problems) for i, v in enumerate(value)]
    # type(), not isinstance(): a bool is also an int
    if type(value) is hint:
        return value
    if hint is float and type(value) is int:
        return float(value)
    problems.append(f"invalid {key}: not {_describe(hint)}")
    return None


def _not_none(hint: tp.Any) -> tp.Any:
    """`X` for `X | None`: TOML has no null, so a key that is set is an X."""
    if type(None) not in tp.get_args(hint):
        return hint
    [hint] = [arg for arg in tp.get_args(hint) if arg is not type(None)]
    return hint


def _describe(hint: tp.Any) -> str:
    if dataclasses.is_dataclass(hint) or tp.get_origin(hint) is dict:
        return "a table"
    return "an array" if tp.get_origin(hint) is list else hint.__name__


def setup_logging(level: str | None = "WARNING") -> None:
    """
    Setup logging for an application. An unknown or missing level name
    falls back to WARNING.
    """
    # UTC, not local time — containers shouldn't need a timezone package
    # just to log, and logs from every service line up on one clock.
    formatter = logging.Formatter(
        "%(asctime)s [%(module)s] %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ"
    )
    # Set on this formatter only: on the class it would change every formatter
    # in the process.
    formatter.converter = time.gmtime
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logging.basicConfig(
        level=logging.getLevelNamesMapping().get(level or "WARNING", logging.WARNING),
        handlers=[handler],
        # Without force=True this is a no-op whenever the root logger
        # already has handlers (e.g. under pytest, or any host process
        # that configured logging first).
        force=True,
    )
