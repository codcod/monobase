import dataclasses
import logging
import time

import pytest

from monobase.config import ConfigError, load_config, read_config, setup_logging


@dataclasses.dataclass(frozen=True, kw_only=True)
class Upstream:
    host: str
    port: int = 80


@dataclasses.dataclass(frozen=True, kw_only=True)
class Config:
    db: str
    workers: int = 1
    ratio: float = 1.0
    debug: bool = False
    token: str | None = None
    allow: list[str] = dataclasses.field(default_factory=list)
    upstreams: dict[str, Upstream] = dataclasses.field(default_factory=dict)


@pytest.fixture
def config_file(tmp_path):
    def write(text: str) -> str:
        path = tmp_path / "config.toml"
        path.write_text(text)
        return str(path)

    return write


def test_read_config_parses_toml(tmp_path):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[inbox]\ndb = "x"\nlog_level = "DEBUG"\n')

    config = read_config(str(config_file))

    assert config == {"inbox": {"db": "x", "log_level": "DEBUG"}}


def test_setup_logging_accepts_level_name():
    setup_logging("DEBUG")

    assert logging.getLogger().getEffectiveLevel() == logging.DEBUG


def test_setup_logging_none_falls_back_to_warning():
    setup_logging(None)

    assert logging.getLogger().getEffectiveLevel() == logging.WARNING


def test_setup_logging_unknown_name_falls_back_to_warning():
    setup_logging("CHATTY")

    assert logging.getLogger().getEffectiveLevel() == logging.WARNING


def test_load_config_builds_the_dataclass(config_file):
    path = config_file(
        """
        [inbox]
        db = "x"
        ratio = 2
        allow = ["a", "b"]
        [inbox.upstreams.sms]
        host = "h"
        [other]
        ignored = true
        """
    )

    config = load_config(path, "inbox", Config)

    assert config == Config(
        db="x", ratio=2.0, allow=["a", "b"], upstreams={"sms": Upstream(host="h")}
    )
    assert type(config.ratio) is float


def test_load_config_lists_every_problem_without_values(config_file):
    path = config_file(
        """
        [inbox]
        wrokers = 4
        workers = true
        ratio = "s3cret"
        token = 12345
        allow = ["a", 1]
        [inbox.upstreams.sms]
        port = "80"
        """
    )

    with pytest.raises(ConfigError) as error:
        load_config(path, "inbox", Config)

    assert str(error.value).splitlines() == [
        "unknown key inbox.wrokers",
        "inbox.db is required",
        "invalid inbox.workers: not int",
        "invalid inbox.ratio: not float",
        "invalid inbox.token: not str",
        "invalid inbox.allow[1]: not str",
        "inbox.upstreams.sms.host is required",
        "invalid inbox.upstreams.sms.port: not int",
    ]


def test_load_config_takes_overrides_from_the_environment(config_file, monkeypatch):
    path = config_file('[inbox]\nworkers = 1\ntoken = "file"\n')
    for name, value in {
        "INBOX_DB": "env",
        "INBOX_WORKERS": "4",
        "INBOX_RATIO": "0.5",
        "INBOX_DEBUG": "true",
        "INBOX_TOKEN": "env",
        "INBOX_SERVICE_HOST": "10.0.0.1",  # matches no field: ignored
    }.items():
        monkeypatch.setenv(name, value)

    config = load_config(path, "inbox", Config, env_prefix="INBOX")

    assert config == Config(db="env", workers=4, ratio=0.5, debug=True, token="env")


def test_load_config_ignores_the_environment_without_a_prefix(config_file, monkeypatch):
    monkeypatch.setenv("INBOX_DB", "env")

    assert load_config(config_file('[inbox]\ndb = "x"\n'), "inbox", Config).db == "x"


def test_load_config_reports_bad_environment_values(config_file, monkeypatch):
    monkeypatch.setenv("INBOX_WORKERS", "s3cret")
    monkeypatch.setenv("INBOX_DEBUG", "1")
    monkeypatch.setenv("INBOX_ALLOW", "a,b")

    with pytest.raises(ConfigError) as error:
        load_config(config_file("[inbox]\n"), "inbox", Config, env_prefix="INBOX")

    assert str(error.value).splitlines() == [
        "invalid INBOX_WORKERS: not int",
        "invalid INBOX_DEBUG: not bool",
        "invalid INBOX_ALLOW: allow can only be set in the file",
        "inbox.db is required",
    ]


@pytest.mark.parametrize("text", ["", "inbox = 1\n"])
def test_load_config_without_the_table_raises(config_file, text):
    with pytest.raises(ConfigError, match=r"no \[inbox\] table"):
        load_config(config_file(text), "inbox", Config)


def test_setup_logging_writes_iso_8601_in_utc():
    setup_logging("INFO")

    [handler] = logging.getLogger().handlers
    record = logging.LogRecord("n", logging.INFO, "relay.py", 1, "hi", None, None)
    record.created = 0.0
    assert handler.format(record) == "1970-01-01T00:00:00Z [relay] hi"
    assert handler.formatter is not None
    assert handler.formatter.converter is time.gmtime


def test_setup_logging_leaves_other_formatters_alone():
    setup_logging("INFO")

    assert logging.Formatter().converter is time.localtime
