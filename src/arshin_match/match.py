"""Billing XLSX -> ``arshin.billing`` -> matching query (the ``match`` pipeline).

Stage 1 reads a billing export workbook with ``openpyxl``, normalizes every
serial number with the calibrated rule
(:func:`arshin_match.rules.normalize_serial`) and uploads the meter list into
``arshin.billing`` with ``INSERT ... FORMAT CSV`` under a unique ``run_id``, so
concurrent runs cannot interfere with each other (the matching query filters on
that ``run_id``).

Stage 2 runs the calibrated matching query (AGENTS.md "Matching rules"): an
INNER join of the billing list against ``poverki`` on the normalized serial,
with the electricity-meter filter **inside** the ``poverki`` subquery (outside
it the join probes all ~582M rows instead of ~13M), a LEFT JOIN to ``grsi``
for the registry title and maker, and the result ordered by ``row_no`` then
``verification_date DESC``.  The answer comes back as ``FORMAT Parquet`` and is
read with pyarrow.

Stage 3 renders the result sheets into a copy of the billing workbook
(the input file is never modified): «Аршин» — every verification record as
a 19-column row (:mod:`arshin_match.xlsxwrite`), «Финал» — one row per
billing row chosen by the calibrated priority tuple
(:mod:`arshin_match.final`).  The ``INDEX/MATCH`` layout of «Аршин» is
derived from the columns the billing sheet actually has
(:func:`arshin_layout`).

Column headers are configurable through ``--columns-map`` (a JSON object
``{logical: header}`` merged over the defaults).  The defaults are the
headers of the versioned sample ``data/sample.xlsx``:
``Номер строки``, ``Серийный номер``, ``Тип ПУ``, ``Модель``.  The four
default fields must be present in the sheet; ``dogovor``/``kod_object``/``id``
are optional — a map may name them, and a sheet may lack them (the sample
does), in which case they read as empty strings.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
from openpyxl.utils import get_column_letter

from .ch import ClickHouseClient, _check_ident
from .config import Settings, load_settings
from .final import FINAL_HEADERS, FINAL_SHEET, FINAL_WIDTHS, build_final_rows
from .load import ensure_schema
from .rules import electricity_filter_sql, normalize_serial, serial_norm_sql
from .xlsxwrite import (
    SHEET_NAME,
    ArshinLayout,
    SheetSpec,
    XlsxWriteError,
    build_arshin_rows,
    write_sheets,
)

logger = logging.getLogger(__name__)

BILLING_TABLE = "billing"
UPLOAD_CHUNK_ROWS = 100_000

# Logical field -> default sheet header (the headers of data/sample.xlsx).
DEFAULT_COLUMNS = {
    "row_no": "Номер строки",
    "serial": "Серийный номер",
    "tip": "Тип ПУ",
    "model": "Модель",
    "year": "Год выпуска",
    "installed": "Дата установки",
}
# Optional logical fields: read only when the map names them, and tolerated
# when the sheet lacks the named header (the billing sample has no
# contract/object/ID columns).
OPTIONAL_FIELDS = ("dogovor", "kod_object", "id", "year", "installed")
KNOWN_FIELDS = (*DEFAULT_COLUMNS, *OPTIONAL_FIELDS)

# Control characters must not reach the CSV upload (AGENTS.md).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]")


class MatchError(RuntimeError):
    """The billing workbook could not be read or uploaded."""


@dataclass(frozen=True)
class BillingRow:
    """One billing meter: sheet row number, raw and normalized serial."""

    row_no: int
    serial: str
    serial_norm: str
    tip: str = ""
    model: str = ""
    dogovor: str = ""
    kod_object: str = ""
    id_pu: str = ""
    year: str = ""
    installed: str = ""


@dataclass(frozen=True)
class BillingExtract:
    """Extraction result: the rows plus what happened while reading.

    ``columns`` maps every resolved logical field to its 0-based sheet
    column index — the result sheets use it to point their ``INDEX/MATCH``
    formulas at the columns the billing export actually has.
    """

    sheet: str
    rows: list[BillingRow]
    skipped_empty_serial: int = 0
    columns: dict[str, int] = field(default_factory=dict)


def clean_cell(value: object) -> str:
    """Excel cell value -> plain string without control characters.

    Whole-number floats (Excel stores every number as a float) lose their
    trailing ``.0``; everything else is stringified and stripped.
    """
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return _CONTROL_RE.sub("", str(value)).strip()


def new_run_id() -> int:
    """Unique per-run label for ``arshin.billing.run_id`` (UInt64-safe)."""
    return time.time_ns()


def load_columns_map(path: Path | str) -> dict[str, str]:
    """Read a JSON ``{logical: header}`` map merged over the defaults."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MatchError(f"{path}: unreadable columns map: {exc}") from exc
    if not isinstance(raw, dict):
        raise MatchError(f"{path}: columns map must be a JSON object")
    unknown = sorted(k for k in raw if k not in KNOWN_FIELDS)
    if unknown:
        raise MatchError(
            f"{path}: unknown column(s) {', '.join(unknown)}; "
            f"known: {', '.join(KNOWN_FIELDS)}"
        )
    columns = dict(DEFAULT_COLUMNS)
    for key, header in raw.items():
        if not isinstance(header, str) or not header.strip():
            raise MatchError(f"{path}: column {key!r} must map to a header string")
        columns[key] = header.strip()
    return columns


def _resolve_columns(headers: list[str], columns: dict[str, str]) -> dict[str, int]:
    """Map every logical field to its 0-based sheet column index.

    A missing required header is an error (the sheet is not a billing
    export); a missing optional header only warns, so one columns map can be
    reused across exports that do and do not carry the optional columns.
    """
    positions: dict[str, int] = {}
    for index, header in enumerate(headers):
        positions.setdefault(header, index)
    resolved: dict[str, int] = {}
    missing: list[str] = []
    for name, header in columns.items():
        if header in positions:
            resolved[name] = positions[header]
        elif name in OPTIONAL_FIELDS:
            logger.warning("sheet has no column %r; field %r stays empty", header, name)
        else:
            missing.append(header)
    if missing:
        present = ", ".join(h for h in headers if h) or "(none)"
        raise MatchError(
            f"columns not found in sheet: {', '.join(missing)}; "
            f"sheet headers: {present}"
        )
    return resolved


def _row_no(value: str, position: int) -> int:
    """Row number from the sheet; a blank cell falls back to the row position."""
    if not value:
        return position
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return int(float(value))
    except ValueError:
        raise MatchError(f"row number {value!r} is not an integer") from None


def read_billing(
    path: Path | str,
    *,
    sheet: str | None = None,
    columns: dict[str, str] | None = None,
) -> BillingExtract:
    """Read the billing sheet into normalized rows (no database access).

    ``sheet`` defaults to the first sheet; ``columns`` defaults to
    :data:`DEFAULT_COLUMNS`.  Rows without a serial number are skipped (they
    can never match) and counted; fully blank rows are ignored silently.
    """
    path = Path(path)
    columns = dict(DEFAULT_COLUMNS) if columns is None else columns
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet is None:
            worksheet = workbook[workbook.sheetnames[0]]
        elif sheet in workbook.sheetnames:
            worksheet = workbook[sheet]
        else:
            raise MatchError(
                f"{path}: sheet {sheet!r} not found; "
                f"sheets: {', '.join(workbook.sheetnames)}"
            )
        rows_iter = worksheet.iter_rows(values_only=True)
        try:
            header_cells = next(rows_iter)
        except StopIteration:
            raise MatchError(f"{path}: sheet {worksheet.title!r} is empty") from None
        headers = [clean_cell(value) for value in header_cells]
        resolved = _resolve_columns(headers, columns)

        def cell(row: tuple, name: str) -> str:
            index = resolved.get(name)
            if index is None or index >= len(row):
                return ""
            return clean_cell(row[index])

        rows: list[BillingRow] = []
        skipped = 0
        for position, raw in enumerate(rows_iter, start=1):
            if not any(clean_cell(value) for value in raw):
                continue  # fully blank row
            serial = cell(raw, "serial")
            if not serial:
                skipped += 1
                continue
            rows.append(
                BillingRow(
                    row_no=_row_no(cell(raw, "row_no"), position),
                    serial=serial,
                    serial_norm=normalize_serial(serial),
                    tip=cell(raw, "tip"),
                    model=cell(raw, "model"),
                    dogovor=cell(raw, "dogovor"),
                    kod_object=cell(raw, "kod_object"),
                    id_pu=cell(raw, "id"),
                    year=cell(raw, "year"),
                    installed=cell(raw, "installed"),
                )
            )
        return BillingExtract(
            sheet=worksheet.title,
            rows=rows,
            skipped_empty_serial=skipped,
            columns=resolved,
        )
    finally:
        workbook.close()


# -- upload ------------------------------------------------------------------------


def billing_csv(rows: Sequence[BillingRow], run_id: int) -> bytes:
    """One ``INSERT ... FORMAT CSV`` chunk of the ``arshin.billing`` columns."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for row in rows:
        writer.writerow(
            [run_id, row.row_no, row.serial, row.serial_norm, row.tip, row.model]
        )
    return buf.getvalue().encode("utf-8")


def upload_billing(
    client: ClickHouseClient,
    rows: Sequence[BillingRow],
    run_id: int,
    *,
    chunk_rows: int = UPLOAD_CHUNK_ROWS,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Insert the meter list into ``arshin.billing`` under ``run_id``.

    The rows are uploaded in chunks so a retried ``INSERT`` never re-sends
    the whole list (retries live in :class:`~arshin_match.ch.ClickHouseClient`).
    """
    progress = progress or (lambda msg: logger.info("%s", msg))
    total = len(rows)
    chunks = 0
    for start in range(0, total, chunk_rows):
        chunk = rows[start : start + chunk_rows]
        client.insert_csv(BILLING_TABLE, billing_csv(chunk, run_id))
        chunks += 1
        progress(f"  billing rows {min(start + chunk_rows, total):,}/{total:,}")
    return {"table": BILLING_TABLE, "run_id": run_id, "rows": total, "chunks": chunks}


# -- matching query (stage 2) --------------------------------------------------------

# Columns of the matching answer, in order (the result sheets map onto these).
MATCH_COLUMNS = (
    "row_no",
    "serial",
    "serial_norm",
    "tip",
    "model",
    "vri_id",
    "mit_number",
    "mit_title",
    "mit_notation",
    "mi_modification",
    "mi_number",
    "verification_date",
    "valid_date",
    "org_title",
    "result_docnum",
    "applicability",
    "grsi_title",
    "maker",
)


@dataclass(frozen=True)
class MatchTables:
    """Tables the matching query joins; the integration tests point it at
    scratch tables (the DB user may only create tables inside ``ARSHIN_DB``)."""

    billing: str = BILLING_TABLE
    poverki: str = "poverki"
    grsi: str = "grsi"


MATCH_TABLES = MatchTables()


def match_sql(run_id: int, database: str, tables: MatchTables = MATCH_TABLES) -> str:
    """The calibrated matching query for one ``run_id`` (AGENTS.md rules).

    The electricity filter is **inside** the ``poverki`` subquery; the join key
    is the normalized serial on both sides; ``grsi`` is LEFT-joined on the
    registry number for the «Наименование»/«Производитель» columns; the sort
    is ``row_no`` then ``verification_date DESC``.
    """
    db = _check_ident("database", database)
    billing = _check_ident("billing table", tables.billing)
    poverki = _check_ident("poverki table", tables.poverki)
    grsi = _check_ident("grsi table", tables.grsi)
    return f"""
SELECT
    b.row_no,
    b.serial,
    b.serial_norm,
    b.tip,
    b.model,
    p.vri_id,
    p.mit_number,
    p.mit_title,
    p.mit_notation,
    p.mi_modification,
    p.mi_number,
    p.verification_date,
    p.valid_date,
    p.org_title,
    p.result_docnum,
    p.applicability,
    g.title AS grsi_title,
    g.maker AS maker
FROM {db}.{billing} AS b
INNER JOIN (
    SELECT
        vri_id, mit_number, mit_title, mit_notation, mi_modification,
        mi_number, verification_date, valid_date, org_title,
        result_docnum, applicability
    FROM {db}.{poverki}
    WHERE {electricity_filter_sql()}
) AS p ON b.serial_norm = {serial_norm_sql("p.mi_number")}
LEFT JOIN {db}.{grsi} AS g ON p.mit_number = g.grsi
WHERE b.run_id = {int(run_id)}
ORDER BY b.row_no ASC, p.verification_date DESC
""".strip()


def parse_match_response(payload: bytes) -> pa.Table:
    """Decode a ``FORMAT Parquet`` answer into a pyarrow table."""
    return pq.read_table(io.BytesIO(payload))


def run_match(
    client: ClickHouseClient,
    run_id: int,
    *,
    tables: MatchTables = MATCH_TABLES,
    progress: Callable[[str], None] | None = None,
) -> tuple[pa.Table, dict]:
    """Run the matching query for ``run_id`` and parse the parquet answer."""
    progress = progress or (lambda msg: logger.info("%s", msg))
    sql = match_sql(run_id, client.settings.db, tables)
    payload = client.query(sql, fmt="Parquet")
    table = parse_match_response(payload)
    matched_rows = 0
    if table.num_rows:
        matched_rows = len(
            pa.compute.unique(table.column("row_no")).drop_null().to_pylist()
        )
    report = {
        "run_id": int(run_id),
        "records": table.num_rows,
        "matched_rows": matched_rows,
    }
    progress(
        f"match run {run_id}: {report['records']:,} record(s), "
        f"{report['matched_rows']:,} billing row(s) with a hit"
    )
    return table, report


# -- result sheets (stage 3) ----------------------------------------------------------


def arshin_layout(extract: BillingExtract) -> ArshinLayout:
    """``INDEX/MATCH`` layout derived from the billing sheet's real columns.

    ``key_col`` points at the row-number column the formulas match on;
    ``kod_col``/``tip_col``/``model_col`` are set only when the export has
    the respective column (the optional fields may be absent).
    """

    def letter(name: str) -> str | None:
        index = extract.columns.get(name)
        return get_column_letter(index + 1) if index is not None else None

    return ArshinLayout(
        billing_sheet=extract.sheet,
        key_col=letter("row_no") or "A",
        kod_col=letter("kod_object"),
        tip_col=letter("tip"),
        model_col=letter("model"),
    )


def dogovor_map(extract: BillingExtract) -> dict[int, str]:
    """row_no -> «Номер договора» for «Аршин»; rows without one are skipped."""
    return {row.row_no: row.dogovor for row in extract.rows if row.dogovor}


def write_result_sheets(
    in_file: Path | str,
    out_file: Path | str,
    extract: BillingExtract,
    matches: object,
) -> dict:
    """Write the «Аршин» and «Финал» sheets into a copy of the billing workbook."""
    arshin_records = build_arshin_rows(
        matches, layout=arshin_layout(extract), dogovor=dogovor_map(extract)
    )
    final_records = build_final_rows(extract.rows, matches)
    return write_sheets(
        in_file,
        out_file,
        [
            SheetSpec(SHEET_NAME, arshin_records),
            SheetSpec(FINAL_SHEET, final_records, FINAL_HEADERS, FINAL_WIDTHS),
        ],
    )


# -- CLI -----------------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match match`` (mounted by ``cli.py``)."""
    parser.add_argument(
        "--in", dest="in_file", metavar="BILLING.xlsx", help="billing XLSX to match"
    )
    parser.add_argument(
        "--sheet", metavar="NAME", help="billing sheet name (default: first sheet)"
    )
    parser.add_argument(
        "--out",
        metavar="RESULT.xlsx",
        help="result workbook (default: <input>.result.xlsx)",
    )
    parser.add_argument(
        "--columns-map",
        metavar="MAP.json",
        help=(
            "JSON {logical: header} column names (defaults: the headers of "
            "data/sample.xlsx)"
        ),
    )
    parser.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="read the workbook and report without touching the database",
    )


def _emit(report: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=False))
        return
    for key, value in report.items():
        print(f"{key}: {value}")


def run(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Execute ``arshin-match match``; return the process exit code."""
    settings = settings or load_settings()
    if not getattr(args, "in_file", None):
        print("error: match requires --in BILLING.xlsx", file=sys.stderr)
        return 2
    in_file = Path(args.in_file)
    if not in_file.is_file():
        raise MatchError(f"billing file not found: {in_file}")
    columns = (
        load_columns_map(args.columns_map)
        if args.columns_map
        else dict(DEFAULT_COLUMNS)
    )
    extract = read_billing(in_file, sheet=args.sheet, columns=columns)
    out_file = Path(args.out) if args.out else in_file.with_suffix(".result.xlsx")
    report: dict = {
        "file": str(in_file),
        "sheet": extract.sheet,
        "rows": len(extract.rows),
        "skipped_empty_serial": extract.skipped_empty_serial,
        "out": str(out_file),
    }
    if args.dry_run:
        report["dry_run"] = True
        _emit(report, args.json)
        return 0
    if not extract.rows:
        raise MatchError(f"{in_file}: no billing rows with a serial number")

    client = ClickHouseClient(settings)
    if not client.has_table(BILLING_TABLE, settings.db):
        ensure_schema(client)  # self-heal a missing/partial schema
    run_id = new_run_id()
    report.update(upload_billing(client, extract.rows, run_id))
    table, match_report = run_match(client, run_id)
    report.update(match_report)
    if table.num_rows == 0:
        raise MatchError(
            f"{in_file}: no verification records matched any serial "
            "(is arshin.poverki loaded? run arshin-match update)"
        )
    report.update(write_result_sheets(in_file, out_file, extract, table))
    _emit(report, args.json)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point (``python -m arshin_match.match``)."""
    parser = argparse.ArgumentParser(
        prog="arshin-match match",
        description=(
            "Match a billing XLSX meter list against the verification database."
        ),
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    try:
        return run(args)
    except (MatchError, ValueError, XlsxWriteError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
