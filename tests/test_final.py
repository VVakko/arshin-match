"""Tests for the «Финал» sheet: one row per billing row.

The priority tuple: a meter beats АИИС/test installations, a record whose
type agrees with the billing «Тип ПУ»/«Модель» beats a serial-number
collision with another type, a valid verification beats an expired one,
the freshest date wins, and the registry number plus modification make the
choice deterministic.  The written sheet is read back with ``openpyxl``
and compared with the expected values and formats; the foreign parts of
the source workbook must survive byte-for-byte.
"""

from __future__ import annotations

import datetime as dt
import zipfile
from pathlib import Path

import openpyxl
import pyarrow as pa
import pytest

from arshin_match.final import (
    FINAL_HEADERS,
    NO_HIT,
    build_final_rows,
    cmp_key,
    final_key,
    is_meter,
    model_match,
    pick_final_record,
    write_final_sheet,
)
from arshin_match.match import BillingRow, read_billing
from arshin_match.xlsxwrite import (
    DATE_FMT,
    DateCell,
    XlsxWriteError,
    write_arshin_sheet,
)

FIXTURES = Path(__file__).parent / "fixtures"
SRC = FIXTURES / "mini-billing.xlsx"

TODAY = dt.date(2026, 12, 14)


def rec(**overrides) -> dict:
    """One match record with sane defaults; override what the test needs."""
    record = {
        "row_no": 1,
        "serial": "",
        "serial_norm": "",
        "tip": "",
        "model": "",
        "vri_id": "",
        "mit_number": "",
        "mit_title": "Счетчик электрической энергии",
        "mit_notation": "",
        "mi_modification": "",
        "mi_number": "",
        "verification_date": None,
        "valid_date": None,
        "org_title": "",
        "result_docnum": "",
        "applicability": 1,
        "grsi_title": "",
        "maker": "",
    }
    record.update(overrides)
    return record


BILLING = [
    BillingRow(
        row_no=1,
        serial="023252002869",
        serial_norm="23252002869",
        tip="НАРТИС-И300",
        model="НАРТИС-И300-W132",
        dogovor="Д-1",
    ),
    BillingRow(
        row_no=2,
        serial="01 052 136",
        serial_norm="1052136",
        tip="СЕ101",
        model="S10 450",
        dogovor="Д-2",
    ),
    BillingRow(row_no=3, serial="999", serial_norm="999", dogovor="Д-3"),
]

MATCHES = [
    # row 1: АИИС (valid, fresher) vs the meter itself (valid, model matches)
    rec(
        row_no=1,
        vri_id="aiis",
        mit_title="Система АИИС КУЭ",
        mit_number="55555-21",
        grsi_title="Системы автоматизированные",
        verification_date=dt.date(2026, 2, 1),
        valid_date=dt.date(2032, 2, 1),
    ),
    rec(
        row_no=1,
        vri_id="meter",
        mit_title="Счетчик электрической энергии",
        mit_number="79430-20",
        mit_notation="НАРТИС-И300",
        mi_modification="W132",
        grsi_title="Счетчики статические",
        verification_date=dt.date(2024, 5, 1),
        valid_date=dt.date(2034, 5, 1),
    ),
    # row 2: a single expired verification
    rec(
        row_no=2,
        vri_id="exp",
        mit_title="Счетчик",
        mit_number="22222-20",
        verification_date=dt.date(2019, 1, 9),
        valid_date=dt.date(2021, 1, 9),
    ),
    # row 3: no records at all
]


# -- priority tuple (calibrated) ------------------------------------------------


def test_meter_beats_installation():
    installation = rec(
        vri_id="aiis",
        mit_title="Система АИИС КУЭ",
        verification_date=dt.date(2026, 1, 1),
        valid_date=dt.date(2030, 1, 1),
    )
    meter = rec(
        vri_id="meter",
        mit_title="Счетчик электрической энергии НЕВА",
        verification_date=dt.date(2020, 1, 1),
        valid_date=None,
    )
    assert pick_final_record([installation, meter], today=TODAY)["vri_id"] == "meter"


def test_valid_beats_expired():
    older_valid = rec(
        vri_id="valid",
        verification_date=dt.date(2024, 1, 1),
        valid_date=dt.date(2034, 1, 1),
    )
    fresher_expired = rec(
        vri_id="expired",
        verification_date=dt.date(2025, 6, 1),
        valid_date=dt.date(2025, 12, 1),
    )
    best = pick_final_record([fresher_expired, older_valid], today=TODAY)
    assert best["vri_id"] == "valid"


def test_freshest_date_wins_and_missing_date_loses():
    old = rec(vri_id="old", verification_date=dt.date(2019, 5, 1))
    new = rec(vri_id="new", verification_date=dt.date(2023, 5, 1))
    assert pick_final_record([old, new], today=TODAY)["vri_id"] == "new"
    nodate = rec(vri_id="nodate", verification_date=None)
    assert pick_final_record([nodate, old], today=TODAY)["vri_id"] == "old"


def test_model_match_beats_registry_number():
    matching = rec(
        vri_id="match",
        mit_number="11111-11",
        mit_notation="СМ40x",
        verification_date=dt.date(2024, 1, 1),
    )
    other = rec(
        vri_id="other",
        mit_number="99999-99",
        mit_notation="ИКС-300",
        verification_date=dt.date(2024, 1, 1),
    )
    best = pick_final_record([other, matching], tip="СМ40x-07", today=TODAY)
    assert best["vri_id"] == "match"


def test_model_match_beats_valid_and_fresh():
    """A matching type describes the billed meter; a non-matching record
    is a serial collision with another device and must not win on date."""
    matching_expired = rec(
        vri_id="match",
        mit_notation="СМ40x",
        verification_date=dt.date(2020, 1, 1),
        valid_date=dt.date(2022, 1, 1),
    )
    other_valid = rec(
        vri_id="other",
        mit_notation="ИКС-300",
        verification_date=dt.date(2026, 1, 1),
        valid_date=dt.date(2032, 1, 1),
    )
    best = pick_final_record(
        [other_valid, matching_expired], tip="СМ40x-07", today=TODAY
    )
    assert best["vri_id"] == "match"


def test_deterministic_tiebreak_by_number_and_modification():
    a = rec(vri_id="a", mit_number="11111-11", mi_modification="A")
    b = rec(vri_id="b", mit_number="22222-22", mi_modification="B")
    assert pick_final_record([a, b], today=TODAY)["vri_id"] == "b"
    assert pick_final_record([b, a], today=TODAY)["vri_id"] == "b"
    same_number = rec(vri_id="c", mit_number="22222-22", mi_modification="C")
    assert pick_final_record([b, same_number], today=TODAY)["vri_id"] == "c"


def test_final_key_orders_meter_valid_fresh():
    good = rec(
        mit_title="Счетчик",
        valid_date=dt.date(2030, 1, 1),
        verification_date=dt.date(2025, 1, 1),
    )
    bad = rec(
        mit_title="АИИС КУЭ",
        valid_date=None,
        verification_date=dt.date(2026, 1, 1),
    )
    assert final_key(good, today=TODAY) > final_key(bad, today=TODAY)


def test_pick_empty_raises():
    with pytest.raises(ValueError):
        pick_final_record([], today=TODAY)


# -- calibrated predicates -------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Счетчики электрической энергии однофазные", True),
        ("Счётчик", True),
        (" сч е т ч и к 55 ", True),
        ("АИИС КУЭ", False),
        ("Установки для поверки счетчиков", False),
        ("Электросчетчик", False),  # calibrated prefix rule
    ],
)
def test_is_meter(title, expected):
    assert is_meter(title) is expected


@pytest.mark.parametrize(
    ("tip", "model", "notation", "modification", "expected"),
    [
        ("НАРТИС-И300", "НАРТИС-И300-W132", "НАРТИС-И300", "", True),
        ("СЕ101", "S10 450", "СМ40x", "", False),
        ("И672", "старый", "И672", "", True),
        ("", "", "", "W132", False),  # modification shorter than 6
        ("СЕ101", "НАРТИС-И300-W132", "", "НАРТИС-И300", True),
        ("АБВГД", "", "АБВ", "", False),  # designation shorter than 4
        ("СЕ 101", "", "СЕ101", "", True),  # whitespace stripped
        # registry dirt must not hide a real agreement (cmp_key):
        ("МИРТЕК-32-РУ", "Миртек-32-РУ-W32-A0.5R1", '"МИРТЕК-32-РУ"', "", True),
        ("СЕ 101", "CE101 R5.1 145 M6", "СЕ 101", "", True),  # Cyrillic/Latin Е
        ("CE 101", "", "СЕ 101", "", True),  # Cyrillic/Latin С
        ("СМ40x", "SM402DS-22A43R45", "СМ40x", "", True),  # СМ ↔ SM
        ("СОЛО", "СОЛО", "Меркурий 201", "Меркурий 201.5", False),  # real mismatch
    ],
)
def test_model_match(tip, model, notation, modification, expected):
    assert model_match(tip, model, notation, modification) is expected


def test_cmp_key_folds_quotes_homoglyphs_and_yo():
    assert cmp_key('"МИРТЕК-32-РУ"') == cmp_key("МИРТЕК 32 РУ")
    assert cmp_key("СЕ 101") == cmp_key("CE101")
    assert cmp_key("СЧЁТЧИК") == cmp_key("Счетчик")


# -- row building ----------------------------------------------------------------


def test_row_count_equals_billing_rows():
    rows = build_final_rows(BILLING, MATCHES, today=TODAY)
    assert len(rows) == len(BILLING)
    assert len(build_final_rows(BILLING, [], today=TODAY)) == len(BILLING)


def test_no_hit_row_is_empty_with_reason():
    rows = build_final_rows(BILLING, MATCHES, today=TODAY)
    row3 = rows[2]
    assert row3[:5] == [3, "Д-3", "999", "", ""]
    assert row3[5:13] == [""] * 8
    assert row3[13] == NO_HIT


def test_picked_values_and_reason():
    rows = build_final_rows(BILLING, MATCHES, today=TODAY)
    row1 = rows[0]
    assert row1[0] == 1
    assert row1[5] == "79430-20"  # the meter, not the АИИС
    assert row1[6] == "Счетчики статические"  # «Наименование» = grsi title
    assert row1[7] == "НАРТИС-И300"
    assert row1[8] == "W132"
    assert row1[9] == DateCell(dt.date(2024, 5, 1))
    assert row1[10] == DateCell(dt.date(2034, 5, 1))
    assert row1[11] == 1
    assert row1[12] == 2  # two distinct registry numbers among candidates
    assert row1[13] == "действующая, модель совпала"
    row2 = rows[1]
    assert row2[11] == 0
    assert row2[12] == 1
    assert row2[13] == "последняя поверка, модель не совпала"


def test_order_follows_billing_rows():
    rows = build_final_rows(BILLING, list(reversed(MATCHES)), today=TODAY)
    assert [r[0] for r in rows] == [1, 2, 3]


def test_pyarrow_table_input():
    table = pa.table(
        {
            "row_no": pa.array([1], pa.uint32()),
            "mit_title": pa.array(["Счетчик"], pa.string()),
            "mit_number": pa.array(["1-1"], pa.string()),
            "grsi_title": pa.array(["Счетчики"], pa.string()),
            "mit_notation": pa.array([""], pa.string()),
            "mi_modification": pa.array([""], pa.string()),
            "verification_date": pa.array([dt.date(2025, 2, 3)], pa.date32()),
            "valid_date": pa.array([None], pa.date32()),
        }
    )
    rows = build_final_rows([BILLING[0]], table, today=TODAY)
    assert len(rows) == 1
    assert rows[0][5] == "1-1"
    assert rows[0][11] == 0  # valid_date NULL -> Пригоден 0
    assert rows[0][12] == 1  # one candidate, one registry number
    assert rows[0][13] == "последняя поверка, модель не совпала"


def test_read_billing_integration_row_count():
    extract = read_billing(SRC)
    rows = build_final_rows(extract.rows, [], today=TODAY)
    assert len(rows) == len(extract.rows) == 7


# -- sheet writing -----------------------------------------------------------------


def _write(tmp_path: Path, billing=None, matches=None, **kwargs) -> Path:
    out = tmp_path / "final.xlsx"
    kwargs.setdefault("today", TODAY)
    write_final_sheet(
        SRC,
        out,
        BILLING if billing is None else billing,
        MATCHES if matches is None else matches,
        **kwargs,
    )
    return out


def _rows(path: Path, name: str = "Финал"):
    workbook = openpyxl.load_workbook(path)
    try:
        return [[c.value for c in row] for row in workbook[name].iter_rows()]
    finally:
        workbook.close()


def _cell(path: Path, ref: str):
    workbook = openpyxl.load_workbook(path)
    try:
        return workbook["Финал"][ref]
    finally:
        workbook.close()


def test_sheet_appended_with_headers(tmp_path):
    out = _write(tmp_path)
    rows = _rows(out)
    assert rows[0] == list(FINAL_HEADERS)
    assert len(rows) == len(BILLING) + 1
    workbook = openpyxl.load_workbook(out)
    try:
        assert "Биллинг" in workbook.sheetnames
        assert "Служебное" in workbook.sheetnames
        assert "Финал" in workbook.sheetnames
    finally:
        workbook.close()


def test_row_values_and_date_formats(tmp_path):
    out = _write(tmp_path)
    assert _cell(out, "A2").value == 1
    assert _cell(out, "B2").value == "Д-1"
    assert _cell(out, "C2").value == "023252002869"
    assert _cell(out, "D2").value == "НАРТИС-И300"
    assert _cell(out, "E2").value == "НАРТИС-И300-W132"
    assert _cell(out, "F2").value == "79430-20"
    assert _cell(out, "G2").value == "Счетчики статические"
    assert _cell(out, "H2").value == "НАРТИС-И300"
    assert _cell(out, "I2").value == "W132"
    assert _cell(out, "J2").value == dt.datetime(2024, 5, 1, 0, 0)
    assert _cell(out, "J2").number_format == DATE_FMT
    assert _cell(out, "K2").value == dt.datetime(2034, 5, 1, 0, 0)
    assert _cell(out, "K2").number_format == DATE_FMT
    assert _cell(out, "L2").value == 1
    assert _cell(out, "M2").value == 2  # «Однозначность»: two registry numbers
    assert _cell(out, "N2").value == "действующая, модель совпала"
    # row 3: expired -> Пригоден 0
    assert _cell(out, "L3").value == 0
    assert _cell(out, "M3").value == 1
    assert _cell(out, "N3").value == "последняя поверка, модель не совпала"
    # row 4: no hit -> empty result cells, reason only
    assert _cell(out, "C4").value == "999"
    for ref in ("F4", "G4", "H4", "I4", "J4", "K4", "L4", "M4"):
        assert _cell(out, ref).value is None, ref
    assert _cell(out, "N4").value == NO_HIT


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


def test_replaces_existing_final_sheet(tmp_path):
    first = _write(tmp_path)
    second = tmp_path / "again.xlsx"
    write_final_sheet(first, second, BILLING, MATCHES, today=TODAY)
    workbook = openpyxl.load_workbook(second)
    try:
        assert workbook.sheetnames.count("Финал") == 1
        rows = [[c.value for c in r] for r in workbook["Финал"].iter_rows()]
        assert len(rows) == len(BILLING) + 1
    finally:
        workbook.close()


def test_arshin_and_final_coexist(tmp_path):
    arshin_out = tmp_path / "arshin.xlsx"
    write_arshin_sheet(
        SRC, arshin_out, MATCHES, now=dt.datetime(2026, 12, 14), today=TODAY
    )
    out = tmp_path / "both.xlsx"
    write_final_sheet(arshin_out, out, BILLING, MATCHES, today=TODAY)
    workbook = openpyxl.load_workbook(out)
    try:
        assert "Аршин" in workbook.sheetnames
        assert "Финал" in workbook.sheetnames
    finally:
        workbook.close()


def test_refuses_to_overwrite_input(tmp_path):
    out = _write(tmp_path)
    with pytest.raises(XlsxWriteError):
        write_final_sheet(out, out, BILLING, MATCHES, today=TODAY)
