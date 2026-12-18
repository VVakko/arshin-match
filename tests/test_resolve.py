"""Tests for the graded serial+model GRSI resolver."""

from __future__ import annotations

import argparse
import datetime as dt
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
    GRSI_HEADERS,
    GRSI_SHEET,
    SUMMARY_SHEET,
    Choice,
    ModelIndex,
    NumericSeriesEvidence,
    RegistryNumericSeriesEvidence,
    SerialEvidence,
    VerificationWindows,
    _resolved_pair_choice,
    canon,
    dictionary_query,
    installation_date,
    is_non_meter,
    manufacture_year,
    notation_aliases,
    registration_year,
    registry_query,
    registry_serials_query,
    resolve_choices,
    resolve_rows,
    run,
    strict_model_match,
    verification_windows_query,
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


def billing(row_no: int, tip: str, model: str, year: str = "") -> BillingRow:
    return BillingRow(
        row_no=row_no,
        serial=f"serial-{row_no}",
        serial_norm=f"SERIAL{row_no}",
        tip=tip,
        model=model,
        year=year,
    )


def grsi_value(row: list[object], header: str) -> object:
    return row[GRSI_HEADERS.index(header)]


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
        match(1, "10-01", "НАРТИС-И300", modification="НАРТИС-И300-W132-90"),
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
    assert grsi_value(by_row[1], "Номер ГРСИ") == "10-01"
    assert grsi_value(by_row[1], "Обозначение типа ГРСИ") == "НАРТИС-И300"
    assert grsi_value(by_row[1], "Метод") == "serial_model"
    assert grsi_value(by_row[1], "Модификация") == "НАРТИС-И300-W132-90"
    assert grsi_value(by_row[2], "Номер ГРСИ") == "10-01"
    assert grsi_value(by_row[2], "Метод") == "model_serial_consensus"
    assert grsi_value(by_row[2], "Модификация") == "НАРТИС-И300-W132"
    assert grsi_value(by_row[3], "Номер ГРСИ") == "20-02"
    assert grsi_value(by_row[3], "Метод") == "model_unique"
    assert grsi_value(by_row[3], "Модификация") == "УНИК-1"
    assert grsi_value(by_row[4], "Номер ГРСИ") == "40-04"
    assert grsi_value(by_row[4], "Метод") == "model_ambiguous"
    assert grsi_value(by_row[4], "Решение") == "проверить"
    assert grsi_value(by_row[4], "Альтернативы") == "30-03"
    assert grsi_value(by_row[5], "Номер ГРСИ") == ""
    assert grsi_value(by_row[5], "Решение") == "не ПУ"
    assert grsi_value(by_row[6], "Номер ГРСИ") == "99-99"
    assert grsi_value(by_row[6], "Метод") == "serial_unconfirmed"
    assert grsi_value(by_row[7], "Номер ГРСИ") == ""
    assert grsi_value(by_row[7], "Решение") == "нет кандидата"
    assert resolution.report["with_grsi"] == 5
    assert resolution.report["without_grsi"] == 2
    assert len(resolution.rows) == len(billing_rows)


def test_is_non_meter_covers_calculation_models():
    assert is_non_meter("Что угодно", "Нет ПУ")
    assert is_non_meter("Что угодно", "Без ПУ")
    assert is_non_meter("Что угодно", "Покупка РГ")
    assert is_non_meter("Что угодно", "покупка рг")
    assert not is_non_meter("НАРТИС-И300", "НАРТИС-И300-W132")


def test_ambiguous_serial_model_hit_requires_review():
    rows = [billing(1, "ЦЭ2727У", "ЦЭ2727У")]
    matches = [match(1, "1-01", "ЦЭ2727У"), match(1, "2-02", "ЦЭ2727У")]
    index = ModelIndex([registry_row("1-01", "ЦЭ2727У")], [])
    resolution = resolve_rows(rows, matches, index)
    row = resolution.rows[0]
    assert grsi_value(row, "Номер ГРСИ") == "2-02"  # calibrated fallback
    assert grsi_value(row, "Решение") == "проверить"
    assert grsi_value(row, "Метод") == "serial_model_ambiguous"
    assert grsi_value(row, "Альтернативы") == "1-01"


def test_raw_serial_and_repeated_history_disambiguate_strict_hits():
    rows = [
        BillingRow(1, "00123", "123", "ЦЭ2727У", "ЦЭ2727У"),
        BillingRow(2, "00456", "456", "ЦЭ2727У", "ЦЭ2727У"),
    ]

    def raw_match(row_no: int, grsi: str, serial: str, suffix: str) -> dict:
        record = match(row_no, grsi, "ЦЭ2727У")
        record["mi_number"] = serial
        record["vri_id"] = f"vri-{row_no}-{grsi}-{suffix}"
        record["org_title"] = f"Поверитель {suffix}"
        record["verification_date"] = f"2024-01-0{suffix}"
        return record

    matches = [
        raw_match(1, "1-01", "00123", "1"),
        raw_match(1, "1-01", "00123", "2"),
        raw_match(1, "2-02", "123", "3"),
        raw_match(2, "1-01", "00456", "1"),
        raw_match(2, "2-02", "456", "2"),
    ]
    index = ModelIndex(
        [registry_row("1-01", "ЦЭ2727У"), registry_row("2-02", "ЦЭ2727У")], []
    )
    resolution = resolve_rows(rows, matches, index)
    by_row = {row[0]: row for row in resolution.rows}
    assert grsi_value(by_row[1], "Номер ГРСИ") == "1-01"
    assert grsi_value(by_row[1], "Метод") == "serial_raw_history"
    assert grsi_value(by_row[1], "Решение") == "авто"
    assert grsi_value(by_row[2], "Метод") == "serial_model_ambiguous"
    assert grsi_value(by_row[2], "Решение") == "проверить"


def test_sparse_model_candidate_requires_review():
    index = ModelIndex(
        [registry_row("1-01", "РЕДКИЙ-1")],
        [dictionary_row("1-01", "РЕДКИЙ-1", "РЕДКИЙ-1", 1)],
    )
    resolution = resolve_rows([billing(1, "РЕДКИЙ-1", "РЕДКИЙ-1")], [], index)
    assert grsi_value(resolution.rows[0], "Номер ГРСИ") == "1-01"
    assert grsi_value(resolution.rows[0], "Решение") == "проверить"
    assert grsi_value(resolution.rows[0], "Метод") == "model_sparse"


def test_dominant_model_majority_is_automatic():
    target = billing(1, "ЦЭ2727У", "ЦЭ2727У")
    key = (target.tip, target.model)
    labels = Counter({"60947-15": 100, "38192-08": 1})
    evidence = SerialEvidence([], {}, {key: labels})
    choice = evidence.choice(target, labels)
    assert choice.grsi == "60947-15"
    assert choice.method == "model_serial_majority"
    assert choice.status == "авто"


def _reregistration_conflict(
    grsi_old: str, grsi_new: str, target: BillingRow, windows=None
) -> list[object]:
    """Same billing pair with strict labels split over two registrations."""

    tip, model = "ЕВРОАЛЬФА", "ЕвроАльфа EA"
    rows = [billing(n, tip, model) for n in range(1, 9)] + [target]
    matches = [match(n, grsi_old, "ЕвроАльфа") for n in range(1, 6)] + [
        match(n, grsi_new, "ЕвроАльфа") for n in range(6, 9)
    ]
    index = ModelIndex(
        [registry_row(grsi_old, "ЕвроАльфа"), registry_row(grsi_new, "ЕвроАльфа")],
        [],
    )
    resolution = resolve_rows(rows, matches, index, windows=windows)
    return {row[0]: row for row in resolution.rows}[9]


def _conflict_target(year: str = "", installed: str = "") -> BillingRow:
    return BillingRow(
        row_no=9,
        serial="serial-9",
        serial_norm="SERIAL9",
        tip="ЕВРОАЛЬФА",
        model="ЕвроАльфа EA",
        year=year,
        installed=installed,
    )


def test_registration_year_from_number_suffix():
    assert registration_year("16666-07") == 2007
    assert registration_year("16666-97") == 1997
    assert registration_year("2777-71") == 1971
    assert registration_year("86200-22") == 2022
    assert registration_year("без номера") is None


def test_billing_date_sanitizers_reject_placeholders():
    assert manufacture_year("1900") is None
    assert manufacture_year("0") is None
    assert manufacture_year("") is None
    assert manufacture_year("2024") == 2024
    assert installation_date("2025-10-07 00:00:00") == dt.date(2025, 10, 7)
    assert installation_date("1900-01-01") is None


def test_registration_date_excludes_later_approval():
    row = _reregistration_conflict(
        "16666-97", "16666-07", _conflict_target(year="1998")
    )
    assert grsi_value(row, "Метод") == "registration_date"
    assert grsi_value(row, "Номер ГРСИ") == "16666-97"
    assert grsi_value(row, "Решение") == "авто"
    assert grsi_value(row, "Альтернативы") == "16666-07"


def test_registration_date_keeps_both_in_force_conflict():
    # 2010: both 1997 and 2007 registrations were in force — production under
    # the older certificate demonstrably continued, so the conflict stands
    row = _reregistration_conflict(
        "16666-97", "16666-07", _conflict_target(year="2010")
    )
    assert grsi_value(row, "Метод") == "model_serial_conflict"


def test_verification_window_density():
    windows = VerificationWindows(
        [
            {"mit_number": "1-01", "y": 2020, "n": 3},
            {"mit_number": "1-01", "y": 2021, "n": 4},
        ]
    )
    assert windows.density("1-01", 2020) == 7
    assert windows.density("1-01", 2021) == 4
    assert windows.density("2-02", 2020) == 0


def test_verification_window_resolves_in_force_conflict():
    windows = VerificationWindows(
        [
            {"mit_number": "16666-97", "y": 2010, "n": 5},
            {"mit_number": "16666-97", "y": 2011, "n": 5},
            {"mit_number": "16666-07", "y": 2010, "n": 500},
            {"mit_number": "16666-07", "y": 2011, "n": 400},
        ]
    )
    row = _reregistration_conflict(
        "16666-97", "16666-07", _conflict_target(year="2010"), windows=windows
    )
    assert grsi_value(row, "Метод") == "verification_window"
    assert grsi_value(row, "Номер ГРСИ") == "16666-07"
    assert grsi_value(row, "Решение") == "авто"


def test_verification_window_needs_dominance():
    windows = VerificationWindows(
        [
            {"mit_number": "16666-97", "y": 2010, "n": 100},
            {"mit_number": "16666-07", "y": 2010, "n": 90},
        ]
    )
    row = _reregistration_conflict(
        "16666-97", "16666-07", _conflict_target(year="2010"), windows=windows
    )
    assert grsi_value(row, "Метод") == "model_serial_conflict"


def test_verification_window_needs_support():
    windows = VerificationWindows(
        [
            {"mit_number": "16666-97", "y": 2010, "n": 1},
            {"mit_number": "16666-07", "y": 2010, "n": 5},
        ]
    )
    row = _reregistration_conflict(
        "16666-97", "16666-07", _conflict_target(year="2010"), windows=windows
    )
    assert grsi_value(row, "Метод") == "model_serial_conflict"


def _pair_without_serial(votes: int, target_year: str = "") -> list[object]:
    """A billing pair whose rows have no serial hits at all.

    The first ``votes`` rows carry a build year that leaves only the older
    registration in force, so the date rule resolves them; the target row has
    no year and can only be covered by the consensus of those resolved labels.
    """

    tip, model = "ЕВРОАЛЬФА", "ЕвроАльфа EA"
    rows = [billing(n, tip, model, year="2000") for n in range(1, votes + 1)]
    rows.append(billing(100, tip, model, year=target_year))
    index = ModelIndex(
        [registry_row("16666-97", "ЕвроАльфа"), registry_row("16666-07", "ЕвроАльфа")],
        [],
    )
    resolution = resolve_rows(rows, [], index)
    return {row[0]: row for row in resolution.rows}[100]


def test_resolved_pair_majority_needs_support():
    row = _pair_without_serial(9)
    assert grsi_value(row, "Метод") == "model_ambiguous"
    assert grsi_value(row, "Решение") == "проверить"


def test_resolved_pair_majority_extends_date_rule_labels():
    row = _pair_without_serial(10)
    assert grsi_value(row, "Метод") == "resolved_pair_majority"
    assert grsi_value(row, "Номер ГРСИ") == "16666-97"
    assert grsi_value(row, "Решение") == "авто"
    assert grsi_value(row, "Уверенность") == "средняя"


def test_resolved_pair_majority_never_overrides_automatic():
    row = _pair_without_serial(10, target_year="2000")
    assert grsi_value(row, "Метод") == "registration_date"


def test_resolved_pair_choice_requires_dominance():
    assert (
        _resolved_pair_choice(Counter({"16666-97": 10, "16666-07": 1}), Counter())
        is None
    )
    winner = _resolved_pair_choice(Counter({"16666-97": 49, "16666-07": 1}), Counter())
    assert winner is not None
    assert winner.grsi == "16666-97"
    assert winner.alternatives == ("16666-07",)


def test_resolved_pair_choice_blocked_by_split_strict_labels():
    # re-registered model with a real minority cluster (Меркурий 230 case):
    # leave-one-out measured 28.6% here, so disagreeing serial labels veto
    pool = Counter({"23345-07": 50, "80590-20": 1})
    strict = Counter({"23345-07": 50, "80590-20": 2})
    assert _resolved_pair_choice(pool, strict) is None


def test_registration_date_installation_date_fallback():
    row = _reregistration_conflict(
        "16666-97", "16666-07", _conflict_target(installed="2005-01-01")
    )
    assert grsi_value(row, "Метод") == "registration_date"
    assert grsi_value(row, "Номер ГРСИ") == "16666-97"


def test_registration_date_ignores_placeholder_year():
    row = _reregistration_conflict(
        "16666-97", "16666-07", _conflict_target(year="1900")
    )
    assert grsi_value(row, "Метод") == "model_serial_conflict"


def test_registration_date_keeps_cross_base_conflict():
    # both bases were in force in 2011: nothing is excluded, review stands
    row = _reregistration_conflict(
        "19249-00", "37723-08", _conflict_target(year="2011")
    )
    assert grsi_value(row, "Метод") == "model_serial_conflict"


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

    assert grsi_value(by_row[1000], "Номер ГРСИ") == "1-01"
    assert grsi_value(by_row[1000], "Решение") == "авто"
    assert grsi_value(by_row[1000], "Уверенность") == "средняя"
    assert grsi_value(by_row[1000], "Метод") == "serial_numeric_series"
    assert "скрытая проверка кандидата" in grsi_value(by_row[1000], "Основание")

    assert grsi_value(by_row[1001], "Решение") == "проверить"
    assert grsi_value(by_row[1001], "Метод") == "model_serial_conflict"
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
    assert grsi_value(by_row[1000], "Метод") == "model_serial_conflict"
    assert grsi_value(by_row[1000], "Решение") == "проверить"
    audit = resolution.report["historical_audit"]["numeric_series"]
    assert audit["accepted_candidates"] == 0


def test_numeric_series_uses_validated_full_model_aliases():
    rows, matches, _ = _numeric_series_case(30)
    for index in range(1, 60, 2):
        billing_row = rows[index]
        rows[index] = BillingRow(
            billing_row.row_no,
            billing_row.serial,
            billing_row.serial_norm,
            "ДРУГОЙ ТИП",
            "ЧИСЛОВАЯ МОДЕЛЬ",
        )
    trusted = {record["row_no"]: record["mit_number"] for record in matches}
    current = Choice(
        grsi="2-02",
        status="проверить",
        confidence="низкая",
        method="model_serial_conflict",
    )
    pair_evidence = NumericSeriesEvidence(rows, trusted)
    alias_evidence = NumericSeriesEvidence(rows, trusted, scope="model_alias")

    assert pair_evidence.audit(rows[60], current) is current
    choice = alias_evidence.audit(rows[60], current)
    assert choice.grsi == "1-01"
    assert choice.method == "serial_numeric_alias"
    assert choice.status == "авто"


def test_full_registry_series_excludes_own_serial_during_validation():
    rows, matches, _ = _numeric_series_case(30)
    _, by_row, trusted, pair_labels = resolve_choices(rows, matches)
    serials = [
        {
            "mit_number": record["mit_number"],
            "mit_notation": record["mit_notation"],
            "mi_modification": record["mi_modification"],
            "mi_number": record["mi_number"],
        }
        for record in matches
    ]
    evidence = RegistryNumericSeriesEvidence(
        rows, by_row, trusted, pair_labels, serials
    )
    current = Choice(
        grsi="2-02",
        status="проверить",
        confidence="низкая",
        method="model_serial_conflict",
    )
    choice = evidence.audit(rows[60], current)
    assert choice.grsi == "1-01"
    assert choice.method == "serial_numeric_registry"
    assert choice.status == "авто"
    assert evidence.report()["source_records"] == 60


def test_numeric_series_rejects_a_competitor_at_the_boundary_tie():
    values = [(number, str(number), "1-01") for number in range(90, 100)]
    values.append((110, "110", "2-02"))
    model = ([entry[0] for entry in values], values)
    assert NumericSeriesEvidence._nearest(model, "100") == ("", 0)


def test_queries_use_configured_database():
    assert "custom_db.grsi" in registry_query("custom_db")
    assert "custom_db.poverki" in dictionary_query("custom_db")
    assert "custom_db.poverki" in verification_windows_query("custom_db")
    serial_query = registry_serials_query("custom_db", [("1-01", "НЕВА", "МОД 'А'")])
    assert "custom_db.poverki" in serial_query
    group_by = "GROUP BY mit_number, mit_notation, mi_modification, mi_number"
    assert group_by in serial_query
    with pytest.raises(ValueError):
        registry_serials_query("custom_db", [])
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
    monkeypatch.setattr(
        "arshin_match.resolve.load_verification_windows",
        lambda client: VerificationWindows([]),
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
        worksheet = workbook[GRSI_SHEET]
        assert worksheet.max_row == 8  # seven billing rows + header
        headers = [cell.value for cell in next(worksheet.iter_rows(max_row=1))]
        assert headers == list(GRSI_HEADERS)
        assert headers[2:9] == [
            "Тип ПУ из Биллинга",
            "Модель из Биллинга",
            "Номер ГРСИ",
            "Решение",
            "Уверенность",
            "Обозначение типа ГРСИ",
            "Модификация",
        ]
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
