"""Tests for billing extraction and upload (``match`` stage 1).

No network and no database: the workbook fixtures are read directly and the
ClickHouse client is replaced with a fake that records the uploaded CSV
chunks.  ``data/sample.xlsx`` is the versioned real-data fixture.
"""

import argparse
import csv
import io
import json
from pathlib import Path

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from arshin_match import match as m
from arshin_match.config import load_settings

FIXTURES = Path(__file__).parent / "fixtures"
MINI = FIXTURES / "mini-billing.xlsx"
SAMPLE = Path(__file__).parents[1] / "data" / "sample.xlsx"


def match_payload(row_nos=(1,)):
    """A minimal ``FORMAT Parquet`` answer for the matching query."""
    buf = io.BytesIO()
    pq.write_table(pa.table({"row_no": pa.array(row_nos, pa.uint32())}), buf)
    return buf.getvalue()


@pytest.fixture
def settings():
    """Settings pointing at an unreachable URL; nothing connects in these tests."""
    return load_settings(environ={"ARSHIN_CH_URL": "http://db.test:8123/"})


class FakeClient:
    """Stands in for ClickHouseClient; records the uploaded CSV chunks."""

    def __init__(self, has_billing=True, match_rows=(1,)):
        self.has_billing = has_billing
        self.match_rows = match_rows
        self.uploads: list[tuple[str, bytes]] = []
        self.queries: list[str] = []
        self.settings = load_settings(environ={"ARSHIN_CH_URL": "http://db.test:8123/"})

    def has_table(self, table, database=None):
        return self.has_billing if table == "billing" else False

    def insert_csv(self, table, data):
        self.uploads.append((table, data))

    def query(self, sql, fmt=None):
        self.queries.append(sql)
        if "INNER JOIN" in sql:  # the stage-2 matching query
            return match_payload(self.match_rows)
        return b""


def parse_args(argv):
    parser = argparse.ArgumentParser()
    m.add_arguments(parser)
    return parser.parse_args(argv)


def write_billing(path, headers, rows):
    """Write a one-sheet billing workbook for map/edge-case tests."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Биллинг"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return path


# -- read_billing with the default columns -------------------------------------------


def test_read_mini_default_columns():
    extract = m.read_billing(MINI)
    assert extract.sheet == "Биллинг"
    assert extract.skipped_empty_serial == 1  # the row without a serial
    assert [(r.row_no, r.serial_norm) for r in extract.rows] == [
        (1, "23252002869"),  # leading zero stripped
        (2, "1052136"),  # inner spaces stripped
        (3, "AB-007"),  # upper-cased
        (5, "999"),  # blank row number -> sheet position
        (6, "0"),  # all zeros -> "0"
        (7, "И672-123"),  # old type designation branch
        (8, "70000012345"),  # numeric cell, no ".0" suffix
    ]
    third = extract.rows[2]
    assert third.tip == 'Счётчик, "Тест"'
    assert third.model == 'М-7 "эл."'
    assert all(
        r.dogovor == "" and r.kod_object == "" and r.id_pu == "" for r in extract.rows
    )


def test_read_sample_invariant():
    # 250 rows, 250 unique normalized serials.
    extract = m.read_billing(SAMPLE)
    assert extract.sheet == "Лист1"
    assert len(extract.rows) == 250
    norms = [r.serial_norm for r in extract.rows]
    assert all(norms) and len(set(norms)) == 250


def test_missing_sheet_name():
    with pytest.raises(m.MatchError, match="not found"):
        m.read_billing(MINI, sheet="Нет-такого")


def test_missing_required_column_lists_headers():
    with pytest.raises(m.MatchError, match="Серийный номер"):
        m.read_billing(MINI, sheet="Служебное")


def test_row_no_must_be_numeric(tmp_path):
    path = write_billing(
        tmp_path / "b.xlsx",
        ["Номер строки", "Серийный номер", "Тип ПУ", "Модель"],
        [["abc", "1", "", ""]],
    )
    with pytest.raises(m.MatchError, match="row number"):
        m.read_billing(path)


def test_clean_cell():
    assert m.clean_cell(None) == ""
    assert m.clean_cell(3.0) == "3"
    assert m.clean_cell(" a\x07b ") == "ab"  # control characters stripped


# -- columns map ---------------------------------------------------------------------


def test_columns_map_optional_fields(tmp_path):
    path = write_billing(
        tmp_path / "billing.xlsx",
        [
            "№ строки",
            "Зав. номер",
            "Тип",
            "Модель",
            "Номер договора",
            "Код объекта",
            "ID",
        ],
        [[10, "007", "Т1", "М1", "Д-1", "О-1", "42"]],
    )
    cmap = tmp_path / "map.json"
    cmap.write_text(
        json.dumps(
            {
                "row_no": "№ строки",
                "serial": "Зав. номер",
                "tip": "Тип",
                "model": "Модель",
                "dogovor": "Номер договора",
                "kod_object": "Код объекта",
                "id": "ID",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    extract = m.read_billing(path, columns=m.load_columns_map(cmap))
    row = extract.rows[0]
    assert (row.row_no, row.serial_norm) == (10, "7")
    assert (row.dogovor, row.kod_object, row.id_pu) == ("Д-1", "О-1", "42")


def test_read_billing_year_and_installed_columns(tmp_path):
    import datetime as dt

    path = write_billing(
        tmp_path / "billing.xlsx",
        [
            "Номер строки",
            "Серийный номер",
            "Тип ПУ",
            "Модель",
            "Год выпуска",
            "Дата установки",
        ],
        [
            [1, "007", "Т1", "М1", "2011", dt.datetime(2012, 2, 1)],
            [2, "008", "Т1", "М1", None, None],
        ],
    )
    extract = m.read_billing(path)
    first, second = extract.rows
    assert (first.year, first.installed) == ("2011", "2012-02-01 00:00:00")
    assert (second.year, second.installed) == ("", "")


def test_columns_map_optional_columns_may_be_absent(tmp_path):
    # The same map must work on a sheet without contract/object/ID columns
    # (data/sample.xlsx has none of them).
    path = write_billing(
        tmp_path / "billing.xlsx",
        ["№ строки", "Зав. номер", "Тип ПУ", "Модель"],
        [[10, "007", "Т1", "М1"]],
    )
    cmap = tmp_path / "map.json"
    cmap.write_text(
        json.dumps(
            {
                "row_no": "№ строки",
                "serial": "Зав. номер",
                "dogovor": "Номер договора",
                "kod_object": "Код объекта",
                "id": "ID",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    extract = m.read_billing(path, columns=m.load_columns_map(cmap))
    row = extract.rows[0]
    assert (row.row_no, row.serial_norm) == (10, "7")
    assert row.dogovor == "" and row.kod_object == "" and row.id_pu == ""


def test_columns_map_merges_over_defaults(tmp_path):
    cmap = tmp_path / "map.json"
    cmap.write_text(
        json.dumps({"serial": "Зав. номер"}, ensure_ascii=False), encoding="utf-8"
    )
    merged = m.load_columns_map(cmap)
    assert merged["serial"] == "Зав. номер"
    assert merged["row_no"] == m.DEFAULT_COLUMNS["row_no"]
    assert "dogovor" not in merged  # optional fields appear only when mapped


def test_columns_map_unknown_key(tmp_path):
    cmap = tmp_path / "map.json"
    cmap.write_text(json.dumps({"serial": "S", "bogus": "B"}), encoding="utf-8")
    with pytest.raises(m.MatchError, match="bogus"):
        m.load_columns_map(cmap)


def test_columns_map_bad_value(tmp_path):
    cmap = tmp_path / "map.json"
    cmap.write_text(json.dumps({"serial": 5}), encoding="utf-8")
    with pytest.raises(m.MatchError, match="serial"):
        m.load_columns_map(cmap)


# -- CSV upload ----------------------------------------------------------------------


def test_billing_csv_roundtrip():
    rows = m.read_billing(MINI).rows
    parsed = list(csv.reader(io.StringIO(m.billing_csv(rows, 12345).decode("utf-8"))))
    assert len(parsed) == len(rows)
    assert all(fields[0] == "12345" for fields in parsed)
    assert [fields[1] for fields in parsed] == [str(r.row_no) for r in rows]
    third = parsed[2]
    assert third[4] == 'Счётчик, "Тест"'  # quoting survives the CSV round trip
    assert third[5] == 'М-7 "эл."'


def test_upload_billing_chunks():
    rows = m.read_billing(MINI).rows
    client = FakeClient()
    report = m.upload_billing(client, rows, 999, chunk_rows=3, progress=lambda m: None)
    assert report == {"table": "billing", "run_id": 999, "rows": 7, "chunks": 3}
    assert [table for table, _ in client.uploads] == ["billing"] * 3
    uploaded = [
        fields
        for _, data in client.uploads
        for fields in csv.reader(io.StringIO(data.decode("utf-8")))
    ]
    assert [(f[1], f[3]) for f in uploaded] == [
        (str(r.row_no), r.serial_norm) for r in rows
    ]


def test_new_run_id_unique_and_uint64():
    run_id = m.new_run_id()
    assert 0 < run_id < 2**64
    assert run_id != m.new_run_id()


# -- CLI wiring ----------------------------------------------------------------------


def test_run_requires_in(settings, capsys):
    assert m.run(parse_args([]), settings) == 2
    assert "--in" in capsys.readouterr().err


def test_run_missing_file(settings):
    with pytest.raises(m.MatchError, match="not found"):
        m.run(parse_args(["--in", "no-such.xlsx"]), settings)


def test_run_dry_run_touches_no_database(settings, capsys):
    code = m.run(parse_args(["--in", str(MINI), "--dry-run"]), settings)
    assert code == 0
    out = capsys.readouterr().out
    assert "rows: 7" in out
    assert "dry_run: True" in out


def test_run_uploads_billing(settings, monkeypatch, capsys):
    client = FakeClient()
    monkeypatch.setattr(m, "ClickHouseClient", lambda s, *a, **k: client)
    code = m.run(parse_args(["--in", str(MINI), "--json"]), settings)
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == 7
    assert report["chunks"] == 1
    assert report["run_id"] > 0
    assert report["records"] == 1
    assert report["matched_rows"] == 1
    assert report["out"] == str(MINI.with_suffix(".result.xlsx"))
    assert [table for table, _ in client.uploads] == ["billing"]
    assert any("INNER JOIN" in sql for sql in client.queries)


def test_run_without_any_match_errors(settings, monkeypatch, capsys):
    client = FakeClient(match_rows=())
    monkeypatch.setattr(m, "ClickHouseClient", lambda s, *a, **k: client)
    with pytest.raises(m.MatchError, match="no verification records"):
        m.run(parse_args(["--in", str(MINI), "--json"]), settings)
    capsys.readouterr()


def test_run_applies_schema_when_billing_missing(settings, monkeypatch, capsys):
    client = FakeClient(has_billing=False)
    monkeypatch.setattr(m, "ClickHouseClient", lambda s, *a, **k: client)
    assert m.run(parse_args(["--in", str(MINI), "--json"]), settings) == 0
    capsys.readouterr()
    assert any("CREATE TABLE" in sql for sql in client.queries)


def test_run_without_usable_rows(tmp_path, settings):
    path = write_billing(
        tmp_path / "b.xlsx",
        ["Номер строки", "Серийный номер", "Тип ПУ", "Модель"],
        [[1, None, "", ""]],
    )
    with pytest.raises(m.MatchError, match="no billing rows"):
        m.run(parse_args(["--in", str(path)]), settings)
