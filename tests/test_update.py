"""Tests for the ``update`` orchestrator: no network, no database.

The four stages are replaced with fakes (``Downloader``, ``convert``,
``load_dataset``, ``doctor_checks``); the tests only exercise the chaining,
the per-stage report and the exit codes.
"""

import json
from pathlib import Path

import pytest

from arshin_match import cli, update
from arshin_match.config import load_settings
from arshin_match.download import DownloadError, ExportFile
from arshin_match.load import LoadError

SNAPSHOT = ExportFile(
    kind="snapshot",
    id="20261201",
    filename="poverki.snapshot.20261201.csv.zip",
    size=10,
)


@pytest.fixture
def settings(tmp_path):
    """Settings with a temporary data dir; the real environment is ignored."""
    return load_settings(
        environ={
            "ARSHIN_CH_URL": "http://db.test:8123/",
            "ARSHIN_DATA_DIR": str(tmp_path),
        }
    )


def parse(argv):
    return cli.build_parser().parse_args(argv)


def plan_details(capsys) -> dict:
    """Stage name -> detail from the last JSON report on stdout."""
    report = json.loads(capsys.readouterr().out)
    return {s["stage"]: s["detail"] for s in report["stages"]}


class FakeDownloader:
    """Stands in for ``update.Downloader``; records calls, can fail."""

    error = None

    def __init__(self, settings, *args, **kwargs):
        self.settings = settings
        self.downloaded = []

    def list_files(self):
        if self.error:
            raise DownloadError(self.error)
        return [SNAPSHOT]

    def download(self, file, dest_dir, **kwargs):
        path = Path(dest_dir) / file.filename
        path.write_bytes(b"zip")
        self.downloaded.append(path)
        return path


def use_ok_stages(monkeypatch, *, doctor=None):
    """Patch every stage of ``update`` with a working fake."""
    monkeypatch.setattr(update, "Downloader", FakeDownloader)

    def fake_convert(snapshot, out_dir, workers, progress=None, **kwargs):
        assert snapshot.name == SNAPSHOT.filename
        return {"rows": 582_184_471, "parquet_files": 57}

    def fake_load_dataset(client, dataset_dir, *, reset, **kwargs):
        assert reset is True
        return {
            "rows_before": 0,
            "rows_after": 582_184_471,
            "exchanged": True,
        }

    def fake_doctor_checks(client, settings):
        if doctor is not None:
            return doctor
        return [
            {"name": name, "status": "ok", "detail": "fine"}
            for name in ("connectivity", "version", "schema", "disk")
        ]

    monkeypatch.setattr(update, "convert", fake_convert)
    monkeypatch.setattr(update, "load_dataset", fake_load_dataset)
    monkeypatch.setattr(update, "doctor_checks", fake_doctor_checks)
    monkeypatch.setattr(update, "ClickHouseClient", lambda settings, *a, **k: object())


# -- dry-run -----------------------------------------------------------------------


def block_network(monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("dry-run must not touch the network")

    monkeypatch.setattr(update, "Downloader", no_network)


def test_dry_run_json_prints_stage_plan(settings, monkeypatch, capsys):
    block_network(monkeypatch)
    args = parse(["update", "--dry-run", "--json"])
    assert update.run(args, settings) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True and report["ok"] is True
    assert [s["stage"] for s in report["stages"]] == list(update.STAGE_NAMES)
    assert all(s["status"] == "planned" for s in report["stages"])


def test_dry_run_plan_describes_each_stage(settings, monkeypatch, capsys):
    block_network(monkeypatch)
    update.run(parse(["update", "--dry-run", "--json"]), settings)
    stages = plan_details(capsys)
    assert "db.test" not in stages["download"]  # exporter, not the DB
    assert "exporter" in stages["download"]
    assert "poverki_parquet" in stages["to-parquet"]
    assert "poverki_new" in stages["load"] and "EXCHANGE" in stages["load"]
    assert "connectivity" in stages["doctor"]


def test_dry_run_plan_uses_existing_snapshot(tmp_path, settings, monkeypatch, capsys):
    block_network(monkeypatch)
    (tmp_path / SNAPSHOT.filename).write_bytes(b"zip")
    update.run(parse(["update", "--dry-run", "--json"]), settings)
    stages = plan_details(capsys)
    assert SNAPSHOT.filename in stages["to-parquet"]


def test_dry_run_plan_honours_date(settings, monkeypatch, capsys):
    block_network(monkeypatch)
    update.run(parse(["update", "--dry-run", "--json", "--date", "20261101"]), settings)
    report = json.loads(capsys.readouterr().out)
    assert "20261101" in report["stages"][0]["detail"]


def test_dry_run_text(settings, monkeypatch, capsys):
    block_network(monkeypatch)
    assert update.run(parse(["update", "--dry-run"]), settings) == 0
    out = capsys.readouterr().out
    for name in update.STAGE_NAMES:
        assert name in out
    assert "plan only" in out


# -- full run ----------------------------------------------------------------------


def test_full_run_reports_every_stage(settings, monkeypatch, capsys):
    use_ok_stages(monkeypatch)
    assert update.run(parse(["update", "--json"]), settings) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert [s["stage"] for s in report["stages"]] == list(update.STAGE_NAMES)
    assert all(s["status"] == "ok" for s in report["stages"])
    assert all(s["seconds"] >= 0 for s in report["stages"])
    details = {s["stage"]: s["detail"] for s in report["stages"]}
    assert SNAPSHOT.filename in details["download"]
    assert "582,184,471" in details["to-parquet"]
    assert "exchanged: True" in details["load"]
    assert "connectivity: ok" in details["doctor"]


def test_full_run_text(settings, monkeypatch, capsys):
    use_ok_stages(monkeypatch)
    assert update.run(parse(["update"]), settings) == 0
    out = capsys.readouterr().out
    assert "download    ok" in out
    assert "update: all stages completed" in out


def test_convert_skipped_when_dataset_up_to_date(settings, monkeypatch, capsys):
    use_ok_stages(monkeypatch)

    def no_convert(*args, **kwargs):
        raise AssertionError("convert must not run when the dataset matches")

    monkeypatch.setattr(update, "convert", no_convert)
    monkeypatch.setattr(
        update,
        "dataset_matches",
        lambda snapshot, out_dir, source_md5=None: {
            "rows": 582_184_471,
            "parquet_files": 57,
        },
    )
    assert update.run(parse(["update", "--json"]), settings) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    details = {s["stage"]: s["detail"] for s in report["stages"]}
    assert "skipped" in details["to-parquet"]
    assert "582,184,471" in details["to-parquet"]


def test_force_skips_the_up_to_date_check(settings, monkeypatch, capsys):
    use_ok_stages(monkeypatch)

    def no_check(*args, **kwargs):
        raise AssertionError("--force must not consult dataset_matches")

    monkeypatch.setattr(update, "dataset_matches", no_check)
    assert update.run(parse(["update", "--json", "--force"]), settings) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_download_failure_skips_remaining_stages(settings, monkeypatch, capsys):
    use_ok_stages(monkeypatch)
    FakeDownloader.error = "exporter page returned HTTP 403"
    try:
        assert update.run(parse(["update", "--json"]), settings) == 1
    finally:
        FakeDownloader.error = None
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    statuses = {s["stage"]: s["status"] for s in report["stages"]}
    assert statuses["download"] == "fail"
    for stage in ("to-parquet", "load", "doctor"):
        assert statuses[stage] == "skipped"
    assert "HTTP 403" in report["stages"][0]["detail"]


def test_load_failure_stops_before_doctor(settings, monkeypatch, capsys):
    use_ok_stages(monkeypatch)

    def boom(client, dataset_dir, **kwargs):
        raise LoadError("loaded 100 row(s), expected 200")

    monkeypatch.setattr(update, "load_dataset", boom)
    assert update.run(parse(["update", "--json"]), settings) == 1
    report = json.loads(capsys.readouterr().out)
    statuses = {s["stage"]: s["status"] for s in report["stages"]}
    assert statuses["load"] == "fail" and statuses["doctor"] == "skipped"


def test_doctor_failure_exits_1(settings, monkeypatch, capsys):
    use_ok_stages(
        monkeypatch,
        doctor=[
            {"name": "connectivity", "status": "ok", "detail": "fine"},
            {"name": "schema", "status": "fail", "detail": "missing grants"},
        ],
    )
    assert update.run(parse(["update", "--json"]), settings) == 1
    report = json.loads(capsys.readouterr().out)
    doctor = report["stages"][-1]
    assert doctor["status"] == "fail" and "missing grants" in doctor["detail"]


def test_doctor_warnings_do_not_fail(settings, monkeypatch, capsys):
    use_ok_stages(
        monkeypatch,
        doctor=[
            {"name": "connectivity", "status": "ok", "detail": "fine"},
            {"name": "schema", "status": "warn", "detail": "no poverki_new yet"},
        ],
    )
    assert update.run(parse(["update", "--json"]), settings) == 0


# -- mounting on the CLI -------------------------------------------------------------


def test_cli_mounts_update(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    block_network(monkeypatch)
    assert cli.main(["update", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
