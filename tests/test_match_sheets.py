"""Tests for the result-sheet assembly in ``match`` (stage 3).

A stub client stands in for ClickHouse: the billing upload is recorded and
the matching query answers with a canned ``FORMAT Parquet`` payload, so the
whole ``match`` run — read workbook, upload, query, write «Аршин»+«Финал»
into a copy of the input — executes offline.  The written workbook is read
back with ``openpyxl``: both sheets present exactly once, «Финал» has one
row per billing row, the ``INDEX/MATCH`` formulas point at the columns the
billing fixture actually has, and the input file stays byte-for-byte intact.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
from dataclasses import replace
from pathlib import Path

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from arshin_match import match as m
from arshin_match.config import load_settings
from arshin_match.final import NO_HIT

FIXTURES = Path(__file__).parent / "fixtures"
SRC = FIXTURES / "mini-billing.xlsx"

SETTINGS = load_settings(environ={"ARSHIN_CH_URL": "http://db.test:8123/"})

SCHEMA = pa.schema(
    [
        ("row_no", pa.uint32()),
        ("serial", pa.string()),
        ("serial_norm", pa.string()),
        ("tip", pa.string()),
        ("model", pa.string()),
        ("vri_id", pa.string()),
        ("mit_number", pa.string()),
        ("mit_title", pa.string()),
        ("mit_notation", pa.string()),
        ("mi_modification", pa.string()),
        ("mi_number", pa.string()),
        ("verification_date", pa.date32()),
        ("valid_date", pa.date32()),
        ("org_title", pa.string()),
        ("result_docnum", pa.string()),
        ("applicability", pa.uint8()),
        ("grsi_title", pa.string()),
        ("maker", pa.string()),
    ]
)


def rec(**overrides) -> dict:
    base = {name: "" for name in SCHEMA.names}
    base.update({"row_no": 1, "applicability": 1})
    base.update(overrides)
    return base


# Billing fixture rows: 1, 2, 3, 5, 6, 7, 8 (row 4 has no serial, one row
# falls back to its position).  Rows 1 and 2 hit; the rest miss.
RECORDS = [
    rec(
        row_no=1,
        serial="023252002869",
        serial_norm="23252002869",
        tip="НАРТИС-И300",
        model="НАРТИС-И300-W132",
        vri_id="1-aiis",
        mit_number="55555-21",
        mit_title="Система АИИС КУЭ",
        mi_number="023252002869",
        verification_date=dt.date(2026, 2, 1),
        valid_date=dt.date(2032, 2, 1),
        grsi_title="Системы автоматизированные",
    ),
    rec(
        row_no=1,
        serial="023252002869",
        serial_norm="23252002869",
        tip="НАРТИС-И300",
        model="НАРТИС-И300-W132",
        vri_id="1-meter",
        mit_number="79430-20",
        mit_title="Счетчик электрической энергии",
        mit_notation="НАРТИС-И300",
        mi_modification="W132",
        mi_number="023252002869",
        verification_date=dt.date(2024, 5, 1),
        valid_date=dt.date(2034, 5, 1),
        org_title="ФГУ «Ростест-Москва»",
        result_docnum="123/24",
        grsi_title="Счетчики статические",
        maker="ООО «РОКИП»",
    ),
    rec(
        row_no=2,
        serial="01 052 136",
        serial_norm="1052136",
        tip="СЕ101",
        model="S10 450",
        vri_id="2-exp",
        mit_number="22222-20",
        mit_title="Счетчик",
        mi_number="01 052 136",
        verification_date=dt.date(2019, 1, 9),
        valid_date=dt.date(2021, 1, 9),
    ),
]


def payload(records: list[dict]) -> bytes:
    buf = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(records, schema=SCHEMA), buf)
    return buf.getvalue()


class StubClient:
    """Stands in for ClickHouseClient: records uploads, answers with a payload."""

    def __init__(self, answer: bytes):
        self.settings = SETTINGS
        self.answer = answer
        self.uploads: list[tuple[str, int]] = []

    def has_table(self, table, database):
        return True

    def insert_csv(self, table, data):
        self.uploads.append((table, len(data)))

    def query(self, sql, fmt=None):
        return self.answer


def make_args(in_file: Path, out_file: Path, **overrides) -> argparse.Namespace:
    args = argparse.Namespace(
        in_file=str(in_file),
        sheet=None,
        out=str(out_file),
        columns_map=None,
        json=False,
        dry_run=False,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


@pytest.fixture
def stub(monkeypatch, request):
    records = getattr(request, "param", RECORDS)
    client = StubClient(payload(records))
    monkeypatch.setattr(m, "ClickHouseClient", lambda settings: client)
    return client


def _sheet(path: Path, name: str):
    workbook = openpyxl.load_workbook(path)
    try:
        return workbook[name]
    finally:
        workbook.close()


# -- layout / dogovor derivation ------------------------------------------------


def test_arshin_layout_from_extract():
    extract = m.read_billing(SRC)
    layout = m.arshin_layout(extract)
    assert layout.billing_sheet == "Биллинг"
    assert layout.key_col == "A"  # «Номер строки»
    assert layout.tip_col == "C"  # «Тип ПУ»
    assert layout.model_col == "D"  # «Модель»
    assert layout.kod_col is None  # no «Код объекта» in the export


def test_dogovor_map_skips_empty():
    extract = m.read_billing(SRC)
    assert m.dogovor_map(extract) == {}  # the fixture has no contract column
    rows = [
        m.BillingRow(row_no=1, serial="1", serial_norm="1", dogovor="Д-1"),
        m.BillingRow(row_no=2, serial="2", serial_norm="2"),
    ]
    assert m.dogovor_map(replace(extract, rows=rows)) == {1: "Д-1"}


# -- full run on the stub client ------------------------------------------------


def test_run_writes_both_sheets(tmp_path, stub):
    out = tmp_path / "result.xlsx"
    src_bytes = SRC.read_bytes()
    assert m.run(make_args(SRC, out), SETTINGS) == 0
    assert SRC.read_bytes() == src_bytes  # input untouched
    assert stub.uploads  # the billing list was uploaded

    workbook = openpyxl.load_workbook(out)
    try:
        names = workbook.sheetnames
        assert "Биллинг" in names and "Служебное" in names
        assert names.count("Аршин") == 1 and names.count("Финал") == 1
        arshin = workbook["Аршин"]
        assert arshin.max_row == len(RECORDS) + 1
        billing_rows = len(m.read_billing(SRC).rows)
        assert workbook["Финал"].max_row == billing_rows + 1
    finally:
        workbook.close()


def test_arshin_sheet_values_and_formulas(tmp_path, stub):
    out = tmp_path / "result.xlsx"
    m.run(make_args(SRC, out), SETTINGS)
    arshin = _sheet(out, "Аршин")
    # rows keep the query order: АИИС, meter, expired
    assert arshin["E2"].value == "55555-21"
    assert arshin["E3"].value == "79430-20"
    assert arshin["F3"].value == "Счетчики статические"
    assert arshin["N2"].value == 1  # valid_date in the future
    assert arshin["N4"].value == 0  # expired
    assert arshin["B2"].value is None  # no contract column in the export
    assert arshin["H2"].value == "=INDEX('Биллинг'!$C:$C,MATCH($A2,'Биллинг'!$A:$A,0))"
    assert arshin["I2"].value == "=INDEX('Биллинг'!$D:$D,MATCH($A2,'Биллинг'!$A:$A,0))"
    assert arshin["C2"].value is None  # no «Код объекта» column


def test_final_sheet_one_row_per_billing_row(tmp_path, stub):
    out = tmp_path / "result.xlsx"
    m.run(make_args(SRC, out), SETTINGS)
    final = _sheet(out, "Финал")
    assert [final.cell(row=r, column=1).value for r in range(2, 9)] == [
        1,
        2,
        3,
        5,
        6,
        7,
        8,
    ]
    assert final["F2"].value == "79430-20"  # the meter, not the АИИС
    assert final["M2"].value == 2  # two registry numbers among candidates
    assert final["N2"].value == "действующая, модель совпала"
    assert final["F3"].value == "22222-20"
    assert final["M3"].value == 1
    assert final["N3"].value == "последняя поверка, модель не совпала"
    reasons = [final.cell(row=r, column=14).value for r in range(2, 9)]
    assert reasons.count(NO_HIT) == 5


@pytest.mark.parametrize("stub", [[]], indirect=True)
def test_no_matches_raises(tmp_path, stub):
    with pytest.raises(m.MatchError):
        m.run(make_args(SRC, tmp_path / "result.xlsx"), SETTINGS)


def test_rerun_replaces_sheets(tmp_path, stub):
    out = tmp_path / "result.xlsx"
    m.run(make_args(SRC, out), SETTINGS)
    m.run(make_args(SRC, out), SETTINGS)
    workbook = openpyxl.load_workbook(out)
    try:
        assert workbook.sheetnames.count("Аршин") == 1
        assert workbook.sheetnames.count("Финал") == 1
        assert workbook["Финал"].max_row == 8
    finally:
        workbook.close()


def test_json_report_lists_sheets(tmp_path, stub, capsys):
    out = tmp_path / "result.xlsx"
    m.run(make_args(SRC, out, json=True), SETTINGS)
    report = json.loads(capsys.readouterr().out)
    assert report["sheets"] == [
        {"sheet": "Аршин", "rows": len(RECORDS)},
        {"sheet": "Финал", "rows": 7},
    ]
    assert report["out"] == str(out)


def test_dry_run_touches_nothing(tmp_path, monkeypatch):
    def boom(settings):
        raise AssertionError("dry run must not touch the database")

    monkeypatch.setattr(m, "ClickHouseClient", boom)
    out = tmp_path / "result.xlsx"
    assert m.run(make_args(SRC, out, dry_run=True), SETTINGS) == 0
    assert not out.exists()
