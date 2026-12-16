"""Tests for the graded serial+model GRSI resolver."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from arshin_match.config import load_settings
from arshin_match.match import BillingRow
from arshin_match.resolve import (
    CANDIDATES_SHEET,
    GRSI_SHEET,
    SUMMARY_SHEET,
    ModelIndex,
    NumericSeriesEvidence,
    SerialEvidence,
    canon,
    dictionary_query,
    notation_aliases,
    registry_query,
    resolve_rows,
    run,
    strict_model_match,
)

FIXTURES = Path(__file__).parent / "fixtures"
SRC = FIXTURES / "mini-billing.xlsx"
SETTINGS = load_settings(environ={"ARSHIN_CH_URL": "http://db.test:8123/"})
ELECTRIC_TITLE = "Счетчики электрической энергии"


def registry_row(grsi: str, notation: str) -> dict:
    return {
        "grsi": grsi,
        "title": ELECTRIC_TITLE,
        "notation": notation,
        "maker": f"Maker {grsi}",
        "status": "Действует",
        "pub_date": None,
    }


def dictionary_row(
    grsi: str, notation: str, modification: str, records: int = 1
) -> dict:
    return {
        "mit_number": grsi,
        "mit_title": ELECTRIC_TITLE,
        "mit_notation": notation,
        "mi_modification": modification,
        "records": records,
        "serials": records,
    }


def billing(row_no: int, tip: str, model: str) -> BillingRow:
    return BillingRow(
        row_no=row_no,
        serial=f"serial-{row_no}",
        serial_norm=f"SERIAL{row_no}",
        tip=tip,
        model=model,
    )


def match(row_no: int, grsi: str, notation: str, modification: str = "") -> dict:
    return {
        "row_no": row_no,
        "vri_id": f"vri-{row_no}",
        "mit_number": grsi,
        "mit_title": ELECTRIC_TITLE,
        "mit_notation": notation,
        "mi_modification": modification,
        "mi_number": f"serial-{row_no}",
        "verification_date": None,
        "valid_date": None,
        "grsi_title": ELECTRIC_TITLE,
        "maker": "Maker",
    }


def test_canon_handles_homoglyphs_and_o_zero():
    assert canon("НЕВА 303 1SO") == canon("НЕВА 303 1S0")
    assert canon("CE 101") == canon("СЕ-101")


def test_notation_aliases_split_type_lists():
    aliases = notation_aliases("МИР С-04, МИР С-05; МИР С-07")
    assert canon("МИР С-04") in aliases
    assert canon("МИР С-05") in aliases
    assert canon("МИР С-07") in aliases


def test_strict_match_does_not_merge_ce2727_variants():
    assert strict_model_match("ЦЭ2727У", "ЦЭ2727У", "ЦЭ2727У", "ЦЭ2727У")
    assert not strict_model_match("ЦЭ2727У", "ЦЭ2727У", "ЦЭ2727А", "ЦЭ2727А")
    assert strict_model_match("НАРТИС-И300", "НАРТИС-И300-W132", "НАРТИС-И300", "")


def test_model_index_exact_and_frequency_tie_break():
    index = ModelIndex(
        [registry_row("1-01", "ДУБЛЬ-1"), registry_row("2-02", "ДУБЛЬ-1")],
        [
            dictionary_row("1-01", "ДУБЛЬ-1", "ДУБЛЬ-1", 5),
            dictionary_row("2-02", "ДУБЛЬ-1", "ДУБЛЬ-1", 10),
        ],
    )
    candidates = index.candidates("ДУБЛЬ-1", "ДУБЛЬ-1")
    assert [candidate.grsi for candidate in candidates[:2]] == ["2-02", "1-01"]
    assert candidates[0].quality == candidates[1].quality == 125


def test_model_index_uses_longest_specific_prefix():
    index = ModelIndex(
        [registry_row("1-01", "НАРТИС-И300"), registry_row("2-02", "НАРТИС")],
        [],
    )
    candidates = index.candidates("НАРТИС-И300", "НАРТИС-И300-W132")
    assert candidates[0].grsi == "1-01"
    assert candidates[0].match_kind == "tip_exact"


def test_resolution_evidence_layers_and_non_meter_rows():
    billing_rows = [
        billing(1, "НАРТИС-И300", "НАРТИС-И300-W132"),
        billing(2, "НАРТИС-И300", "НАРТИС-И300-W132"),
        billing(3, "УНИК-1", "УНИК-1"),
        billing(4, "ДУБЛЬ-1", "ДУБЛЬ-1"),
        billing(5, "Бесприборное потребление", "Нет ПУ"),
        billing(6, "НЕИЗВЕСТНО", "НЕИЗВЕСТНО"),
        billing(7, "НЕИЗВЕСТНО", "НЕИЗВЕСТНО"),
    ]
    matches = [
        match(1, "10-01", "НАРТИС-И300"),
        match(6, "99-99", "ДРУГОЙ ПРИБОР"),
    ]
    index = ModelIndex(
        [
            registry_row("10-01", "НАРТИС-И300"),
            registry_row("20-02", "УНИК-1"),
            registry_row("30-03", "ДУБЛЬ-1"),
            registry_row("40-04", "ДУБЛЬ-1"),
        ],
        [
            dictionary_row("10-01", "НАРТИС-И300", "НАРТИС-И300-W132", 100),
            dictionary_row("20-02", "УНИК-1", "УНИК-1", 20),
            dictionary_row("30-03", "ДУБЛЬ-1", "ДУБЛЬ-1", 3),
            dictionary_row("40-04", "ДУБЛЬ-1", "ДУБЛЬ-1", 8),
        ],
    )

    resolution = resolve_rows(billing_rows, matches, index)
    by_row = {row[0]: row for row in resolution.rows}
    assert by_row[1][4] == "10-01" and by_row[1][7] == "serial_model"
    assert by_row[2][4] == "10-01" and by_row[2][7] == "model_serial_consensus"
    assert by_row[3][4] == "20-02" and by_row[3][7] == "model_unique"
    assert by_row[4][4] == "40-04" and by_row[4][7] == "model_ambiguous"
    assert by_row[4][5] == "проверить" and by_row[4][10] == "30-03"
    assert by_row[5][4] == "" and by_row[5][5] == "не ПУ"
    assert by_row[6][4] == "99-99" and by_row[6][7] == "serial_unconfirmed"
    assert by_row[7][4] == "" and by_row[7][5] == "нет кандидата"
    assert resolution.report["with_grsi"] == 5
    assert resolution.report["without_grsi"] == 2
    assert len(resolution.rows) == len(billing_rows)


def test_ambiguous_serial_model_hit_requires_review():
    rows = [billing(1, "ЦЭ2727У", "ЦЭ2727У")]
    matches = [match(1, "1-01", "ЦЭ2727У"), match(1, "2-02", "ЦЭ2727У")]
    index = ModelIndex([registry_row("1-01", "ЦЭ2727У")], [])
    resolution = resolve_rows(rows, matches, index)
    assert resolution.rows[0][4] == "2-02"  # deterministic calibrated fallback
    assert resolution.rows[0][5] == "проверить"
    assert resolution.rows[0][7] == "serial_model_ambiguous"
    assert resolution.rows[0][10] == "1-01"


def test_sparse_model_candidate_requires_review():
    index = ModelIndex(
        [registry_row("1-01", "РЕДКИЙ-1")],
        [dictionary_row("1-01", "РЕДКИЙ-1", "РЕДКИЙ-1", 1)],
    )
    resolution = resolve_rows([billing(1, "РЕДКИЙ-1", "РЕДКИЙ-1")], [], index)
    assert resolution.rows[0][4] == "1-01"
    assert resolution.rows[0][5] == "проверить"
    assert resolution.rows[0][7] == "model_sparse"


def test_dominant_model_majority_is_automatic():
    target = billing(1, "ЦЭ2727У", "ЦЭ2727У")
    key = (target.tip, target.model)
    labels = Counter({"60947-15": 100, "38192-08": 1})
    evidence = SerialEvidence([], {}, {key: labels})
    choice = evidence.choice(target, labels)
    assert choice.grsi == "60947-15"
    assert choice.method == "model_serial_majority"
    assert choice.status == "авто"


def test_serial_prefix_beats_undecided_model_majority():
    key = ("МОДЕЛЬ-1", "МОДЕЛЬ-1")
    rows = [
        billing(1, *key),
        billing(2, *key),
        billing(3, *key),
        billing(4, *key),
    ]
    rows[0] = BillingRow(1, "00010001", "10001", *key)
    rows[1] = BillingRow(2, "00010002", "10002", *key)
    rows[2] = BillingRow(3, "00010003", "10003", *key)
    rows[3] = BillingRow(4, "90020001", "90020001", *key)
    trusted = {1: "1-01", 2: "1-01", 3: "1-01", 4: "2-02"}
    labels = Counter({"1-01": 50, "2-02": 50})
    evidence = SerialEvidence(rows, trusted, {key: labels})
    target = BillingRow(5, "00019999", "9999", *key)
    choice = evidence.choice(target, labels)
    assert choice.grsi == "1-01"
    assert choice.method == "serial_prefix"
    assert choice.status == "авто"


def _numeric_series_case(per_candidate: int):
    tip = model = "ЧИСЛОВАЯ-МОДЕЛЬ"
    rows = []
    matches = []
    row_no = 1
    for base, grsi in ((100000, "1-01"), (900000, "2-02")):
        for index in range(per_candidate):
            number = base + index * 2
            serial = f"0{number}"
            rows.append(BillingRow(row_no, serial, str(number), tip, model))
            record = match(row_no, grsi, model, model)
            record["mi_number"] = serial
            matches.append(record)
            row_no += 1
    rows.extend(
        [
            BillingRow(1000, "100015", "100015", tip, model),
            BillingRow(1001, "100500", "100500", tip, model),
        ]
    )
    index = ModelIndex([registry_row("1-01", model), registry_row("2-02", model)], [])
    return rows, matches, index


def test_numeric_series_recovers_history_but_does_not_extrapolate():
    rows, matches, index = _numeric_series_case(30)
    resolution = resolve_rows(rows, matches, index)
    by_row = {row[0]: row for row in resolution.rows}

    assert by_row[1000][4] == "1-01"
    assert by_row[1000][5] == "авто"
    assert by_row[1000][6] == "средняя"
    assert by_row[1000][7] == "serial_numeric_series"
    assert "скрытая проверка кандидата" in by_row[1000][8]

    assert by_row[1001][5] == "проверить"
    assert by_row[1001][7] == "model_serial_conflict"
    audit = resolution.report["historical_audit"]["numeric_series"]
    assert audit["accepted_candidates"] == 2
    assert audit["validation"]["correct"] == audit["validation"]["total"]
    assert {candidate["grsi"] for candidate in audit["candidates"]} == {
        "1-01",
        "2-02",
    }


def test_numeric_series_requires_calibrated_support():
    rows, matches, index = _numeric_series_case(5)
    resolution = resolve_rows(rows, matches, index)
    by_row = {row[0]: row for row in resolution.rows}
    assert by_row[1000][7] == "model_serial_conflict"
    assert by_row[1000][5] == "проверить"
    audit = resolution.report["historical_audit"]["numeric_series"]
    assert audit["accepted_candidates"] == 0


def test_numeric_series_rejects_a_competitor_at_the_boundary_tie():
    values = [(number, str(number), "1-01") for number in range(90, 100)]
    values.append((110, "110", "2-02"))
    model = ([entry[0] for entry in values], values)
    assert NumericSeriesEvidence._nearest(model, "100") == ("", 0)


def test_queries_use_configured_database():
    assert "custom_db.grsi" in registry_query("custom_db")
    assert "custom_db.poverki" in dictionary_query("custom_db")
    with pytest.raises(ValueError):
        registry_query("bad; DROP TABLE grsi")


def test_cached_match_run_writes_resolution_sheets(tmp_path, monkeypatch, capsys):
    matches_path = tmp_path / "matches.parquet"
    pq.write_table(pa.table({"row_no": pa.array([], type=pa.uint32())}), matches_path)
    monkeypatch.setattr(
        "arshin_match.resolve.load_model_tables",
        lambda client: (
            [registry_row("10-01", "НАРТИС-И300")],
            [dictionary_row("10-01", "НАРТИС-И300", "НАРТИС-И300-W132")],
        ),
    )
    out = tmp_path / "resolved.xlsx"
    args = argparse.Namespace(
        in_file=str(SRC),
        sheet=None,
        out=str(out),
        columns_map=None,
        matches_parquet=str(matches_path),
        json=False,
        dry_run=False,
    )
    source_bytes = SRC.read_bytes()
    assert run(args, SETTINGS) == 0
    capsys.readouterr()
    assert SRC.read_bytes() == source_bytes

    workbook = openpyxl.load_workbook(out, read_only=True)
    try:
        assert GRSI_SHEET in workbook.sheetnames
        assert CANDIDATES_SHEET in workbook.sheetnames
        assert SUMMARY_SHEET in workbook.sheetnames
        assert workbook[GRSI_SHEET].max_row == 8  # seven billing rows + header
    finally:
        workbook.close()


def test_dry_run_does_not_touch_database(tmp_path, capsys):
    args = argparse.Namespace(
        in_file=str(SRC),
        sheet=None,
        out=str(tmp_path / "unused.xlsx"),
        columns_map=None,
        matches_parquet=None,
        json=True,
        dry_run=True,
    )
    assert run(args, SETTINGS) == 0
    assert '"dry_run": true' in capsys.readouterr().out
    assert not (tmp_path / "unused.xlsx").exists()
