"""Assign a GRSI number by serial evidence and by the billing meter model.

The calibrated :mod:`arshin_match.match` pipeline is deliberately unchanged.
This module adds a second, explicitly graded resolver for rows whose serial is
absent from the verification snapshot (or whose serial hits are collisions).

A GRSI number identifies an instrument *type*, not an individual meter.  The
resolver therefore builds a compact type dictionary from the whole snapshot::

    mit_notation + mi_modification -> mit_number

and combines it with ``arshin.grsi.notation``.  Exact designations win over
prefixes; a longer, more specific prefix wins over a model family.  When one
model has several historical GRSI registrations, the most frequent candidate
is still shown, but it is marked for review rather than presented as certain.

Evidence levels in the output sheet «ГРСИ»:

* ``serial_model`` — the serial and a strict model comparison agree;
* ``model_serial_consensus`` — other serials of exactly the same billing
  type/model agree on one GRSI number;
* ``serial_prefix`` / ``model_serial_majority`` — calibrated serial-series or
  >=98% model-majority evidence;
* ``serial_numeric_series`` — a bracketed numeric serial run whose historical
  candidate passed per-model leave-one-serial-out validation;
* ``serial_numeric_alias`` / ``serial_numeric_registry`` — the same guarded
  interpolation over full model aliases or exact full-snapshot signatures;
* ``serial_raw_history`` — one raw serial form among strict hits, backed by
  repeated independent verification history;
* ``model_unique`` — one best model candidate with at least five verifications;
* ``model_ambiguous`` / ``serial_model_ambiguous`` — a best guess among
  equivalent registrations, requiring review;
* ``serial_unconfirmed`` — fallback to the calibrated serial-only result;
* ``registration_date`` — for review conflicts, the billing «Год выпуска»
  (or «Дата установки») excludes ГРСИ registrations approved after that
  date: the suffix of a ГРСИ number is its approval year;
* ``verification_window`` — when several registrations were in force at the
  build year, the snapshot's first-verification histogram picks the type that
  entered FGIS around that year (share >=90%, support >=10 serials);
* ``resolved_pair_majority`` — the rest of the billing pair («Тип + Модель»)
  was resolved by serial or date evidence with a >=98% dominant ГРСИ number;
  review rows never vote, so the decision cannot confirm itself, and pairs
  whose strict serial labels disagree are vetoed (measured 28.6%).

The original workbook is never modified.  «ГРСИ» has one row per billing row,
«Кандидаты ГРСИ» is grouped by unique billing type/model (so it stays small),
and «Сводка ГРСИ» contains counts and a leave-one-out self-check against the
strict serial+model labels.  That self-check measures internal consistency;
it is not a replacement for the independent FGIS API reference used by the
calibrated matching rules.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import logging
import re
import sys
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .ch import ClickHouseClient, _check_ident
from .config import Settings, load_settings
from .final import (
    FINAL_HEADERS,
    FINAL_SHEET,
    FINAL_WIDTHS,
    build_final_rows,
    cmp_key,
    pick_final_record,
)
from .load import ensure_schema
from .match import (
    BILLING_TABLE,
    DEFAULT_COLUMNS,
    BillingExtract,
    BillingRow,
    MatchError,
    arshin_layout,
    dogovor_map,
    load_columns_map,
    new_run_id,
    read_billing,
    run_match,
    upload_billing,
)
from .rules import electricity_filter_sql, is_power_meter, normalize_serial
from .xlsxwrite import (
    SHEET_NAME,
    DateCell,
    SheetSpec,
    _as_date,
    _records,
    build_arshin_rows,
    clean_text,
    short_maker,
    write_sheets,
)

logger = logging.getLogger(__name__)

GRSI_SHEET = "ГРСИ"
CANDIDATES_SHEET = "Кандидаты ГРСИ"
SUMMARY_SHEET = "Сводка ГРСИ"

GRSI_HEADERS = (
    "№ строки",
    "Серийный номер",
    "Тип ПУ из Биллинга",
    "Модель из Биллинга",
    "Номер ГРСИ",
    "Решение",
    "Уверенность",
    "Обозначение типа ГРСИ",
    "Модификация",
    "Метод",
    "Основание",
    "Равнозначных кандидатов",
    "Альтернативы",
    "Наименование ГРСИ",
    "Производитель",
    "Статус записи ГРСИ",
    "Найдено поверок по серийнику",
    "Дата поверки",
    "Действ. до",
    "ID поверки",
)
GRSI_WIDTHS = (
    11,
    18,
    28,
    46,
    14,
    16,
    14,
    36,
    40,
    28,
    58,
    14,
    38,
    62,
    44,
    20,
    16,
    13,
    13,
    22,
)

CANDIDATE_HEADERS = (
    "Тип ПУ из Биллинга",
    "Модель из Биллинга",
    "Строк биллинга",
    "Подтверждения по серийникам",
    "Ранг",
    "Номер ГРСИ",
    "Качество совпадения",
    "Совпавшее обозначение",
    "Способ совпадения",
    "Поверок в базе",
    "Серийников в базе",
    "Наименование ГРСИ",
    "Обозначение типа ГРСИ",
    "Производитель",
    "Статус записи ГРСИ",
)
CANDIDATE_WIDTHS = (30, 50, 14, 38, 8, 14, 16, 42, 22, 16, 16, 60, 38, 44, 20)

STATUS_AUTO = "авто"
STATUS_REVIEW = "проверить"
STATUS_UNRESOLVED = "нет кандидата"
STATUS_NOT_METER = "не ПУ"
CONFIDENCE_HIGH = "высокая"
CONFIDENCE_MEDIUM = "средняя"
CONFIDENCE_LOW = "низкая"

# Pair consensus over resolved labels: strict serial labels and the date-rule
# decisions are independent evidence; consensus/majority/numeric labels are
# derived from the same strict serial labels and would double-count them.
RESOLVED_LABEL_METHODS = frozenset(
    {"serial_model", "registration_date", "verification_window"}
)
RESOLVED_PAIR_MIN_SUPPORT = 10
RESOLVED_PAIR_DOMINANCE = 0.98


def registry_query(database: str = "arshin") -> str:
    """Read every registry field used by the resolver from the configured DB."""
    database = _check_ident("database", database)
    return f"""
SELECT grsi, title, maker, status, sys_status, pub_date, notation, record_id
FROM {database}.grsi
""".strip()


def dictionary_query(database: str = "arshin") -> str:
    """Aggregate the electricity subset into a compact model/type dictionary."""
    database = _check_ident("database", database)
    return f"""
SELECT
    mit_number,
    mit_title,
    mit_notation,
    mi_modification,
    count() AS records,
    uniqExact(mi_number) AS serials,
    max(verification_date) AS last_date
FROM {database}.poverki
WHERE {electricity_filter_sql()}
GROUP BY mit_number, mit_title, mit_notation, mi_modification
""".strip()


def verification_windows_query(database: str = "arshin") -> str:
    """First-verification-year histogram per GRSI number.

    For every electricity meter serial the earliest verification date is
    reduced to its year and counted per ``mit_number``.  FGIS was populated
    in bulk from 2019-2020, so this is not a production window; it shows how
    actively each type entered the registry in a given year, which is what
    separates registrations that were simultaneously in force at the meter's
    build year.
    """
    database = _check_ident("database", database)
    return f"""
SELECT mit_number, toYear(first_date) AS y, count() AS n
FROM (
    SELECT mit_number, mi_number, min(verification_date) AS first_date
    FROM {database}.poverki
    WHERE {electricity_filter_sql()} AND verification_date IS NOT NULL
    GROUP BY mit_number, mi_number
)
GROUP BY mit_number, y
""".strip()


def registry_serials_query(
    database: str, signatures: Sequence[tuple[str, str, str]]
) -> str:
    """Read unique serials for exact trusted type/modification signatures."""

    database = _check_ident("database", database)
    if not signatures:
        raise ValueError("registry serial query needs at least one signature")

    def quote(value: str) -> str:
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"

    tuples = ",".join(
        "(" + ",".join(quote(clean_text(value)) for value in signature) + ")"
        for signature in sorted(signatures)
    )
    return f"""
SELECT mit_number, mit_notation, mi_modification, mi_number
FROM {database}.poverki
WHERE {electricity_filter_sql()}
  AND (mit_number, mit_notation, mi_modification) IN ({tuples})
GROUP BY mit_number, mit_notation, mi_modification, mi_number
""".strip()


class ResolveError(RuntimeError):
    """The model dictionary or the billing workbook cannot be resolved."""


def canon(value: object) -> str:
    """Comparison key for meter designations.

    In addition to the calibrated ``cmp_key`` homoglyph folding, Latin ``O``
    and digit zero are folded together: real data contains, for example,
    «НЕВА 303 1SO» and «НЕВА 303 1S0» for the same modification.
    """

    return cmp_key(value).replace("O", "0")


def clean_alias(value: object) -> str:
    """Remove non-identifying prefixes used in registry modification strings."""

    text = clean_text(value)
    return re.sub(
        r"^(?:модификация|мод\.?|исп\.?|типа?|серии)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()


def notation_aliases(value: object) -> frozenset[str]:
    """Return full and comma/semicolon-separated registry designations."""

    text = clean_alias(value)
    if not text or text == "Обозначение отсутствует":
        return frozenset()
    raw_aliases = {text}
    raw_aliases.update(
        clean_alias(part) for part in re.split(r"[,;\n]+", text) if clean_alias(part)
    )
    return frozenset(alias for item in raw_aliases if (alias := canon(item)))


def tip_keys(value: object) -> frozenset[str]:
    """Comparison keys for a billing type, without billing-only qualifiers."""

    raw = clean_text(value)
    cleaned = re.sub(r"\((?:до|после)\s+[^)]*\)", "", raw, flags=re.IGNORECASE)
    cleaned = re.sub(r"\(\d+\)", "", cleaned)
    return frozenset(key for item in (raw, cleaned) if (key := canon(item)))


def pair_key(row: BillingRow | Mapping) -> tuple[str, str]:
    """Exact billing type/model key used for safe serial-evidence sharing."""

    if isinstance(row, Mapping):
        return clean_text(row.get("tip")), clean_text(row.get("model"))
    return clean_text(row.tip), clean_text(row.model)


def strict_model_match(
    tip: object, model: object, notation: object, modification: object
) -> bool:
    """Strict serial-label guard, intentionally stricter than ``model_match``.

    In particular, «ЦЭ2727А» and «ЦЭ2727У» are different labels even though
    their first six comparison characters coincide.  Long modification or
    notation prefixes are accepted for detailed billing configuration strings.
    """

    model_key = canon(model)
    aliases = notation_aliases(notation)
    if tip_keys(tip) & aliases:
        return True
    modification_key = canon(clean_alias(modification))
    if modification_key and (
        modification_key == model_key
        or (len(modification_key) >= 8 and model_key.startswith(modification_key))
    ):
        return True
    return any(len(alias) >= 8 and model_key.startswith(alias) for alias in aliases)


_NON_METER_MODELS = frozenset(
    canon(value) for value in ("Нет ПУ", "Без ПУ", "Покупка РГ")
)


def is_non_meter(tip: object, model: object) -> bool:
    """Billing calculation rows, not physical meters, must not receive a GRSI."""

    tip_key = canon(tip)
    return (
        canon(model) in _NON_METER_MODELS
        or "БЕСПРИБОРН" in tip_key
        or "ПРОЦЕНТОТСТАРШЕЙ" in tip_key
    )


@dataclass(frozen=True)
class RegistryInfo:
    grsi: str
    title: str = ""
    notation: str = ""
    maker: str = ""
    status: str = ""
    pub_date: dt.date | None = None


@dataclass(frozen=True)
class TypeEntry:
    grsi: str
    title: str
    notation: str
    modification: str = ""
    records: int = 0
    serials: int = 0
    aliases: frozenset[str] = frozenset()
    modification_key: str = ""


@dataclass(frozen=True)
class Candidate:
    grsi: str
    quality: float
    matched_alias: str
    match_kind: str
    records: int
    serials: int
    registry: RegistryInfo
    observed_title: str = ""
    observed_notation: str = ""
    observed_modification: str = ""

    @property
    def sort_key(self) -> tuple:
        """Deterministic best-first key; quality is never traded for support."""

        ordinal = self.registry.pub_date.toordinal() if self.registry.pub_date else 0
        return (
            -self.quality,
            -self.records,
            -self.serials,
            -len(self.matched_alias),
            -ordinal,
            self.grsi,
        )


class ModelIndex:
    """In-memory exact/prefix index over ~84k registry and verification types."""

    def __init__(
        self, registry_rows: Sequence[Mapping], dictionary_rows: Sequence[Mapping]
    ):
        self.registry: dict[str, RegistryInfo] = {}
        self.entries: list[TypeEntry] = []
        self._exact_alias: dict[str, list[int]] = defaultdict(list)
        self._exact_modification: dict[str, list[int]] = defaultdict(list)
        self._prefix: dict[str, list[tuple[str, int]]] = defaultdict(list)

        for row in registry_rows:
            grsi = clean_text(row.get("grsi"))
            if not grsi:
                continue
            info = RegistryInfo(
                grsi=grsi,
                title=clean_text(row.get("title")),
                notation=clean_text(row.get("notation")),
                maker=clean_text(row.get("maker")),
                status=clean_text(row.get("status")),
                pub_date=_as_date(row.get("pub_date")),
            )
            self.registry[grsi] = info
            if is_power_meter(info.title):
                self._add_entry(
                    TypeEntry(
                        grsi=grsi,
                        title=info.title,
                        notation=info.notation,
                        aliases=notation_aliases(info.notation),
                    )
                )
        for row in dictionary_rows:
            grsi = clean_text(row.get("mit_number"))
            if not grsi:
                continue
            self._add_entry(
                TypeEntry(
                    grsi=grsi,
                    title=clean_text(row.get("mit_title")),
                    notation=clean_text(row.get("mit_notation")),
                    modification=clean_text(row.get("mi_modification")),
                    records=int(row.get("records") or 0),
                    serials=int(row.get("serials") or 0),
                    aliases=notation_aliases(row.get("mit_notation")),
                    modification_key=canon(clean_alias(row.get("mi_modification"))),
                )
            )
        self._build_indexes()

    def _add_entry(self, entry: TypeEntry) -> None:
        self.entries.append(entry)

    def _build_indexes(self) -> None:
        for index, entry in enumerate(self.entries):
            for alias in entry.aliases:
                self._exact_alias[alias].append(index)
                if len(alias) >= 4:
                    self._prefix[alias[:4]].append((alias, index))
            if entry.modification_key:
                self._exact_modification[entry.modification_key].append(index)
                if len(entry.modification_key) >= 4:
                    self._prefix[entry.modification_key[:4]].append(
                        (entry.modification_key, index)
                    )

    def info(self, grsi: str) -> RegistryInfo:
        return self.registry.get(grsi, RegistryInfo(grsi=grsi))

    def candidates(
        self, tip: object, model: object, *, limit: int = 20
    ) -> list[Candidate]:
        """Rank registry candidates for one billing type/model pair."""

        type_keys = tip_keys(tip)
        model_key = canon(model)
        matches: dict[int, tuple[float, int, str, str]] = {}

        def add(index: int, quality: float, alias: str, kind: str) -> None:
            value = (quality, len(alias), alias, kind)
            if index not in matches or value > matches[index]:
                matches[index] = value

        for type_key in type_keys:
            for index in self._exact_alias.get(type_key, []):
                add(index, 110, type_key, "tip_exact")
            for index in self._exact_modification.get(type_key, []):
                add(index, 108, type_key, "tip_modification_exact")
        for index in self._exact_alias.get(model_key, []):
            add(index, 120, model_key, "model_exact")
        for index in self._exact_modification.get(model_key, []):
            add(index, 125, model_key, "model_modification_exact")

        prefix_queries = [(model_key, 90, "model_prefix")]
        prefix_queries.extend((key, 70, "tip_prefix") for key in type_keys)
        for text, base_quality, kind in prefix_queries:
            if len(text) < 4:
                continue
            seen: set[tuple[str, int]] = set()
            for alias, index in self._prefix.get(text[:4], []):
                if (alias, index) in seen:
                    continue
                seen.add((alias, index))
                if len(alias) >= 4 and text.startswith(alias):
                    add(index, base_quality + min(len(alias), 40) / 100, alias, kind)

        best_by_grsi: dict[
            str, tuple[tuple[float, int, int, int], tuple[float, int, str, str], int]
        ] = {}
        for index, match in matches.items():
            entry = self.entries[index]
            rank = (match[0], entry.records, entry.serials, match[1])
            current = best_by_grsi.get(entry.grsi)
            if current is None or rank > current[0]:
                best_by_grsi[entry.grsi] = (rank, match, index)

        candidates: list[Candidate] = []
        for grsi, (_, match, index) in best_by_grsi.items():
            quality, _, alias, kind = match
            entry = self.entries[index]
            candidates.append(
                Candidate(
                    grsi=grsi,
                    quality=quality,
                    matched_alias=alias,
                    match_kind=kind,
                    records=entry.records,
                    serials=entry.serials,
                    registry=self.info(grsi),
                    observed_title=entry.title,
                    observed_notation=entry.notation,
                    observed_modification=entry.modification,
                )
            )
        return sorted(candidates, key=lambda candidate: candidate.sort_key)[:limit]


def top_tier(candidates: Sequence[Candidate]) -> list[Candidate]:
    """Candidates tied on designation quality, before frequency tie-breaking."""

    if not candidates:
        return []
    quality = candidates[0].quality
    return [candidate for candidate in candidates if candidate.quality == quality]


def load_model_tables(
    client: ClickHouseClient,
) -> tuple[list[dict], list[dict]]:
    """Read the registry and aggregated verification dictionary over HTTP."""

    registry_payload = client.query(registry_query(client.settings.db), fmt="Parquet")
    dictionary_payload = client.query(
        dictionary_query(client.settings.db), fmt="Parquet"
    )
    registry = pq.read_table(io.BytesIO(registry_payload)).to_pylist()
    dictionary = pq.read_table(io.BytesIO(dictionary_payload)).to_pylist()
    return registry, dictionary


class VerificationWindows:
    """First-verification counts per GRSI number and year.

    A meter built in year Y entered the registry around Y (build or first
    verification).  When several registrations were simultaneously in force
    at Y, the type whose registry activity in ``[Y, Y + WINDOW_YEARS]``
    dominates is the one the meter was built under.  Leave-one-out on strict
    serial labels measured 94.7% agreement at SHARE=0.9 (vs 58% for the
    conflict leader), measured on the full 259 757-row billing export.
    """

    WINDOW_YEARS = 1  # density covers [Y, Y + WINDOW_YEARS]
    MIN_DENSITY = 10
    SHARE = 0.9

    def __init__(self, rows: Sequence[Mapping]):
        self.counts: dict[str, Counter] = defaultdict(Counter)
        for row in rows:
            grsi = clean_text(row.get("mit_number"))
            year = row.get("y")
            if grsi and year:
                self.counts[grsi][int(year)] += int(row.get("n") or 0)

    def density(self, grsi: str, year: int) -> int:
        hist = self.counts.get(grsi)
        if not hist:
            return 0
        return sum(
            hist.get(year + offset, 0) for offset in range(self.WINDOW_YEARS + 1)
        )


def load_verification_windows(client: ClickHouseClient) -> VerificationWindows:
    """Read the first-verification histogram over HTTP."""

    payload = client.query(
        verification_windows_query(client.settings.db), fmt="Parquet"
    )
    return VerificationWindows(pq.read_table(io.BytesIO(payload)).to_pylist())


@dataclass(frozen=True)
class Choice:
    grsi: str = ""
    status: str = STATUS_UNRESOLVED
    confidence: str = ""
    method: str = "no_candidate"
    reason: str = ""
    alternatives: tuple[str, ...] = ()
    equivalent_count: int = 0
    record: Mapping | None = None


def _best_direct_record(records: Sequence[Mapping], billing: BillingRow) -> Mapping:
    return pick_final_record(records, tip=billing.tip, model=billing.model)


def _direct_choice(billing: BillingRow, records: Sequence[Mapping]) -> Choice | None:
    """Resolve only when at least one serial record strictly agrees with model."""

    strong = [
        record
        for record in records
        if clean_text(record.get("mit_number"))
        and strict_model_match(
            billing.tip,
            billing.model,
            record.get("mit_notation"),
            record.get("mi_modification"),
        )
    ]
    if not strong:
        return None
    by_grsi: dict[str, list[Mapping]] = defaultdict(list)
    for record in strong:
        by_grsi[clean_text(record.get("mit_number"))].append(record)
    best_record = _best_direct_record(strong, billing)
    best_grsi = clean_text(best_record.get("mit_number"))
    alternatives = tuple(sorted(grsi for grsi in by_grsi if grsi != best_grsi))
    if len(by_grsi) == 1:
        return Choice(
            grsi=best_grsi,
            status=STATUS_AUTO,
            confidence=CONFIDENCE_HIGH,
            method="serial_model",
            reason="серийный номер и строгое совпадение типа/модели",
            record=best_record,
            equivalent_count=1,
        )
    return Choice(
        grsi=best_grsi,
        status=STATUS_REVIEW,
        confidence=CONFIDENCE_LOW,
        method="serial_model_ambiguous",
        reason="один серийник связан с несколькими ГРСИ, совместимыми с моделью",
        alternatives=alternatives,
        equivalent_count=len(by_grsi),
        record=best_record,
    )


def _raw_serial_history_choice(
    billing: BillingRow, current: Choice, records: Sequence[Mapping]
) -> Choice:
    """Disambiguate strict serial hits by raw form and repeated history."""

    if current.method != "serial_model_ambiguous":
        return current
    strong = [
        record
        for record in records
        if clean_text(record.get("mit_number"))
        and strict_model_match(
            billing.tip,
            billing.model,
            record.get("mit_notation"),
            record.get("mi_modification"),
        )
    ]
    by_grsi: dict[str, list[Mapping]] = defaultdict(list)
    for record in strong:
        by_grsi[clean_text(record.get("mit_number"))].append(record)
    raw_serial = SerialEvidence._serial(billing.serial)
    exact = {
        grsi
        for grsi, candidates in by_grsi.items()
        if any(
            SerialEvidence._serial(record.get("mi_number")) == raw_serial
            for record in candidates
        )
    }
    if len(exact) != 1:
        return current
    grsi = next(iter(exact))
    candidates = by_grsi[grsi]
    verifications = {clean_text(record.get("vri_id")) for record in candidates}
    organizations = {
        clean_text(record.get("org_title"))
        for record in candidates
        if clean_text(record.get("org_title"))
    }
    dates = {
        _as_date(record.get("verification_date"))
        for record in candidates
        if _as_date(record.get("verification_date"))
    }
    if len(verifications) < 2 or not (len(organizations) >= 2 or len(dates) >= 2):
        return current
    return Choice(
        grsi=grsi,
        status=STATUS_AUTO,
        confidence=CONFIDENCE_MEDIUM,
        method="serial_raw_history",
        reason=(
            "исходный серийник точно совпал только у одного ГРСИ; "
            f"повторная история: {len(verifications)} поверок, "
            f"{len(organizations)} поверителей, {len(dates)} дат"
        ),
        alternatives=tuple(
            sorted(candidate for candidate in by_grsi if candidate != grsi)
        ),
        equivalent_count=len(by_grsi),
        record=_best_direct_record(candidates, billing),
    )


class SerialEvidence:
    """Calibrated serial-prefix and model-majority evidence.

    Prefixes are indexed only for models with conflicting strict serial labels.
    A prefix decision needs at least three other serials and a 98% majority;
    a whole-model majority needs ten serials and the same 98% dominance.  Both
    thresholds were selected by leave-one-out measurement on the full billing
    export, not by tuning the final output manually.
    """

    MIN_PREFIX_SUPPORT = 3
    MIN_MAJORITY_SUPPORT = 10
    DOMINANCE = 0.98
    MIN_PREFIX_LENGTH = 4
    MAX_PREFIX_LENGTH = 10

    def __init__(
        self,
        billing_rows: Sequence[BillingRow],
        trusted: Mapping[int, str],
        pair_labels: Mapping[tuple[str, str], Counter],
    ) -> None:
        self.trusted = trusted
        self._prefixes: dict[tuple[tuple[str, str], int], dict[str, Counter]] = (
            defaultdict(lambda: defaultdict(Counter))
        )
        for billing in billing_rows:
            grsi = trusted.get(billing.row_no)
            key = pair_key(billing)
            if not grsi or len(pair_labels.get(key, {})) <= 1:
                continue
            serial = self._serial(billing.serial)
            for length in range(
                self.MIN_PREFIX_LENGTH,
                min(self.MAX_PREFIX_LENGTH, len(serial)) + 1,
            ):
                self._prefixes[(key, length)][serial[:length]][grsi] += 1

    @staticmethod
    def _serial(value: str) -> str:
        return re.sub(r"\s+", "", value or "").upper()

    @staticmethod
    def _ranked(labels: Counter) -> list[tuple[str, int]]:
        return sorted(labels.items(), key=lambda item: (-item[1], item[0]))

    def _without_own(self, labels: Counter, billing: BillingRow) -> Counter:
        result = Counter(labels)
        own = self.trusted.get(billing.row_no)
        if own:
            result[own] -= 1
            if result[own] <= 0:
                del result[own]
        return result

    def choice(
        self, billing: BillingRow, labels: Counter, *, leave_one_out: bool = False
    ) -> Choice:
        """Choose from other serial labels of exactly the same model."""

        ranked = self._ranked(labels)
        best, count = ranked[0]
        alternatives = tuple(grsi for grsi, _ in ranked[1:])
        if len(ranked) == 1:
            return Choice(
                grsi=best,
                status=STATUS_AUTO,
                confidence=CONFIDENCE_HIGH,
                method="model_serial_consensus",
                reason=f"{count} серийник(ов) этой же модели подтверждают один ГРСИ",
                equivalent_count=1,
            )

        key = pair_key(billing)
        serial = self._serial(billing.serial)
        for length in range(
            min(self.MAX_PREFIX_LENGTH, len(serial)),
            self.MIN_PREFIX_LENGTH - 1,
            -1,
        ):
            prefix_labels = self._prefixes.get((key, length), {}).get(
                serial[:length], Counter()
            )
            if leave_one_out:
                prefix_labels = self._without_own(prefix_labels, billing)
            total = sum(prefix_labels.values())
            if total < self.MIN_PREFIX_SUPPORT:
                continue
            prefix_ranked = self._ranked(prefix_labels)
            prefix_best, prefix_count = prefix_ranked[0]
            dominance = prefix_count / total
            if dominance >= self.DOMINANCE:
                return Choice(
                    grsi=prefix_best,
                    status=STATUS_AUTO,
                    confidence=CONFIDENCE_HIGH,
                    method="serial_prefix",
                    reason=(
                        f"префикс серийника длины {length}: {prefix_count}/{total} "
                        f"подтверждений ({dominance:.1%})"
                    ),
                    alternatives=tuple(
                        grsi for grsi, _ in ranked if grsi != prefix_best
                    ),
                    equivalent_count=len(ranked),
                )

        total = sum(labels.values())
        dominance = count / total
        if count >= self.MIN_MAJORITY_SUPPORT and dominance >= self.DOMINANCE:
            return Choice(
                grsi=best,
                status=STATUS_AUTO,
                confidence=CONFIDENCE_MEDIUM,
                method="model_serial_majority",
                reason=(
                    f"доминирование по модели: {count}/{total} подтверждений "
                    f"({dominance:.1%})"
                ),
                alternatives=alternatives,
                equivalent_count=len(ranked),
            )
        return Choice(
            grsi=best,
            status=STATUS_REVIEW,
            confidence=CONFIDENCE_LOW,
            method="model_serial_conflict",
            reason=(
                f"у этой модели разные серийники подтверждают разные ГРСИ; "
                f"доля лидера {dominance:.1%}"
            ),
            alternatives=alternatives,
            equivalent_count=len(ranked),
        )


class NumericSeriesEvidence:
    """Recover historical GRSI numbers inside validated numeric serial runs.

    The training labels are strict serial+model matches, deduplicated by the
    original serial (leading zeros retained).  A decision needs ten nearest
    numeric serials with one unanimous GRSI, and the target must lie inside
    their numeric range: the rule interpolates a known series but deliberately
    does not extrapolate it to a new one.

    Each raw billing type/model pair and predicted GRSI is accepted separately.
    Acceptance requires at least ten training serials for that GRSI and at
    least twenty leave-one-serial-out predictions with >=99.5% agreement.  The
    rule is offered only when the existing prefix/model-majority evidence has
    already returned ``model_serial_conflict``; existing automatic choices keep
    their precedence.
    """

    NEAREST = 10
    MIN_VALIDATION = 20
    MIN_CANDIDATE_SERIALS = 10
    MIN_VALIDATION_RATE = 0.995

    def __init__(
        self,
        billing_rows: Sequence[BillingRow],
        trusted: Mapping[int, str],
        *,
        scope: str = "pair",
    ) -> None:
        if scope not in {"pair", "model_alias", "registry"}:
            raise ValueError(f"unknown numeric-series scope: {scope}")
        self.scope = scope
        self.method = {
            "pair": "serial_numeric_series",
            "model_alias": "serial_numeric_alias",
            "registry": "serial_numeric_registry",
        }[scope]
        grouped: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(
            lambda: defaultdict(set)
        )
        for billing in billing_rows:
            grsi = trusted.get(billing.row_no)
            serial = SerialEvidence._serial(billing.serial)
            key = self._group_key(billing)
            if grsi and serial.isdigit() and key is not None:
                grouped[key][serial].add(grsi)

        self._models: dict[
            tuple[str, str], tuple[list[int], list[tuple[int, str, str]]]
        ] = {}
        self._pair_labels: dict[tuple[str, str], set[str]] = {}
        self._accepted: dict[tuple[tuple[str, str], str], dict[str, int]] = {}
        self.training_serials = 0
        self.validation = Counter()

        for pair, serial_labels in grouped.items():
            # One serial with contradictory strict labels is not a safe teacher.
            labels = {
                serial: next(iter(grsi_values))
                for serial, grsi_values in serial_labels.items()
                if len(grsi_values) == 1
            }
            if len(set(labels.values())) < 2 or len(labels) < self.NEAREST:
                continue
            values = sorted(
                (int(serial), serial, grsi) for serial, grsi in labels.items()
            )
            model = ([value[0] for value in values], values)
            self._models[pair] = model
            self._pair_labels[pair] = set(labels.values())
            self.training_serials += len(labels)

            support = Counter(labels.values())
            predictions: dict[str, Counter] = defaultdict(Counter)
            for serial, truth in labels.items():
                predicted, _ = self._nearest(model, serial, own=serial)
                if predicted:
                    predictions[predicted]["total"] += 1
                    predictions[predicted]["correct"] += predicted == truth
            for grsi, counts in predictions.items():
                total = counts["total"]
                correct = counts["correct"]
                if (
                    total >= self.MIN_VALIDATION
                    and support[grsi] >= self.MIN_CANDIDATE_SERIALS
                    and correct / total >= self.MIN_VALIDATION_RATE
                ):
                    self._accepted[(pair, grsi)] = {
                        "total": total,
                        "correct": correct,
                        "serials": support[grsi],
                    }
                    self.validation["total"] += total
                    self.validation["correct"] += correct

    def _group_key(self, billing: BillingRow) -> tuple[str, str] | None:
        if self.scope in {"pair", "registry"}:
            return pair_key(billing)
        model = canon(billing.model)
        # Short family names such as «СЕ 101» are not safe aliases: the full
        # normalized configuration must retain differentiating suffixes.
        return ("", model) if len(model) >= 8 else None

    @classmethod
    def _nearest(
        cls,
        model: tuple[list[int], list[tuple[int, str, str]]],
        serial: str,
        *,
        own: str | None = None,
        own_normalized: str | None = None,
    ) -> tuple[str, int]:
        """Return a unanimous bracketed local decision and its support size."""

        if not serial.isdigit():
            return "", 0

        def excluded(entry: tuple[int, str, str]) -> bool:
            return entry[1] == own or (
                own_normalized is not None
                and normalize_serial(entry[1]) == own_normalized
            )

        numbers, values = model
        target = int(serial)
        position = bisect_left(numbers, target)
        left = position - 1
        right = position
        nearest: list[tuple[int, str, str]] = []
        distances: list[int] = []

        while len(nearest) < cls.NEAREST and (left >= 0 or right < len(values)):
            left_distance = abs(numbers[left] - target) if left >= 0 else None
            right_distance = (
                abs(numbers[right] - target) if right < len(values) else None
            )
            take_left = right_distance is None or (
                left_distance is not None and left_distance <= right_distance
            )
            index = left if take_left else right
            if take_left:
                left -= 1
            else:
                right += 1
            entry = values[index]
            if excluded(entry):
                continue
            nearest.append(entry)
            distances.append(abs(entry[0] - target))

        if len(nearest) < cls.NEAREST:
            return "", 0
        # A tie at the tenth distance is included in full.  A competing GRSI at
        # exactly the same distance must not be hidden by an arbitrary tie-break.
        boundary = distances[-1]
        while left >= 0 and abs(numbers[left] - target) == boundary:
            entry = values[left]
            if not excluded(entry):
                nearest.append(entry)
            left -= 1
        while right < len(values) and abs(numbers[right] - target) == boundary:
            entry = values[right]
            if not excluded(entry):
                nearest.append(entry)
            right += 1

        labels = {entry[2] for entry in nearest}
        if len(labels) != 1:
            return "", 0
        observed = [entry[0] for entry in nearest]
        if not min(observed) <= target <= max(observed):
            return "", 0
        return next(iter(labels)), len(nearest)

    def audit(
        self,
        billing: BillingRow,
        current: Choice,
        *,
        leave_one_out: bool = False,
    ) -> Choice:
        """Promote only a validated historical-series decision, else keep review."""

        if current.method != "model_serial_conflict":
            return current
        pair = self._group_key(billing)
        model = self._models.get(pair) if pair is not None else None
        if pair is None or model is None:
            return current
        serial = SerialEvidence._serial(billing.serial)
        predicted, support = self._nearest(
            model,
            serial,
            own=serial if leave_one_out else None,
            own_normalized=(
                normalize_serial(serial)
                if leave_one_out and self.scope == "registry"
                else None
            ),
        )
        validation = self._accepted.get((pair, predicted))
        if not predicted or validation is None:
            return current
        alternatives = (
            current.alternatives
            if self.scope == "registry"
            else tuple(
                sorted(grsi for grsi in self._pair_labels[pair] if grsi != predicted)
            )
        )
        scope_label = {
            "pair": "точная пара тип+модель",
            "model_alias": "полное нормализованное обозначение модели",
            "registry": "весь слепок Аршина",
        }[self.scope]
        return Choice(
            grsi=predicted,
            status=STATUS_AUTO,
            confidence=CONFIDENCE_MEDIUM,
            method=self.method,
            reason=(
                f"числовой серийный ряд ({scope_label}): {support} ближайших, "
                "один ГРСИ; "
                f"скрытая проверка кандидата: {validation['correct']}/"
                f"{validation['total']}"
            ),
            alternatives=alternatives,
            equivalent_count=(
                current.equivalent_count
                if self.scope == "registry"
                else len(self._pair_labels[pair])
            ),
        )

    def report(self) -> dict:
        total = self.validation["total"]
        correct = self.validation["correct"]
        return {
            "scope": self.scope,
            "nearest": self.NEAREST,
            "min_validation": self.MIN_VALIDATION,
            "min_candidate_serials": self.MIN_CANDIDATE_SERIALS,
            "min_validation_rate": self.MIN_VALIDATION_RATE,
            "training_pairs": len(self._models),
            "training_serials": self.training_serials,
            "accepted_candidates": len(self._accepted),
            "validation": {
                "total": total,
                "correct": correct,
                "rate": round(correct / total, 6) if total else None,
            },
            "candidates": [
                {
                    "tip": pair[0],
                    "model": pair[1],
                    "grsi": grsi,
                    "serials": counts["serials"],
                    "validation_total": counts["total"],
                    "validation_correct": counts["correct"],
                    "validation_rate": round(counts["correct"] / counts["total"], 6),
                }
                for (pair, grsi), counts in sorted(self._accepted.items())
            ],
        }


class RegistryNumericSeriesEvidence(NumericSeriesEvidence):
    """Numeric series trained on exact signatures from the whole snapshot.

    Unlike the billing-only models, candidate acceptance is measured on the
    trusted billing rows after removing every form of the target normalized
    serial from the full Arshin series.  Thus a verification cannot validate
    itself through another whitespace or leading-zero spelling.
    """

    def __init__(
        self,
        billing_rows: Sequence[BillingRow],
        by_row: Mapping[int, Sequence[Mapping]],
        trusted: Mapping[int, str],
        pair_labels: Mapping[tuple[str, str], Counter],
        serial_evidence: object,
    ) -> None:
        self.scope = "registry"
        self.method = "serial_numeric_registry"
        self.source_records = int(getattr(serial_evidence, "num_rows", 0))
        signatures = _training_signature_pairs(
            billing_rows, by_row, trusted, pair_labels
        )
        grouped: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(
            lambda: defaultdict(set)
        )

        def consume(columns: Mapping[str, Sequence[object]]) -> None:
            for grsi, notation, modification, serial_value in zip(
                columns["mit_number"],
                columns["mit_notation"],
                columns["mi_modification"],
                columns["mi_number"],
                strict=True,
            ):
                signature = (
                    clean_text(grsi),
                    clean_text(notation),
                    clean_text(modification),
                )
                pairs = signatures.get(signature)
                serial = SerialEvidence._serial(serial_value)
                if not pairs or not serial.isdigit():
                    continue
                for pair in pairs:
                    grouped[pair][serial].add(clean_text(grsi))

        if hasattr(serial_evidence, "to_batches"):
            for batch in serial_evidence.to_batches(max_chunksize=100000):
                consume(batch.to_pydict())
        else:
            consume(
                {
                    "mit_number": [row.get("mit_number") for row in serial_evidence],
                    "mit_notation": [
                        row.get("mit_notation") for row in serial_evidence
                    ],
                    "mi_modification": [
                        row.get("mi_modification") for row in serial_evidence
                    ],
                    "mi_number": [row.get("mi_number") for row in serial_evidence],
                }
            )
            if not self.source_records:
                self.source_records = len(serial_evidence)

        self._models = {}
        self._pair_labels = {}
        self._accepted = {}
        self.training_serials = 0
        self.validation = Counter()
        supports = {}
        for pair, serial_labels in grouped.items():
            labels = {
                serial: next(iter(grsi_values))
                for serial, grsi_values in serial_labels.items()
                if len(grsi_values) == 1
            }
            if len(set(labels.values())) < 2 or len(labels) < self.NEAREST:
                continue
            values = sorted(
                (int(serial), serial, grsi) for serial, grsi in labels.items()
            )
            self._models[pair] = ([value[0] for value in values], values)
            self._pair_labels[pair] = set(labels.values())
            supports[pair] = Counter(labels.values())
            self.training_serials += len(labels)

        predictions: dict[tuple[tuple[str, str], str], Counter] = defaultdict(Counter)
        for billing in billing_rows:
            truth = trusted.get(billing.row_no)
            pair = pair_key(billing)
            model = self._models.get(pair)
            if not truth or model is None:
                continue
            serial = SerialEvidence._serial(billing.serial)
            predicted, _ = self._nearest(
                model, serial, own_normalized=normalize_serial(serial)
            )
            if predicted:
                predictions[(pair, predicted)]["total"] += 1
                predictions[(pair, predicted)]["correct"] += predicted == truth

        for (pair, grsi), counts in predictions.items():
            total = counts["total"]
            correct = counts["correct"]
            if (
                total >= self.MIN_VALIDATION
                and supports[pair][grsi] >= self.MIN_CANDIDATE_SERIALS
                and correct / total >= self.MIN_VALIDATION_RATE
            ):
                self._accepted[(pair, grsi)] = {
                    "total": total,
                    "correct": correct,
                    "serials": supports[pair][grsi],
                }
                self.validation["total"] += total
                self.validation["correct"] += correct

    def report(self) -> dict:
        return {**super().report(), "source_records": self.source_records}


def _model_choice(candidates: Sequence[Candidate]) -> Choice:
    if not candidates:
        return Choice()
    best = candidates[0]
    tier = top_tier(candidates)
    alternatives = tuple(candidate.grsi for candidate in tier[1:])
    evidence = (
        f"{best.match_kind}: {best.matched_alias}; поверок в базе: {best.records}"
    )
    if len(tier) == 1 and best.quality >= 90 and best.records >= 5:
        return Choice(
            grsi=best.grsi,
            status=STATUS_AUTO,
            confidence=CONFIDENCE_MEDIUM,
            method="model_unique",
            reason=evidence,
            equivalent_count=1,
        )
    if len(tier) == 1:
        method = (
            "model_sparse" if best.quality >= 90 and best.records < 5 else "model_weak"
        )
        suffix = (
            "; меньше пяти наблюдений"
            if method == "model_sparse"
            else "; слабый префикс"
        )
    else:
        method = "model_ambiguous"
        suffix = "; равнозначные регистрации"
    return Choice(
        grsi=best.grsi,
        status=STATUS_REVIEW,
        confidence=CONFIDENCE_LOW,
        method=method,
        reason=evidence + suffix,
        alternatives=alternatives,
        equivalent_count=len(tier),
    )


# The ГРСИ number suffix is the two-digit year of type approval: 16666-07 was
# approved in 2007, 2777-71 in 1971.  arshin.grsi.pub_date is the FGIS
# publication date (mostly the 2018 bulk import) and cannot serve here.
_GRSI_YEAR_RE = re.compile(r"^\d{4,6}-(\d{2})$")
# Years below this in the billing columns are placeholders (1900, 0), not data.
MIN_PLAUSIBLE_YEAR = 1930


def registration_year(grsi: object) -> int | None:
    """Year of type approval encoded in the ГРСИ number suffix, if any."""

    match = _GRSI_YEAR_RE.match(clean_text(grsi))
    if not match:
        return None
    suffix = int(match.group(1))
    # «-31» is 2031 only while the current year is 2026..2031; «-97» is 1997.
    cutoff = dt.date.today().year % 100 + 5
    return 2000 + suffix if suffix <= cutoff else 1900 + suffix


def manufacture_year(value: object) -> int | None:
    """Sanitized «Год выпуска»; placeholders (1900, 0) and text give None."""

    text = clean_text(value)
    if not text.isdigit():
        return None
    year = int(text)
    if MIN_PLAUSIBLE_YEAR <= year <= dt.date.today().year + 1:
        return year
    return None


def installation_date(value: object) -> dt.date | None:
    """Sanitized «Дата установки»; implausibly old dates give None."""

    date = _as_date(value)
    if date is None or date.year < MIN_PLAUSIBLE_YEAR:
        return None
    return date


def _registration_date_choice(
    billing: BillingRow,
    candidates: Sequence[str],
    windows: VerificationWindows | None = None,
) -> Choice | None:
    """Pick the registration variant that was in force when the meter was built.

    A meter cannot be produced under a type approved after its build year, so
    candidates approved later are impossible and drop out; the decision stands
    only when exactly one candidate survives.  When several remain in force,
    the first-verification histogram decides (``verification_window``): the
    type that entered the registry around the build year is the one the meter
    was built under.  Picking the newest in-force re-registration instead was
    measured at 49% and is deliberately not done — production under the old
    certificate evidently continued after re-registration.  The build year
    wins over the installation date: an old meter can be installed decades
    after its registration was superseded.
    """

    year = manufacture_year(billing.year)
    if year is not None:
        evidence = f"год выпуска {year}"
    else:
        installed = installation_date(billing.installed)
        if installed is None:
            return None
        year = installed.year
        evidence = f"дата установки {installed.isoformat()}"
    registered: dict[str, int] = {}
    for grsi in candidates:
        approved = registration_year(grsi)
        if approved is None:
            return None  # unknown approval year: nothing can be excluded
        registered[grsi] = approved
    in_force = {grsi: y for grsi, y in registered.items() if y <= year}
    if len(in_force) == 1:
        grsi = next(iter(in_force))
        excluded = sorted(grsi_ for grsi_ in registered if grsi_ not in in_force)
        return Choice(
            grsi=grsi,
            status=STATUS_AUTO,
            confidence=CONFIDENCE_MEDIUM,
            method="registration_date",
            reason=(
                f"{evidence}: действовала только регистрация {grsi} "
                f"(утверждена в {in_force[grsi]}); позже утверждены: "
                f"{', '.join(excluded)}"
            ),
            alternatives=tuple(excluded),
            equivalent_count=len(registered),
        )
    if len(in_force) > 1 and windows is not None:
        density = {grsi: windows.density(grsi, year) for grsi in in_force}
        total = sum(density.values())
        if total >= windows.MIN_DENSITY:
            best = max(density, key=density.get)
            share = density[best] / total
            if density[best] >= windows.MIN_DENSITY and share >= windows.SHARE:
                return Choice(
                    grsi=best,
                    status=STATUS_AUTO,
                    confidence=CONFIDENCE_MEDIUM,
                    method="verification_window",
                    reason=(
                        f"{evidence}: из действующих кандидатов первые поверки "
                        f"{year}-{year + windows.WINDOW_YEARS} у {best}: "
                        f"{density[best]}/{total} ({share:.0%})"
                    ),
                    alternatives=tuple(sorted(g for g in registered if g != best)),
                    equivalent_count=len(registered),
                )
    return None


def _resolved_pair_choice(
    pool: Counter | None, strict_labels: Counter
) -> Choice | None:
    """Extend a dominant label of already-resolved rows of the billing pair.

    The pool counts ГРСИ numbers of the pair's rows resolved by independent
    evidence (strict serial+model match or the date rules).  A review row
    never votes, so this can never confirm itself.  Pairs whose strict serial
    labels already disagree are never resolved here: leave-one-out on the
    259 757-row export measured 28.6% on that population — the minority of a
    re-registered model is a real, correlated cluster of meters (e.g. Меркурий
    230 under 23345-07 vs 80590-20), not noise the majority can absorb.
    """

    if not pool or len(strict_labels) > 1:
        return None
    best, count = min(pool.items(), key=lambda item: (-item[1], item[0]))
    total = sum(pool.values())
    if count >= RESOLVED_PAIR_MIN_SUPPORT and count / total >= RESOLVED_PAIR_DOMINANCE:
        return Choice(
            grsi=best,
            status=STATUS_AUTO,
            confidence=CONFIDENCE_MEDIUM,
            method="resolved_pair_majority",
            reason=(
                f"остальные строки пары «Тип+Модель»: {count}/{total} "
                f"решённых меток ({count / total:.1%}) — {best}"
            ),
            alternatives=tuple(sorted(g for g in pool if g != best)),
            equivalent_count=len(pool),
        )
    return None


def resolve_choices(
    billing_rows: Sequence[BillingRow], matches: object
) -> tuple[
    dict[int, Choice],
    dict[int, list[Mapping]],
    dict[int, str],
    dict[tuple[str, str], Counter],
]:
    """Build serial labels first; model inference is layered on them later."""

    by_row: dict[int, list[Mapping]] = defaultdict(list)
    for record in _records(matches):
        by_row[int(record.get("row_no") or 0)].append(record)

    direct_choices: dict[int, Choice] = {}
    trusted: dict[int, str] = {}
    for billing in billing_rows:
        records = by_row.get(billing.row_no, [])
        choice = _direct_choice(billing, records)
        if choice is not None:
            direct_choices[billing.row_no] = choice
            if choice.method == "serial_model":
                trusted[billing.row_no] = choice.grsi

    pair_labels: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for billing in billing_rows:
        grsi = trusted.get(billing.row_no)
        if grsi:
            pair_labels[pair_key(billing)][grsi] += 1
    return direct_choices, by_row, trusted, pair_labels


def _training_signature_pairs(
    billing_rows: Sequence[BillingRow],
    by_row: Mapping[int, Sequence[Mapping]],
    trusted: Mapping[int, str],
    pair_labels: Mapping[tuple[str, str], Counter],
) -> dict[tuple[str, str, str], set[tuple[str, str]]]:
    """Map exact Arshin signatures to conflicting raw billing model pairs."""

    conflicts = {pair for pair, labels in pair_labels.items() if len(labels) > 1}
    signatures: dict[tuple[str, str, str], set[tuple[str, str]]] = defaultdict(set)
    for billing in billing_rows:
        pair = pair_key(billing)
        truth = trusted.get(billing.row_no)
        if pair not in conflicts or not truth:
            continue
        for record in by_row.get(billing.row_no, []):
            grsi = clean_text(record.get("mit_number"))
            if grsi == truth and strict_model_match(
                billing.tip,
                billing.model,
                record.get("mit_notation"),
                record.get("mi_modification"),
            ):
                signature = (
                    grsi,
                    clean_text(record.get("mit_notation")),
                    clean_text(record.get("mi_modification")),
                )
                signatures[signature].add(pair)
    return signatures


def load_registry_serials(
    client: ClickHouseClient,
    billing_rows: Sequence[BillingRow],
    matches: object,
) -> object:
    """Download the unique full-snapshot serials needed by conflict models."""

    _, by_row, trusted, pair_labels = resolve_choices(billing_rows, matches)
    signatures = _training_signature_pairs(billing_rows, by_row, trusted, pair_labels)
    if not signatures:
        return pa.table(
            {
                "mit_number": pa.array([], type=pa.string()),
                "mit_notation": pa.array([], type=pa.string()),
                "mi_modification": pa.array([], type=pa.string()),
                "mi_number": pa.array([], type=pa.string()),
            }
        )
    logger.info("loading full serial series for %d exact signatures", len(signatures))
    payload = client.query(
        registry_serials_query(client.settings.db, list(signatures)), fmt="Parquet"
    )
    return pq.read_table(io.BytesIO(payload))


def self_check(
    billing_rows: Sequence[BillingRow],
    trusted: Mapping[int, str],
    pair_labels: Mapping[tuple[str, str], Counter],
    pair_candidates: Mapping[tuple[str, str], Sequence[Candidate]],
    evidence: SerialEvidence,
    numeric_evidence: NumericSeriesEvidence,
    alias_numeric_evidence: NumericSeriesEvidence,
    registry_numeric_evidence: RegistryNumericSeriesEvidence | None = None,
    windows: VerificationWindows | None = None,
) -> dict:
    """Leave-one-out check of model inference on strict serial+model labels."""

    counts: Counter = Counter()
    examples: list[dict] = []
    example_counts: Counter = Counter()
    pending: list[tuple[BillingRow, Choice, str]] = []
    resolved: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for billing in billing_rows:
        truth = trusted.get(billing.row_no)
        if not truth:
            continue
        key = pair_key(billing)
        other = Counter(pair_labels.get(key, {}))
        other[truth] -= 1
        if other[truth] <= 0:
            del other[truth]
        if other:
            choice = evidence.choice(billing, other, leave_one_out=True)
        else:
            choice = _model_choice(pair_candidates.get(key, []))
        choice = numeric_evidence.audit(billing, choice, leave_one_out=True)
        choice = alias_numeric_evidence.audit(billing, choice, leave_one_out=True)
        if registry_numeric_evidence is not None:
            choice = registry_numeric_evidence.audit(
                billing, choice, leave_one_out=True
            )
        if choice.status == STATUS_REVIEW and choice.grsi and choice.alternatives:
            refined = _registration_date_choice(
                billing, (choice.grsi, *choice.alternatives), windows
            )
            if refined is not None:
                choice = refined
        if choice.method in RESOLVED_LABEL_METHODS and choice.grsi:
            resolved[key][choice.grsi] += 1
        pending.append((billing, choice, truth))
    # second pass: pair consensus over resolved labels.  The target row is a
    # review row here, so its own label never entered the pool: no self-vote.
    for billing, choice, truth in pending:
        if choice.status == STATUS_REVIEW:
            consensus = _resolved_pair_choice(
                resolved.get(pair_key(billing)),
                pair_labels.get(pair_key(billing), Counter()),
            )
            if consensus is not None:
                choice = consensus
        method = choice.method
        predicted = choice.grsi
        counts[f"{method}_total"] += 1
        if predicted == truth:
            counts[f"{method}_correct"] += 1
        elif example_counts[method] < 10:
            example_counts[method] += 1
            examples.append(
                {
                    "row_no": billing.row_no,
                    "tip": billing.tip,
                    "model": billing.model,
                    "expected": truth,
                    "predicted": predicted,
                    "method": method,
                }
            )
    methods = {}
    for key in sorted(counts):
        if not key.endswith("_total"):
            continue
        method = key[:-6]
        total = counts[key]
        correct = counts[f"{method}_correct"]
        methods[method] = {
            "total": total,
            "correct": correct,
            "rate": round(correct / total, 6) if total else None,
        }
    return {"methods": methods, "mismatch_examples": examples}


@dataclass(frozen=True)
class Resolution:
    rows: list[list[object]]
    candidate_rows: list[list[object]]
    summary_rows: list[list[object]]
    report: dict


def resolve_rows(
    billing_rows: Sequence[BillingRow],
    matches: object,
    index: ModelIndex,
    *,
    registry_serials: object | None = None,
    windows: VerificationWindows | None = None,
) -> Resolution:
    """Resolve every billing row and render the three additional result sheets."""

    direct_choices, by_row, trusted, pair_labels = resolve_choices(
        billing_rows, matches
    )
    pair_order = list(dict.fromkeys(pair_key(row) for row in billing_rows))
    pair_counts = Counter(pair_key(row) for row in billing_rows)
    pair_candidates = {
        key: index.candidates(*key) for key in pair_order if not is_non_meter(*key)
    }
    evidence = SerialEvidence(billing_rows, trusted, pair_labels)
    numeric_evidence = NumericSeriesEvidence(billing_rows, trusted)
    alias_numeric_evidence = NumericSeriesEvidence(
        billing_rows, trusted, scope="model_alias"
    )
    registry_numeric_evidence = (
        RegistryNumericSeriesEvidence(
            billing_rows, by_row, trusted, pair_labels, registry_serials
        )
        if registry_serials is not None
        else None
    )

    choices: dict[int, Choice] = {}
    for billing in billing_rows:
        if is_non_meter(billing.tip, billing.model):
            choices[billing.row_no] = Choice(
                status=STATUS_NOT_METER,
                method="not_a_meter",
                reason="расчётная строка без физического прибора учёта",
            )
            continue
        direct = direct_choices.get(billing.row_no)
        if direct is not None and direct.method == "serial_model":
            choices[billing.row_no] = direct
            continue
        if direct is not None and direct.method == "serial_model_ambiguous":
            choices[billing.row_no] = _raw_serial_history_choice(
                billing, direct, by_row.get(billing.row_no, [])
            )
            continue
        labels = pair_labels.get(pair_key(billing), Counter())
        if labels:
            choice = evidence.choice(billing, labels)
            choice = numeric_evidence.audit(billing, choice)
            choice = alias_numeric_evidence.audit(billing, choice)
            if registry_numeric_evidence is not None:
                choice = registry_numeric_evidence.audit(billing, choice)
            choices[billing.row_no] = choice
            continue
        model_choice = _model_choice(pair_candidates.get(pair_key(billing), []))
        if model_choice.grsi:
            choices[billing.row_no] = model_choice
            continue
        records = by_row.get(billing.row_no, [])
        if records:
            best = _best_direct_record(records, billing)
            grsi = clean_text(best.get("mit_number"))
            if grsi:
                choices[billing.row_no] = Choice(
                    grsi=grsi,
                    status=STATUS_REVIEW,
                    confidence=CONFIDENCE_LOW,
                    method="serial_unconfirmed",
                    reason="серийник найден, но тип/модель не подтверждены",
                    record=best,
                )
                continue
        choices[billing.row_no] = Choice(reason="кандидаты в ГРСИ не найдены")

    # Registration-year evidence is the last resort for review rows: it never
    # overrides an automatic decision, it only picks the variant among the
    # alternatives of a conflict.
    for billing in billing_rows:
        choice = choices[billing.row_no]
        if choice.status == STATUS_REVIEW and choice.grsi and choice.alternatives:
            refined = _registration_date_choice(
                billing, (choice.grsi, *choice.alternatives), windows
            )
            if refined is not None:
                choices[billing.row_no] = refined

    # Pair consensus over resolved labels: when the rest of the billing pair
    # («Тип + Модель») was resolved by serial or date evidence with an
    # overwhelming majority, extend that label to the still-unresolved rows
    # (typically rows without a build year).  Review rows never vote, so a row
    # can never confirm itself.
    resolved: dict[tuple[str, str], Counter] = defaultdict(Counter)
    for billing in billing_rows:
        choice = choices[billing.row_no]
        if choice.method in RESOLVED_LABEL_METHODS and choice.grsi:
            resolved[pair_key(billing)][choice.grsi] += 1
    pair_audit = Counter()
    for billing in billing_rows:
        if choices[billing.row_no].status != STATUS_REVIEW:
            continue
        strict = pair_labels.get(pair_key(billing), Counter())
        consensus = _resolved_pair_choice(resolved.get(pair_key(billing)), strict)
        if consensus is not None:
            choices[billing.row_no] = consensus
            kind = "no_strict" if not strict else "unanimous"
            pair_audit[f"{kind}_rows"] += 1
            if len(resolved[pair_key(billing)]) > 1:
                pair_audit["dissenting_pool_rows"] += 1

    rows: list[list[object]] = []
    for billing in billing_rows:
        choice = choices[billing.row_no]
        record = choice.record
        registry = index.info(choice.grsi) if choice.grsi else RegistryInfo("")
        notation = registry.notation
        model_candidate = next(
            (
                candidate
                for candidate in pair_candidates.get(pair_key(billing), [])
                if candidate.grsi == choice.grsi
            ),
            None,
        )
        if model_candidate is not None and not registry.title:
            registry = RegistryInfo(
                grsi=choice.grsi,
                title=model_candidate.observed_title,
                notation=model_candidate.observed_notation,
                maker=registry.maker,
                status=registry.status,
                pub_date=registry.pub_date,
            )
            notation = notation or model_candidate.observed_notation
        if record is not None:
            if not registry.title:
                registry = RegistryInfo(
                    grsi=choice.grsi,
                    title=clean_text(
                        record.get("grsi_title") or record.get("mit_title")
                    ),
                    notation=clean_text(record.get("mit_notation")),
                    maker=clean_text(record.get("maker")),
                    status=registry.status,
                    pub_date=registry.pub_date,
                )
            notation = notation or clean_text(record.get("mit_notation"))
        modification = clean_text(record.get("mi_modification")) if record else ""
        if not modification and model_candidate is not None:
            modification = model_candidate.observed_modification
        verification = _as_date(record.get("verification_date")) if record else None
        valid = _as_date(record.get("valid_date")) if record else None
        rows.append(
            [
                billing.row_no,
                billing.serial,
                billing.tip,
                billing.model,
                choice.grsi,
                choice.status,
                choice.confidence,
                notation,
                modification,
                choice.method,
                choice.reason,
                choice.equivalent_count,
                ", ".join(choice.alternatives),
                registry.title,
                short_maker(registry.maker),
                registry.status,
                len(by_row.get(billing.row_no, [])),
                DateCell(verification) if verification else "",
                DateCell(valid) if valid else "",
                clean_text(record.get("vri_id")) if record else "",
            ]
        )

    candidate_rows: list[list[object]] = []
    for key in pair_order:
        candidates = pair_candidates.get(key, [])
        if not candidates:
            continue
        labels = pair_labels.get(key, Counter())
        label_text = ", ".join(
            f"{grsi}: {count}"
            for grsi, count in sorted(
                labels.items(), key=lambda item: (-item[1], item[0])
            )
        )
        for rank, candidate in enumerate(candidates[:5], start=1):
            candidate_rows.append(
                [
                    key[0],
                    key[1],
                    pair_counts[key],
                    label_text,
                    rank,
                    candidate.grsi,
                    round(candidate.quality, 2),
                    candidate.matched_alias,
                    candidate.match_kind,
                    candidate.records,
                    candidate.serials,
                    candidate.registry.title or candidate.observed_title,
                    candidate.registry.notation or candidate.observed_notation,
                    short_maker(candidate.registry.maker),
                    candidate.registry.status,
                ]
            )

    method_counts = Counter(choice.method for choice in choices.values())
    status_counts = Counter(choice.status for choice in choices.values())
    confidence_counts = Counter(choice.confidence for choice in choices.values())
    check = self_check(
        billing_rows,
        trusted,
        pair_labels,
        pair_candidates,
        evidence,
        numeric_evidence,
        alias_numeric_evidence,
        registry_numeric_evidence,
        windows,
    )
    historical_audit = {
        "numeric_series": numeric_evidence.report(),
        "numeric_aliases": alias_numeric_evidence.report(),
    }
    if registry_numeric_evidence is not None:
        historical_audit["registry_series"] = registry_numeric_evidence.report()
    historical_audit["resolved_pair"] = {
        "fired_rows": sum(
            pair_audit[k]
            for k in ("no_strict_rows", "unanimous_rows", "split_strict_rows")
        ),
        "by_pair_kind": dict(sorted(pair_audit.items())),
    }
    report = {
        "rows": len(billing_rows),
        "unique_type_models": len(pair_order),
        "serial_hit_rows": len(by_row),
        "strict_serial_model_rows": len(trusted),
        "with_grsi": sum(bool(choice.grsi) for choice in choices.values()),
        "without_grsi": sum(not choice.grsi for choice in choices.values()),
        "status": dict(sorted(status_counts.items())),
        "confidence": dict(sorted(confidence_counts.items())),
        "methods": dict(sorted(method_counts.items())),
        "historical_audit": historical_audit,
        "self_check": check,
    }

    summary_rows: list[list[object]] = [
        ["Всего строк биллинга", len(billing_rows), ""],
        ["Уникальных пар «Тип ПУ + Модель»", len(pair_order), ""],
        ["Строк с совпадением серийника", len(by_row), "калиброванный match"],
        ["Строк со строгим подтверждением серийника и модели", len(trusted), ""],
        ["Заполнен номер ГРСИ", report["with_grsi"], "включая кандидатов на проверку"],
        ["Не заполнен номер ГРСИ", report["without_grsi"], ""],
    ]
    for status, count in sorted(status_counts.items()):
        summary_rows.append([f"Решение: {status}", count, ""])
    for method, count in sorted(method_counts.items()):
        summary_rows.append([f"Метод: {method}", count, ""])
    numeric_report = numeric_evidence.report()
    numeric_validation = numeric_report["validation"]
    summary_rows.append(
        [
            "Исторический ГРСИ: числовые серийные ряды",
            f"{numeric_validation['correct']}/{numeric_validation['total']}",
            (
                f"доля: {numeric_validation['rate']}; принято кандидатов: "
                f"{numeric_report['accepted_candidates']}"
            ),
        ]
    )
    alias_report = alias_numeric_evidence.report()
    alias_validation = alias_report["validation"]
    summary_rows.append(
        [
            "Исторический ГРСИ: ряды нормализованных моделей",
            f"{alias_validation['correct']}/{alias_validation['total']}",
            (
                f"доля: {alias_validation['rate']}; принято кандидатов: "
                f"{alias_report['accepted_candidates']}"
            ),
        ]
    )
    if registry_numeric_evidence is not None:
        registry_report = registry_numeric_evidence.report()
        registry_validation = registry_report["validation"]
        summary_rows.append(
            [
                "Исторический ГРСИ: полные ряды Аршина",
                f"{registry_validation['correct']}/{registry_validation['total']}",
                (
                    f"доля: {registry_validation['rate']}; принято кандидатов: "
                    f"{registry_report['accepted_candidates']}"
                ),
            ]
        )
    summary_rows.append(
        ["Самопроверка", "", "leave-one-out на строгих serial+model метках"]
    )
    for method, values in check["methods"].items():
        summary_rows.append(
            [
                f"Самопроверка: {method}",
                f"{values['correct']}/{values['total']}",
                f"доля: {values['rate']}",
            ]
        )
    return Resolution(rows, candidate_rows, summary_rows, report)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match resolve`` (mounted by ``cli.py``)."""

    parser.add_argument(
        "--in", dest="in_file", metavar="BILLING.xlsx", help="billing XLSX"
    )
    parser.add_argument(
        "--sheet", metavar="NAME", help="billing sheet (default: first)"
    )
    parser.add_argument(
        "--out", metavar="RESULT.xlsx", help="default: <input>.grsi.xlsx"
    )
    parser.add_argument("--columns-map", metavar="MAP.json", help="JSON column map")
    parser.add_argument(
        "--matches-parquet",
        metavar="FILE.parquet",
        help="reuse a previous match answer instead of uploading/querying billing",
    )
    parser.add_argument(
        "--full-series",
        action="store_true",
        help="train conflict series on exact signatures from the whole snapshot",
    )
    parser.add_argument(
        "--series-parquet",
        metavar="FILE.parquet",
        help="reuse a previous --full-series answer instead of querying it again",
    )
    parser.add_argument(
        "--series-out",
        metavar="FILE.parquet",
        help="save the --full-series answer for a later --series-parquet run",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--dry-run", action="store_true", help="read the workbook only")


def _emit(report: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))


def run(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Execute serial matching plus the graded model resolver."""

    settings = settings or load_settings()
    if not getattr(args, "in_file", None):
        print("error: resolve requires --in BILLING.xlsx", file=sys.stderr)
        return 2
    in_file = Path(args.in_file)
    if not in_file.is_file():
        raise ResolveError(f"billing file not found: {in_file}")
    columns = (
        load_columns_map(args.columns_map)
        if args.columns_map
        else dict(DEFAULT_COLUMNS)
    )
    extract: BillingExtract = read_billing(in_file, sheet=args.sheet, columns=columns)
    out_file = Path(args.out) if args.out else in_file.with_suffix(".grsi.xlsx")
    if args.dry_run:
        _emit(
            {
                "file": str(in_file),
                "sheet": extract.sheet,
                "rows": len(extract.rows),
                "skipped_empty_serial": extract.skipped_empty_serial,
                "out": str(out_file),
                "dry_run": True,
            },
            args.json,
        )
        return 0
    if not extract.rows:
        raise ResolveError(f"{in_file}: no billing rows with a serial number")

    client = ClickHouseClient(settings)
    if args.matches_parquet:
        matches = pq.read_table(args.matches_parquet)
        match_report = {
            "records": matches.num_rows,
            "matched_rows": len(set(matches.column("row_no").to_pylist())),
            "matches_source": str(args.matches_parquet),
        }
    else:
        if not client.has_table(BILLING_TABLE, settings.db):
            ensure_schema(client)
        run_id = new_run_id()
        match_report = upload_billing(client, extract.rows, run_id)
        matches, query_report = run_match(client, run_id)
        match_report.update(query_report)

    if getattr(args, "series_out", None) and (
        getattr(args, "series_parquet", None) or not getattr(args, "full_series", False)
    ):
        raise ResolveError(
            "--series-out requires --full-series without --series-parquet"
        )
    registry_serials = None
    if getattr(args, "series_parquet", None):
        registry_serials = pq.read_table(args.series_parquet)
        match_report["series_source"] = args.series_parquet
    elif getattr(args, "full_series", False):
        registry_serials = load_registry_serials(client, extract.rows, matches)
    if registry_serials is not None and getattr(args, "series_out", None):
        pq.write_table(registry_serials, args.series_out)
        match_report["series_out"] = args.series_out
    if registry_serials is not None:
        match_report["series_records"] = (
            int(registry_serials.num_rows)
            if hasattr(registry_serials, "num_rows")
            else len(registry_serials)
        )

    logger.info("building the GRSI model dictionary")
    registry_rows, dictionary_rows = load_model_tables(client)
    index = ModelIndex(registry_rows, dictionary_rows)
    logger.info(
        "model dictionary: %d registry rows, %d type entries",
        len(registry_rows),
        len(index.entries),
    )
    logger.info("reading the first-verification windows")
    windows = load_verification_windows(client)
    resolution = resolve_rows(
        extract.rows,
        matches,
        index,
        registry_serials=registry_serials,
        windows=windows,
    )

    sheets = [
        SheetSpec(
            SHEET_NAME,
            build_arshin_rows(
                matches,
                layout=arshin_layout(extract),
                dogovor=dogovor_map(extract),
            ),
        ),
        SheetSpec(
            FINAL_SHEET,
            build_final_rows(extract.rows, matches),
            FINAL_HEADERS,
            FINAL_WIDTHS,
        ),
        SheetSpec(GRSI_SHEET, resolution.rows, GRSI_HEADERS, GRSI_WIDTHS),
        SheetSpec(
            CANDIDATES_SHEET,
            resolution.candidate_rows,
            CANDIDATE_HEADERS,
            CANDIDATE_WIDTHS,
        ),
        SheetSpec(
            SUMMARY_SHEET,
            resolution.summary_rows,
            ("Показатель", "Значение", "Комментарий"),
            (58, 24, 64),
        ),
    ]
    report = {
        "file": str(in_file),
        "sheet": extract.sheet,
        "out": str(out_file),
        **match_report,
        **resolution.report,
    }
    report.update(write_sheets(in_file, out_file, sheets))
    _emit(report, args.json)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="arshin-match resolve",
        description="Assign GRSI numbers using serial and billing-model evidence.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    try:
        return run(args)
    except (ResolveError, MatchError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
