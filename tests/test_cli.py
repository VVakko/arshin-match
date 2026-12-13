"""Tests for the argparse front-end and the ``doctor`` command.

No network and no database: the ClickHouse client is replaced with a fake,
the settings are injected with a temporary data directory, and the module
commands are exercised only up to their first local check.
"""

import json
from importlib.util import find_spec

import pytest

from arshin_match import cli
from arshin_match.ch import ClickHouseError
from arshin_match.config import ConfigError, load_settings

ALL_TABLES = ("poverki", "grsi", "billing", "poverki_new", "electro", "last_poverka")


class FakeClient:
    """Stands in for ClickHouseClient inside doctor."""

    def __init__(self, *, tables=ALL_TABLES, connect_error=None, query_error=None):
        self.tables = list(tables)
        self.connect_error = connect_error
        self.query_error = query_error

    def server_info(self):
        if self.connect_error:
            raise ClickHouseError(self.connect_error)
        return "26.8.54.12"

    def query(self, sql, fmt=None):
        if self.query_error:
            raise ClickHouseError(self.query_error)
        return ("\n".join(self.tables) + "\n").encode()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    """Settings with a temporary data dir; the real environment is ignored."""
    settings = load_settings(
        environ={
            "ARSHIN_CH_URL": "http://db.test:8123/",
            "ARSHIN_DATA_DIR": str(tmp_path),
        }
    )
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    return settings


def use_client(monkeypatch, fake):
    monkeypatch.setattr(cli, "ClickHouseClient", lambda settings, *a, **k: fake)


# -- parser ------------------------------------------------------------------------


def test_every_command_parses():
    parser = cli.build_parser()
    for name, _, _ in [("doctor", None, None), *cli.SUBCOMMANDS]:
        args = parser.parse_args([name])
        assert args.command == name
        assert callable(args.handler)


def test_module_flags_are_mounted():
    parser = cli.build_parser()
    args = parser.parse_args(["download", "--dry-run", "--json", "--verbose"])
    assert args.dry_run and args.json and args.verbose
    args = parser.parse_args(["load", "--dataset", "ds", "--reset", "--verbose"])
    assert args.dataset == "ds" and args.reset and args.verbose


def test_no_command_prints_help(capsys):
    assert cli.main([]) == 2
    assert "usage: arshin-match" in capsys.readouterr().err


def test_version_flag():
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--version"])
    assert exit_info.value.code == 0


def test_stub_command_reports_not_implemented(capsys):
    missing = [
        name
        for name, module_name, _ in cli.SUBCOMMANDS
        if find_spec(module_name) is None
    ]
    if not missing:
        pytest.skip("all subcommand modules are implemented")
    assert cli.main([missing[0]]) == 2
    assert "not implemented" in capsys.readouterr().err


def test_config_error_exits_2(capsys, monkeypatch):
    def boom(**kwargs):
        raise ConfigError("ARSHIN_WORKERS must be an integer, got 'x'")

    monkeypatch.setattr(cli, "load_settings", boom)
    assert cli.main(["doctor"]) == 2
    assert "ARSHIN_WORKERS" in capsys.readouterr().err


def test_handler_error_exits_1_and_verbose_raises(monkeypatch):
    def boom(args, settings=None):
        raise ClickHouseError("boom")

    monkeypatch.setattr(cli, "run_doctor", boom)
    assert cli.main(["doctor"]) == 1
    with pytest.raises(ClickHouseError):
        cli.main(["doctor", "--verbose"])


def test_mounted_command_reports_its_own_error(tmp_path, capsys):
    # load runs for real and fails locally before touching the database.
    assert cli.main(["load", "--dataset", str(tmp_path / "missing")]) == 1
    assert "dataset directory not found" in capsys.readouterr().err


# -- doctor --------------------------------------------------------------------------


def test_doctor_ok_json(settings, monkeypatch, capsys):
    use_client(monkeypatch, FakeClient())
    monkeypatch.setattr(cli, "MIN_FREE_BYTES", 1)
    assert cli.main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    names = [check["name"] for check in report["checks"]]
    assert names == ["connectivity", "version", "schema", "disk"]
    assert all(check["status"] == "ok" for check in report["checks"])
    version = next(c for c in report["checks"] if c["name"] == "version")
    assert version["detail"] == "26.8.54.12"


def test_doctor_ok_text(settings, monkeypatch, capsys):
    use_client(monkeypatch, FakeClient())
    monkeypatch.setattr(cli, "MIN_FREE_BYTES", 1)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "connectivity  ok" in out
    assert "doctor: all checks passed" in out


def test_doctor_warn_text_summary(settings, monkeypatch, capsys):
    use_client(monkeypatch, FakeClient(tables=[]))
    monkeypatch.setattr(cli, "MIN_FREE_BYTES", 1)
    assert cli.main(["doctor"]) == 0
    assert "doctor: warnings, see above" in capsys.readouterr().out


def test_doctor_connect_failure_fails(settings, monkeypatch, capsys):
    use_client(monkeypatch, FakeClient(connect_error="ClickHouse unreachable"))
    assert cli.main(["doctor", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert report["checks"] == [
        {"name": "connectivity", "status": "fail", "detail": "ClickHouse unreachable"}
    ]


def test_doctor_schema_query_failure_fails(settings, monkeypatch, capsys):
    use_client(monkeypatch, FakeClient(query_error="missing grants"))
    assert cli.main(["doctor", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    schema = next(c for c in report["checks"] if c["name"] == "schema")
    assert schema["status"] == "fail"


def test_doctor_missing_schema_only_warns(settings, monkeypatch, capsys):
    # a fresh database before the first load is a legitimate state
    use_client(monkeypatch, FakeClient(tables=[]))
    monkeypatch.setattr(cli, "MIN_FREE_BYTES", 1)
    assert cli.main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    schema = next(c for c in report["checks"] if c["name"] == "schema")
    assert schema["status"] == "warn"
    assert "poverki" in schema["detail"]


def test_doctor_partial_schema_warns(settings, monkeypatch, capsys):
    use_client(monkeypatch, FakeClient(tables=["poverki", "billing"]))
    monkeypatch.setattr(cli, "MIN_FREE_BYTES", 1)
    assert cli.main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    schema = next(c for c in report["checks"] if c["name"] == "schema")
    assert schema["status"] == "warn"
    assert "grsi" in schema["detail"] and "poverki_new" in schema["detail"]


def test_doctor_low_disk_warns(settings, monkeypatch, capsys):
    use_client(monkeypatch, FakeClient())
    monkeypatch.setattr(cli, "MIN_FREE_BYTES", 2**62)
    assert cli.main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    disk = next(c for c in report["checks"] if c["name"] == "disk")
    assert disk["status"] == "warn"


def test_data_dir_free_walks_up_to_existing_ancestor(tmp_path):
    path, free = cli._data_dir_free(tmp_path / "not" / "created" / "yet")
    assert path == tmp_path
    assert free > 0
