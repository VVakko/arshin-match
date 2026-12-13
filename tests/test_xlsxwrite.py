"""Tests for the «Аршин» result sheet writer.

Every written workbook is read back with ``openpyxl`` and the values,
formulas and number formats are compared with the expected ones; the XML
writer is additionally cross-checked against the ``openpyxl`` reference
implementation and against byte-for-byte preservation of the foreign parts
of the source workbook.
"""

from __future__ import annotations

import datetime as dt
import zipfile
from pathlib import Path

import openpyxl
import pyarrow as pa
import pytest

from arshin_match.xlsxwrite import (
    DATE_FMT,
    DATETIME_FMT,
    HEADERS,
    ArshinLayout,
    XlsxWriteError,
    build_arshin_rows,
    short_maker,
    write_arshin_sheet,
    write_arshin_sheet_openpyxl,
)

FIXTURES = Path(__file__).parent / "fixtures"
SRC = FIXTURES / "mini-billing.xlsx"

NOW = dt.datetime(2026, 12, 13, 10, 30, 15)
TODAY = NOW.date()

# Layout of the mini-billing fixture: A=Номер строки, B=Серийный номер,
# C=Тип ПУ, D=Модель; the fixture has no «Код объекта» column.
LAYOUT = ArshinLayout(billing_sheet="Биллинг", key_col="A", tip_col="C", model_col="D")

RECORDS = [
    {
        "row_no": 1,
        "serial": "023252002869",
        "serial_norm": "23252002869",
        "tip": "НАРТИС-И300",
        "model": "НАРТИС-И300-W132",
        "vri_id": "1-111",
        "mit_number": "79430-20",
        "mit_title": "Счетчик электрической энергии",
        "mit_notation": "СМ40x",
        "mi_modification": "W132",
        "mi_number": "023252002869",
        "verification_date": dt.date(2024, 5, 1),
        "valid_date": dt.date(2034, 5, 1),
        "org_title": "ООО Поверочная лаборатория",
        "result_docnum": "№ 55-П",
        "applicability": 1,
        "grsi_title": "Счетчики статические",
        "maker": "Общество с ограниченной ответственностью «РОКИП»",
    },
    {
        "row_no": 2,
        "serial": "01 052 136",
        "serial_norm": "1052136",
        "tip": "СЕ101",
        "model": "S10 450",
        "vri_id": "1-222",
        "mit_number": "22222-20",
        "mit_title": "Счетчик",
        "mit_notation": "",
        "mi_modification": "",
        "mi_number": "01 052 136",
        "verification_date": dt.date(2019, 1, 9),
        "valid_date": dt.date(2021, 1, 9),  # expired -> Пригоден = 0
        "org_title": "ФГУ «ЦСМ»",
        "result_docnum": "",
        "applicability": 1,
        "grsi_title": "",  # empty registry row -> empty «Наименование»
        "maker": "",
    },
]

DOGAVOR = {1: "Д-123", 2: "Д-456"}


def _write(tmp_path: Path, records=None, **kwargs) -> Path:
    out = tmp_path / "result.xlsx"
    kwargs.setdefault("layout", LAYOUT)
    kwargs.setdefault("dogovor", DOGAVOR)
    kwargs.setdefault("now", NOW)
    kwargs.setdefault("today", TODAY)
    write_arshin_sheet(SRC, out, RECORDS if records is None else records, **kwargs)
    return out


def _rows(path: Path, name: str = "Аршин"):
    workbook = openpyxl.load_workbook(path)
    try:
        return [[c.value for c in row] for row in workbook[name].iter_rows()]
    finally:
        workbook.close()


def _cell(path: Path, ref: str):
    workbook = openpyxl.load_workbook(path)
    try:
        return workbook["Аршин"][ref]
    finally:
        workbook.close()


def test_sheet_appended_with_headers(tmp_path):
    out = _write(tmp_path)
    rows = _rows(out)
    assert rows[0] == list(HEADERS)
    assert len(rows) == len(RECORDS) + 1
    # foreign sheets survive
    workbook = openpyxl.load_workbook(out)
    try:
        assert "Биллинг" in workbook.sheetnames
        assert "Служебное" in workbook.sheetnames
        assert "Аршин" in workbook.sheetnames
    finally:
        workbook.close()


def test_row_values_and_formats(tmp_path):
    out = _write(tmp_path)
    row = [
        c.value
        for c in next(
            openpyxl.load_workbook(out)["Аршин"].iter_rows(min_row=2, max_row=2)
        )
    ]
    assert row[0] == 1  # № строки
    assert row[1] == "Д-123"  # Номер договора (from the billing map)
    assert row[2] is None  # Код объекта — no such column in the fixture
    assert row[3] == "1-111"  # ID (vri_id)
    assert row[4] == "79430-20"  # № реестра
    assert row[5] == "Счетчики статические"  # Наименование (grsi)
    assert row[6] == "СМ40x"  # Обозначение типа
    assert row[9] == "W132"  # Модификация
    assert row[10] == "023252002869"  # Зав. номер
    assert row[13] == 1  # Пригоден (valid_date >= today)
    assert row[14] == "ООО Поверочная лаборатория"  # Поверитель
    assert row[15] == "№ 55-П"  # № документа
    assert row[16] == "ООО «РОКИП»"  # Производитель (abbreviated)
    assert row[18] == "023252002869"  # Поисковый запрос (raw serial)


def test_date_cells_values_and_number_formats(tmp_path):
    out = _write(tmp_path)
    assert _cell(out, "L2").value == dt.datetime(2024, 5, 1, 0, 0)
    assert _cell(out, "L2").number_format == DATE_FMT
    assert _cell(out, "M2").value == dt.datetime(2034, 5, 1, 0, 0)
    assert _cell(out, "M2").number_format == DATE_FMT
    assert _cell(out, "R2").value == NOW
    assert _cell(out, "R2").number_format == DATETIME_FMT


def test_expired_and_missing_dates(tmp_path):
    out = _write(tmp_path)
    # row 3: expired valid_date -> Пригоден 0
    assert _cell(out, "N3").value == 0
    assert _cell(out, "M3").value == dt.datetime(2021, 1, 9, 0, 0)
    # empty grsi/maker/docnum -> empty cells
    assert _cell(out, "F3").value is None
    assert _cell(out, "Q3").value is None
    assert _cell(out, "P3").value is None

    no_dates = dict(RECORDS[0], valid_date=None, verification_date=None)
    out2 = tmp_path / "nodates.xlsx"
    write_arshin_sheet(
        SRC, out2, [no_dates], layout=LAYOUT, dogovor=DOGAVOR, now=NOW, today=TODAY
    )
    assert _cell(out2, "L2").value is None
    assert _cell(out2, "M2").value is None
    assert _cell(out2, "N2").value == 0


def test_index_match_formulas(tmp_path):
    out = _write(tmp_path)
    assert (
        _cell(out, "H2").value == "=INDEX('Биллинг'!$C:$C,MATCH($A2,'Биллинг'!$A:$A,0))"
    )
    assert (
        _cell(out, "I2").value == "=INDEX('Биллинг'!$D:$D,MATCH($A2,'Биллинг'!$A:$A,0))"
    )
    assert (
        _cell(out, "H3").value == "=INDEX('Биллинг'!$C:$C,MATCH($A3,'Биллинг'!$A:$A,0))"
    )


def test_kod_object_formula_when_column_exists(tmp_path):
    layout = ArshinLayout(
        billing_sheet="Биллинг", key_col="A", kod_col="E", tip_col="C", model_col="D"
    )
    out = _write(tmp_path, layout=layout)
    assert (
        _cell(out, "C2").value == "=INDEX('Биллинг'!$E:$E,MATCH($A2,'Биллинг'!$A:$A,0))"
    )


def test_control_characters_stripped_and_xml_escaped(tmp_path):
    dirty = dict(
        RECORDS[0],
        row_no=3,
        mit_title="Счетчик\x01 электрической\x07 энергии",
        grsi_title="A & B <C>",
        org_title="Поверитель\x1f",
    )
    out = _write(tmp_path, records=[dirty])
    assert _cell(out, "F2").value == "A & B <C>"
    assert _cell(out, "O2").value == "Поверитель"
    rows = _rows(out)
    assert "\x01" not in str(rows)


def test_foreign_parts_preserved_byte_for_byte(tmp_path):
    src_bytes = SRC.read_bytes()
    out = _write(tmp_path)
    assert SRC.read_bytes() == src_bytes  # input untouched

    changed = {
        "xl/workbook.xml",
        "xl/_rels/workbook.xml.rels",
        "[Content_Types].xml",
        "xl/styles.xml",
    }
    with zipfile.ZipFile(SRC) as zin, zipfile.ZipFile(out) as zout:
        added = set(zout.namelist()) - set(zin.namelist())
        assert len(added) == 1  # exactly one new sheet part
        assert added.pop().startswith("xl/worksheets/sheet")
        for name in zin.namelist():
            if name in changed:
                continue
            assert zin.read(name) == zout.read(name), name


def test_replaces_existing_arshin_sheet(tmp_path):
    first = _write(tmp_path)
    second = tmp_path / "again.xlsx"
    write_arshin_sheet(
        first, second, RECORDS, layout=LAYOUT, dogovor=DOGAVOR, now=NOW, today=TODAY
    )
    workbook = openpyxl.load_workbook(second)
    try:
        assert workbook.sheetnames.count("Аршин") == 1
        rows = [[c.value for c in r] for r in workbook["Аршин"].iter_rows()]
        assert len(rows) == len(RECORDS) + 1
    finally:
        workbook.close()


def test_refuses_to_overwrite_input(tmp_path):
    out = _write(tmp_path)
    with pytest.raises(XlsxWriteError):
        write_arshin_sheet(out, out, RECORDS, layout=LAYOUT, now=NOW, today=TODAY)


def test_openpyxl_reference_matches_xml_writer(tmp_path):
    xml_out = _write(tmp_path)
    ref_out = tmp_path / "reference.xlsx"
    write_arshin_sheet_openpyxl(
        SRC,
        ref_out,
        RECORDS,
        layout=LAYOUT,
        dogovor=DOGAVOR,
        now=NOW,
        today=TODAY,
    )
    wb_a = openpyxl.load_workbook(xml_out)
    wb_b = openpyxl.load_workbook(ref_out)
    try:
        ws_a, ws_b = wb_a["Аршин"], wb_b["Аршин"]
        assert ws_a.max_row == ws_b.max_row == len(RECORDS) + 1
        for row in range(1, ws_a.max_row + 1):
            for col in range(1, len(HEADERS) + 1):
                a = ws_a.cell(row=row, column=col)
                b = ws_b.cell(row=row, column=col)
                assert a.value == b.value, (row, col)
                assert a.number_format == b.number_format, (row, col)
    finally:
        wb_a.close()
        wb_b.close()


def test_pyarrow_table_input(tmp_path):
    table = pa.table(
        {
            "row_no": pa.array([7], pa.uint32()),
            "serial": pa.array(["777"], pa.string()),
            "serial_norm": pa.array(["777"], pa.string()),
            "tip": pa.array([""], pa.string()),
            "model": pa.array([""], pa.string()),
            "vri_id": pa.array(["1-9"], pa.string()),
            "mit_number": pa.array(["9-9"], pa.string()),
            "mit_title": pa.array(["Счетчик"], pa.string()),
            "mit_notation": pa.array([""], pa.string()),
            "mi_modification": pa.array([""], pa.string()),
            "mi_number": pa.array(["777"], pa.string()),
            "verification_date": pa.array([dt.date(2025, 2, 3)], pa.date32()),
            "valid_date": pa.array([None], pa.date32()),
            "org_title": pa.array(["Лаборатория"], pa.string()),
            "result_docnum": pa.array([""], pa.string()),
            "applicability": pa.array([1], pa.uint8()),
            "grsi_title": pa.array(["Счетчики"], pa.string()),
            "maker": pa.array(["АО Завод"], pa.string()),
        }
    )
    out = tmp_path / "table.xlsx"
    report = write_arshin_sheet(
        SRC, out, table, layout=LAYOUT, dogovor={}, now=NOW, today=TODAY
    )
    assert report["rows"] == 1
    assert _cell(out, "A2").value == 7
    assert _cell(out, "L2").value == dt.datetime(2025, 2, 3, 0, 0)
    assert _cell(out, "M2").value is None
    assert _cell(out, "N2").value == 0


def test_build_rows_row_numbers_and_dogovor():
    rows = build_arshin_rows(
        RECORDS, layout=LAYOUT, dogovor=DOGAVOR, now=NOW, today=TODAY
    )
    assert [r[0] for r in rows] == [1, 2]
    assert rows[0][1] == "Д-123"
    assert rows[1][1] == "Д-456"
    # row 2 of the sheet is the first record -> MATCH($A2...)
    assert "MATCH($A2" in rows[0][7].text
    assert "MATCH($A3" in rows[1][7].text


def test_short_maker():
    assert short_maker("Общество с ограниченной ответственностью «Р»") == "ООО «Р»"
    assert short_maker("Акционерное общество «Завод»") == "АО «Завод»"
    assert short_maker(None) == ""
    assert len(short_maker("Х" * 200)) == 120
