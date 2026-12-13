"""Offline end-to-end self-test (``arshin-match selftest``).

Two checks run against the configured ClickHouse; no internet access is
needed because every input is generated here or versioned in the repo:

1. **fixture pipeline** — a deterministic 10 000-row verification snapshot
   is generated (titles covering all four electricity-filter branches,
   heat/water meters that must never match, garbage verification dates,
   serials with spaces and leading zeros), converted to parquet with
   :mod:`arshin_match.toparquet`, loaded into scratch tables
   (``*_selftest`` — the DB user may only create tables inside
   ``ARSHIN_DB``, the ``*_matchtest`` pattern), matched against a 100-PU
   billing list and compared with the expected hits computed by
   construction;
2. **sample invariant** — ``data/sample.xlsx`` (250 real meter serials,
   AGENTS.md "Test data") is matched against the production ``poverki``
   and must hit 250/250; the check is skipped with a note when the table
   is empty (a fresh database only runs the fixture pipeline).

The generated fixture files (snapshot zip + parquet dataset) live in
``--fixture DIR`` (default: ``tests/fixtures``, git-ignored) and the
scratch tables are dropped when the check finishes.  Exit code 0 when no
check failed.  Mounted as ``arshin-match selftest`` by ``cli.py`` and
runnable standalone (``python -m arshin_match.selftest``).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import logging
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from .ch import ClickHouseClient
from .config import Settings, load_settings
from .load import MAIN_TABLE, count_rows, ensure_schema, load_dataset
from .match import (
    BillingRow,
    MatchTables,
    billing_csv,
    new_run_id,
    read_billing,
    run_match,
    upload_billing,
)
from .rules import normalize_serial
from .toparquet import convert

logger = logging.getLogger(__name__)

# parents: selftest.py -> arshin_match -> src -> repo root (same pattern as
# load.DEFAULT_SCHEMA_FILE).
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures"
DEFAULT_SAMPLE_FILE = REPO_ROOT / "data" / "sample.xlsx"

FIXTURE_ROWS = 10_000
FIXTURE_PUS = 100
FIXTURE_MATCHED_ROWS = 75
FIXTURE_RECORDS = 85
SNAPSHOT_NAME = "selftest-snapshot.zip"
DATASET_DIRNAME = "selftest_parquet"
CSV_ENTRY = "selftest.csv"

SAMPLE_EXPECTED_HITS = 250
# The sample invariant scans the full 582M-row poverki (normalized serial
# cannot use the primary index): minutes, not seconds.
SAMPLE_MATCH_TIMEOUT = 1800.0

# Scratch clones of the three tables (CREATE ... AS is granted in ARSHIN_DB).
SCRATCH = MatchTables(
    billing="billing_selftest",
    poverki="poverki_selftest",
    grsi="grsi_selftest",
)

# (mit_number, title, maker) for titles that must pass the calibrated
# electricity filter; the titles cover all four branches (AGENTS.md).
ELECTRIC = (
    ("79430-20", "Счетчики электрической энергии однофазные", "ООО «РОКИП»"),
    ("63524-16", "Счетчики ватт-часов активной энергии", "ПАО «ИТКО»"),
    ("83258-21", "Счетчики трехфазные статические", "АО «ЭЛЕКТРОН»"),
    ("14447-99", "Счетчики трехфазные индукционные", "ЗАО «ЗАВОД ПУ»"),
    ("83910-21", "Счётчики электрической энергии", "ООО «МЕТРОЛОГ»"),
)
HEAT = ("12345-67", "Счетчики тепловой энергии")
WATER = ("22222-11", "Счетчики воды холодной")

# Serial blocks of the generated snapshot; the counts sum to FIXTURE_ROWS.
SINGLE_BASE, SINGLE_COUNT = 7_100_000, 4_900  # one verification each
MULTI_BASE, MULTI_COUNT = 7_104_900, 5  # three verifications each
HEAT_BASE, HEAT_COUNT = 7_300_000, 2_000  # filtered out by ТЕПЛ
WATER_BASE, WATER_COUNT = 7_400_000, 2_000  # filtered out entirely
GARBAGE_BASE, GARBAGE_COUNT = 7_500_000, 1_085  # 0001- dates -> NULL
ABSENT_BASE, ABSENT_COUNT = 9_800_000, 10  # referenced but not present

GARBAGE_DATE = "0001-01-01"
MULTI_DATES = (dt.date(2021, 3, 1), dt.date(2022, 6, 15), dt.date(2023, 9, 30))
_ORG_PLAIN = "ФГУ «Ростест-Москва»"
# Quoting exercise for the CSV layer: the ';' and the quotes must survive the
# csv round-trip exactly as in the real snapshot (AGENTS.md).
_ORG_QUOTED = 'АО "ННПО «ИМЕНИ ФРУНЗ»; филиал"'


class SelfTestError(RuntimeError):
    """The self-test fixture could not be built or written."""


@dataclass(frozen=True)
class Fixture:
    """The generated fixture: snapshot rows, billing list and expectations.

    ``hits`` are the expected match records in the exact query order:
    ``(row_no, serial_norm, mit_number, verification_date)`` sorted by
    ``row_no`` then ``verification_date DESC`` (garbage dates -> ``None``).
    """

    rows: list[list[str]]
    billing: list[BillingRow]
    hits: list[tuple[int, str, str, dt.date | None]]
    grsi: list[tuple[str, str, str]]
    matched_rows: int
    records: int


def _row(
    vri: str,
    serial: str,
    mit: str,
    title: str,
    vdate: str,
    valid: str = "",
    org: str = _ORG_PLAIN,
) -> list[str]:
    """One raw 16-column snapshot CSV row (dates as strings)."""
    return [
        vri,
        org,
        mit,
        title,
        "САМ-2",
        "Мод.1",
        serial,
        vdate,
        valid,
        "123/24",
        "1",
        "2024-05-01 12:00:00.123",
        "",
        "",
        "",
        "",
    ]


def build_fixture() -> Fixture:
    """Build the deterministic fixture: rows, billing list and expectations.

    The expected hits are not a hand-written snapshot but derived from the
    very records that were generated, so the fixture and its expectations
    cannot drift apart.
    """
    rows: list[list[str]] = []
    records: dict[str, list[tuple[str, dt.date | None]]] = {}

    def add(
        serial: str, mit: str, title: str, vdate_str: str, vdate: dt.date | None
    ) -> None:
        org = _ORG_QUOTED if len(rows) % 250 == 99 else _ORG_PLAIN
        valid = (
            ""
            if vdate is None or len(rows) % 5 == 0
            else str(vdate + dt.timedelta(days=5843))
        )
        rows.append(
            _row(f"ST{len(rows):06d}", serial, mit, title, vdate_str, valid, org)
        )
        records.setdefault(serial, []).append((mit, vdate))

    for i in range(SINGLE_COUNT):  # block A: one verification per serial
        mit, title, _ = ELECTRIC[i % len(ELECTRIC)]
        vdate = dt.date(2020, 1, 1) + dt.timedelta(days=i % 2200)
        add(str(SINGLE_BASE + i), mit, title, vdate.isoformat(), vdate)
    for j in range(MULTI_COUNT):  # block B: three verifications per serial
        mit, title, _ = ELECTRIC[j % len(ELECTRIC)]
        for vdate in MULTI_DATES:
            add(str(MULTI_BASE + j), mit, title, vdate.isoformat(), vdate)
    for i in range(HEAT_COUNT):  # block C: heat meters (must not match)
        mit, title = HEAT
        vdate = dt.date(2021, 5, 5) + dt.timedelta(days=i % 900)
        add(str(HEAT_BASE + i), mit, title, vdate.isoformat(), vdate)
    for i in range(WATER_COUNT):  # block D: water meters (must not match)
        mit, title = WATER
        vdate = dt.date(2021, 5, 5) + dt.timedelta(days=i % 900)
        add(str(WATER_BASE + i), mit, title, vdate.isoformat(), vdate)
    for i in range(GARBAGE_COUNT):  # block E: garbage dates -> NULL
        mit, title, _ = ELECTRIC[i % len(ELECTRIC)]
        add(str(GARBAGE_BASE + i), mit, title, GARBAGE_DATE, None)
    if len(rows) != FIXTURE_ROWS:
        raise SelfTestError(f"fixture built {len(rows)} rows, expected {FIXTURE_ROWS}")

    billing: list[BillingRow] = []
    hits: list[tuple[int, str, str, dt.date | None]] = []

    def pu(raw: str, tip: str, model: str) -> int:
        billing.append(
            BillingRow(
                row_no=len(billing) + 1,
                serial=raw,
                serial_norm=normalize_serial(raw),
                tip=tip,
                model=model,
            )
        )
        return len(billing)

    def hit(row_no: int, serial: str) -> None:
        norm = normalize_serial(serial)
        freshest_first = sorted(
            records[serial], key=lambda r: r[1] or dt.date.min, reverse=True
        )
        for mit, vdate in freshest_first:
            hits.append((row_no, norm, mit, vdate))

    # 69 single-record meters, some written with leading zeros and spaces to
    # exercise the normalization on the billing side.
    for i in range(69):
        serial = str(SINGLE_BASE + i)
        raw = f"0{serial}" if i % 3 == 1 else f"00 {serial} " if i % 3 == 2 else serial
        hit(pu(raw, "ФИКСТУРА-ОДНО", "САМ-2"), serial)
    for j in range(MULTI_COUNT):  # 5 multi-record meters (freshest first)
        hit(pu(str(MULTI_BASE + j), "ФИКСТУРА-ТРИ", "САМ-2"), str(MULTI_BASE + j))
    # 1 meter whose only verification carries a garbage date (NULL result).
    hit(pu(str(GARBAGE_BASE), "ФИКСТУРА-ДАТА", "САМ-2"), str(GARBAGE_BASE))
    for i in range(15):  # 15 heat meters: present but filtered out
        pu(str(HEAT_BASE + i), "ТЕПЛО", "ТВ-1")
    for i in range(ABSENT_COUNT):  # 10 serials absent from the snapshot
        pu(str(ABSENT_BASE + i), "НЕТ В БАЗЕ", "—")
    if len(billing) != FIXTURE_PUS:
        raise SelfTestError(
            f"fixture billing has {len(billing)} PUs, expected {FIXTURE_PUS}"
        )

    fixture = Fixture(
        rows=rows,
        billing=billing,
        hits=hits,
        grsi=[(mit, title, maker) for mit, title, maker in ELECTRIC],
        matched_rows=len({h[0] for h in hits}),
        records=len(hits),
    )
    if (fixture.matched_rows, fixture.records) != (
        FIXTURE_MATCHED_ROWS,
        FIXTURE_RECORDS,
    ):
        raise SelfTestError(
            f"fixture expectations drifted: {fixture.matched_rows}/"
            f"{fixture.records}, expected {FIXTURE_MATCHED_ROWS}/{FIXTURE_RECORDS}"
        )
    return fixture


def write_snapshot(path: Path, rows: list[list[str]]) -> Path:
    """Write the fixture rows as the exporter's CSV inside a snapshot zip."""
    buf = io.StringIO()
    csv.writer(buf, delimiter=";", lineterminator="\n").writerows(rows)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(CSV_ENTRY, buf.getvalue())
    return path


def _check(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def run_fixture_check(
    client: ClickHouseClient,
    fixture_dir: Path,
    *,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Generate, convert, load and match the fixture; compare with expected."""
    progress = progress or (lambda msg: logger.info("%s", msg))
    fixture = build_fixture()
    fixture_dir = Path(fixture_dir)
    snapshot = write_snapshot(fixture_dir / SNAPSHOT_NAME, fixture.rows)
    dataset_dir = fixture_dir / DATASET_DIRNAME
    manifest = convert(snapshot, dataset_dir, workers=1, progress=progress, force=True)
    if manifest["rows"] != FIXTURE_ROWS:
        return _check(
            "fixture-pipeline",
            "fail",
            f"converted {manifest['rows']:,} rows, expected {FIXTURE_ROWS:,}",
        )

    ensure_schema(client)
    db = client.settings.db
    for scratch, base in (
        (SCRATCH.poverki, MAIN_TABLE),
        (SCRATCH.grsi, "grsi"),
        (SCRATCH.billing, "billing"),
    ):
        client.query(f"DROP TABLE IF EXISTS {db}.{scratch}")
        client.query(f"CREATE TABLE {db}.{scratch} AS {db}.{base}")
    try:
        loaded = load_dataset(
            client, dataset_dir, table=SCRATCH.poverki, progress=progress
        )
        values = ", ".join(f"('{g}', '{t}', '{m}')" for g, t, m in fixture.grsi)
        client.query(
            f"INSERT INTO {db}.{SCRATCH.grsi} (grsi, title, maker) VALUES {values}"
        )
        run_id = new_run_id()
        client.insert_csv(SCRATCH.billing, billing_csv(fixture.billing, run_id))
        table, report = run_match(client, run_id, tables=SCRATCH, progress=progress)

        problems: list[str] = []
        if loaded["rows_after"] != FIXTURE_ROWS:
            problems.append(
                f"loaded {loaded['rows_after']:,} rows, expected {FIXTURE_ROWS:,}"
            )
        if (report["records"], report["matched_rows"]) != (
            fixture.records,
            fixture.matched_rows,
        ):
            problems.append(
                f"match report {report['records']} records / {report['matched_rows']} "
                f"rows, expected {fixture.records} / {fixture.matched_rows}"
            )
        result = table.to_pylist()
        hits = [
            (r["row_no"], r["serial_norm"], r["mit_number"], r["verification_date"])
            for r in result
        ]
        if hits != fixture.hits:
            index = next(
                (
                    i
                    for i, (got, want) in enumerate(
                        zip(hits, fixture.hits, strict=False)
                    )
                    if got != want
                ),
                min(len(hits), len(fixture.hits)),
            )
            got = hits[index] if index < len(hits) else "(missing)"
            want = fixture.hits[index] if index < len(fixture.hits) else "(extra)"
            problems.append(f"hits differ at #{index}: got {got}, expected {want}")
        expected_makers = {g: m for g, _, m in fixture.grsi}
        bad_makers = {
            r["mit_number"]: r["maker"]
            for r in result
            if r["maker"] != expected_makers.get(r["mit_number"])
        }
        if bad_makers:
            problems.append(f"grsi LEFT JOIN maker mismatch: {bad_makers}")
    finally:
        for scratch in (SCRATCH.poverki, SCRATCH.grsi, SCRATCH.billing):
            client.query(f"DROP TABLE IF EXISTS {db}.{scratch}")

    if problems:
        return _check("fixture-pipeline", "fail", "; ".join(problems))
    return _check(
        "fixture-pipeline",
        "ok",
        f"{FIXTURE_ROWS:,} rows -> {FIXTURE_PUS} PUs -> {fixture.records} records "
        f"/ {fixture.matched_rows} rows with hits (scratch tables dropped)",
    )


def run_sample_check(
    client: ClickHouseClient,
    sample_file: Path = DEFAULT_SAMPLE_FILE,
    *,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Match ``data/sample.xlsx`` against the production tables: 250/250."""
    progress = progress or (lambda msg: logger.info("%s", msg))
    sample_file = Path(sample_file)
    if not sample_file.is_file():
        return _check("sample-invariant", "fail", f"sample not found: {sample_file}")
    rows = count_rows(client, MAIN_TABLE)
    if rows == 0:
        return _check(
            "sample-invariant",
            "skip",
            f"{client.settings.db}.{MAIN_TABLE} is empty — "
            "run arshin-match update first",
        )
    extract = read_billing(sample_file)
    if len(extract.rows) != SAMPLE_EXPECTED_HITS:
        return _check(
            "sample-invariant",
            "fail",
            f"{sample_file}: {len(extract.rows)} billing rows, "
            f"expected {SAMPLE_EXPECTED_HITS}",
        )
    run_id = new_run_id()
    upload_billing(client, extract.rows, run_id, progress=progress)
    _, report = run_match(client, run_id, progress=progress)
    detail = (
        f"{report['matched_rows']}/{SAMPLE_EXPECTED_HITS} serials matched "
        f"({report['records']} records) in {rows:,} poverki rows"
    )
    if report["matched_rows"] != SAMPLE_EXPECTED_HITS:
        return _check("sample-invariant", "fail", detail)
    return _check("sample-invariant", "ok", detail)


def run_selftest(
    client: ClickHouseClient,
    fixture_dir: Path,
    *,
    sample_file: Path = DEFAULT_SAMPLE_FILE,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Run both checks and return ``{ok, checks}``; a crashing check fails."""
    checks: list[dict] = []
    for name, call in (
        (
            "fixture-pipeline",
            lambda: run_fixture_check(client, fixture_dir, progress=progress),
        ),
        (
            "sample-invariant",
            lambda: run_sample_check(client, sample_file, progress=progress),
        ),
    ):
        try:
            checks.append(call())
        except Exception as exc:  # a broken check must still produce a report
            logger.debug("selftest check %s crashed", name, exc_info=True)
            checks.append(_check(name, "fail", f"{type(exc).__name__}: {exc}"))
    return {"ok": all(c["status"] != "fail" for c in checks), "checks": checks}


# -- CLI -------------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match selftest`` (mounted by ``cli.py``)."""
    parser.add_argument(
        "--fixture",
        metavar="DIR",
        help=(
            "directory for the generated fixture files "
            f"(default: {DEFAULT_FIXTURE_DIR})"
        ),
    )
    parser.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )


def run(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Execute ``arshin-match selftest``; exit 0 when no check failed."""
    settings = settings or load_settings()
    fixture_dir = Path(args.fixture) if args.fixture else DEFAULT_FIXTURE_DIR
    client = ClickHouseClient(
        replace(settings, http_timeout=max(settings.http_timeout, SAMPLE_MATCH_TIMEOUT))
    )
    report = run_selftest(client, fixture_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        for check in report["checks"]:
            print(f"{check['name']:<18}  {check['status']:<4}  {check['detail']}")
        print("selftest: " + ("ok" if report["ok"] else "FAILURES, see above"))
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point (``python -m arshin_match.selftest``)."""
    parser = argparse.ArgumentParser(
        prog="arshin-match selftest",
        description="Offline end-to-end check on generated fixtures.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    try:
        return run(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
