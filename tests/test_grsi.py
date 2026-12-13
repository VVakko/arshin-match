"""Tests for the ГРСИ registry export (no network).

The fixture ``grsi-page.json.gz`` is a real first page of the registry API
(``pageSize=500``), gzipped.  Page walking runs against a fake session that
serves synthetic pages built from parsed fixture records.
"""

import argparse
import gzip
import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest
import requests

from arshin_match import grsi
from arshin_match.config import load_settings
from arshin_match.grsi import (
    GrsiError,
    GrsiExporter,
    GrsiRecord,
    dedupe,
    page_count,
    parse_page,
    read_manifest,
    run,
    write_dataset,
)

FIXTURE = Path(__file__).parent / "fixtures" / "grsi-page.json.gz"


@pytest.fixture
def fixture_page():
    return parse_page(gzip.open(FIXTURE, "rt", encoding="utf-8").read())


@pytest.fixture
def settings(tmp_path):
    return load_settings(
        environ={
            "ARSHIN_DATA_DIR": str(tmp_path),
            "ARSHIN_GRSI_URL": "https://fgis.test/api/registry/4/data",
        }
    )


# -- page parsing ---------------------------------------------------------------


def test_parse_page_fixture(fixture_page):
    assert fixture_page.total == 103519
    assert len(fixture_page.records) == 500
    first = fixture_page.records[0]
    assert first.grsi == "95699-25"
    assert first.title.startswith("Система автоматизированная")
    assert "Рос" in first.maker
    assert first.record_no == 197470
    assert all(r.grsi for r in fixture_page.records)


def test_parse_page_error_status_arrives_with_http_200():
    body = json.dumps({"status": 403, "message": "Forbidden, Request ID 42"})
    with pytest.raises(GrsiError, match="403.*Request ID 42"):
        parse_page(body)


def test_parse_page_rejects_non_json():
    with pytest.raises(GrsiError, match="no JSON"):
        parse_page("<html>antibot</html>")


def test_parse_page_rejects_non_object():
    with pytest.raises(GrsiError, match="no object"):
        parse_page("[1, 2, 3]")


def test_parse_page_skips_records_without_registry_number():
    body = json.dumps(
        {
            "status": 200,
            "result": {
                "totalCount": 2,
                "items": [
                    {"properties": [{"name": "foei:NameSI", "value": "без номера"}]},
                    {
                        "properties": [
                            {"name": "foei:NumberSI", "value": "1-1"},
                            {"name": "foei:number", "value": "not-a-number"},
                        ]
                    },
                ],
            },
        }
    )
    page = parse_page(body)
    assert page.total == 2
    assert [r.grsi for r in page.records] == ["1-1"]
    assert page.records[0].record_no == 0  # unparsable record number -> 0


def test_page_count():
    assert page_count(0) == 0
    assert page_count(1) == 1
    assert page_count(500) == 1
    assert page_count(501) == 2
    assert page_count(103519, 500) == 208


# -- deduplication ----------------------------------------------------------------


def test_dedupe_keeps_smallest_record_number():
    records = [
        GrsiRecord("2-2", "title b", "maker b", 50),
        GrsiRecord("1-1", "title a", "", 7),
        GrsiRecord("2-2", "title b first", "maker b first", 9),
        GrsiRecord("2-2", "title b best", "maker b best", 3),
    ]
    unique = dedupe(records)
    assert [r.grsi for r in unique] == ["1-1", "2-2"]
    assert unique[1].title == "title b best"  # record_no 3 wins
    assert dedupe([]) == []


# -- fake API session -------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text


class FakeApiSession:
    """Serves pre-baked pages keyed by pageNumber; records every call."""

    def __init__(self, pages: dict[int, str], fail_first=0):
        self.pages = pages
        self.fail_first = fail_first
        self.calls = []

    def get(self, url, params=None, **kwargs):
        self.calls.append({"url": url, "params": dict(params or {})})
        if len(self.calls) <= self.fail_first:
            raise requests.ConnectionError("connection reset")
        return FakeResponse(200, self.pages[(params or {})["pageNumber"]])


def make_page(total: int, records: list[GrsiRecord]) -> str:
    items = [
        {
            "properties": [
                {"name": "foei:NumberSI", "value": r.grsi},
                {"name": "foei:NameSI", "value": r.title},
                {"name": "foei:ManufacturerTotalSI", "value": r.maker},
                {"name": "foei:number", "value": str(r.record_no)},
            ]
        }
        for r in records
    ]
    return json.dumps(
        {"status": 200, "result": {"totalCount": total, "items": items}},
        ensure_ascii=False,
    )


def rec(grsi_no: str, record_no: int, title: str = "") -> GrsiRecord:
    return GrsiRecord(
        grsi_no, title or f"Счетчик {grsi_no}", f"maker {grsi_no}", record_no
    )


def make_exporter(settings, session, **kwargs):
    kwargs.setdefault("page_size", 2)
    kwargs.setdefault("retry_backoff", 0)
    kwargs.setdefault("page_pause", 0)
    return GrsiExporter(settings, session, **kwargs)


# -- exporter ---------------------------------------------------------------------


def test_fetch_page_retries_with_exponential_backoff(settings, monkeypatch):
    delays: list[float] = []
    monkeypatch.setattr(grsi.time, "sleep", delays.append)
    session = FakeApiSession({1: make_page(1, [rec("1-1", 1)])}, fail_first=2)
    page = make_exporter(settings, session, retry_backoff=1.0).fetch_page(1)
    assert [r.grsi for r in page.records] == ["1-1"]
    assert len(delays) == 2
    assert delays[0] >= 1.0 and delays[1] >= 2.0  # 1 s, then 2 s (+ jitter)


def test_fetch_page_gives_up_after_max_retries(settings):
    session = FakeApiSession({}, fail_first=99)
    with pytest.raises(GrsiError, match="failed after 6 attempts"):
        make_exporter(settings, session).fetch_page(3)


def test_fetch_page_rejects_error_status(settings):
    session = FakeApiSession({1: json.dumps({"status": 500, "message": "oops"})})
    with pytest.raises(GrsiError, match="failed after"):
        make_exporter(settings, session, max_retries=1).fetch_page(1)


def test_export_walks_pages_and_writes_dataset(settings, tmp_path):
    out = tmp_path / "grsi"
    pages = {
        1: make_page(5, [rec("100-00", 10), rec("101-00", 11)]),
        2: make_page(5, [rec("102-00", 12), rec("103-00", 13)]),
        3: make_page(5, [rec("104-00", 14), rec("102-00", 5)]),  # duplicate, wins
    }
    session = FakeApiSession(pages)
    manifest = make_exporter(settings, session).export(out)
    assert [c["params"]["pageNumber"] for c in session.calls] == [1, 2, 3]
    assert [c["params"]["pageSize"] for c in session.calls] == [2, 2, 2]
    assert manifest["registry_total"] == 5
    assert manifest["fetched"] == 6
    assert manifest["rows"] == 5

    table = pq.read_table(out / "grsi.parquet")
    assert table.column_names == ["grsi", "title", "maker"]
    assert all(str(t) == "string" for t in table.schema.types)
    rows = table.to_pylist()
    assert [r["grsi"] for r in rows] == [f"10{i}-00" for i in range(5)]
    assert rows[2]["title"] == "Счетчик 102-00"  # the winning duplicate row

    on_disk = read_manifest(out)
    assert on_disk == manifest


def test_export_raises_on_empty_registry(settings, tmp_path):
    session = FakeApiSession({1: make_page(0, [])})
    with pytest.raises(GrsiError, match="no records"):
        make_exporter(settings, session).export(tmp_path / "grsi")


def test_write_dataset_roundtrip(tmp_path):
    records = [rec("79430-20", 1, "Счетчик СЭТ")]
    manifest = write_dataset(records, tmp_path, registry_total=1, fetched=1)
    assert manifest["schema_version"] == grsi.SCHEMA_VERSION
    assert manifest["rows"] == 1
    assert read_manifest(tmp_path)["registry_total"] == 1
    assert read_manifest(tmp_path / "missing") is None


# -- run() --------------------------------------------------------------------------


def make_args(**overrides):
    base = dict(out=None, skip_download=False, no_load=False, dry_run=False, json=False)
    base.update(overrides)
    return argparse.Namespace(**base)


class ExplodingSession:
    def get(self, *args, **kwargs):
        raise AssertionError("no network access allowed")


def test_run_dry_run_json_touches_no_network(settings, capsys):
    code = run(make_args(dry_run=True, json=True), settings, ExplodingSession())
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["url"] == "https://fgis.test/api/registry/4/data"
    assert plan["page_size"] == 500
    assert plan["out"] == str(settings.data_dir / "grsi")
    assert plan["load"] == "skipped (--dry-run)"


def test_run_dry_run_text(settings, capsys):
    code = run(make_args(dry_run=True), settings, ExplodingSession())
    assert code == 0
    out = capsys.readouterr().out
    assert "https://fgis.test/api/registry/4/data" in out
    assert "--dry-run" in out


def test_run_skip_download_requires_existing_dataset(settings):
    with pytest.raises(GrsiError, match="--skip-download"):
        run(make_args(skip_download=True), settings, ExplodingSession())


def test_run_skip_download_reuses_dataset(settings, tmp_path, capsys):
    out = tmp_path / "grsi"
    write_dataset([rec("1-1", 1), rec("2-2", 2)], out, registry_total=2, fetched=2)
    code = run(
        make_args(skip_download=True, no_load=True, json=True, out=str(out)),
        settings,
        ExplodingSession(),
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == 2
    assert report["load"] == "skipped (--no-load)"


def test_run_downloads_and_notes_pending_load(settings, tmp_path, capsys):
    pages = {1: make_page(2, [rec("1-1", 1), rec("2-2", 2)])}
    code = run(make_args(json=True), settings, FakeApiSession(pages))
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == 2
    assert "not wired yet" in report["load"]
    assert (settings.data_dir / "grsi" / "grsi.parquet").is_file()


# -- live check (manual: make test-internet) ----------------------------------------


@pytest.mark.internet
def test_first_page_live():
    """The first registry page over the RF proxy (needs ARSHIN_PROXY in .env)."""
    settings = load_settings()
    page = GrsiExporter(settings).fetch_page(1)
    assert page.total > 100_000
    assert len(page.records) > 1
    assert all(r.grsi for r in page.records)
