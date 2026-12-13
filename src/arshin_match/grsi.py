"""Download the ГРСИ registry (ФГИС «Аршин» registry №4) as a parquet dataset.

The registry reference feeds the «Наименование» and «Производитель» columns
of the result sheets (``arshin.grsi``) and keeps every useful scalar property
of the registry.  The source is the registry's own JSON API::

    GET {ARSHIN_GRSI_URL}?pageNumber=N&pageSize=500

The answer is JSON ``result.items[]``; every record carries ``properties[]``
with ``name``/``title``/``value``.  Properties with their own columns are the
registry number, title, maker, status, system status, procedure, publication
date, verification interval (text and years), periodic/batch verification
flags and type designation; every other non-empty property goes to the
``extra`` map keyed by the API property name (``foei:*``), so API changes
never silently lose data.  Errors arrive with HTTP 200: the real status is
the ``status`` field of the body.  The WAF throttles request bursts
(HTTP 403 + ``Request ID`` for minutes), so pages are read one at a time
with a pause between them and retries with exponential backoff.  The proxy
and the session cookie are the same as for the snapshot (``ARSHIN_PROXY``,
``ARSHIN_COOKIE``).

The artifact is ``<ARSHIN_DATA_DIR>/grsi/grsi.parquet`` (typed columns,
schema version 2) plus ``manifest.json`` (row count, schema version, date).
Duplicate registry numbers are collapsed deterministically: the record with
the smallest «Номер записи» wins.  Unless ``--no-load`` is given, the dataset
is loaded into ``arshin.grsi`` through the staging table ``grsi_new`` —
``DROP`` + ``CREATE`` from the DDL in ``db/init/01-schema.sql`` (retargeted
to the staging name, so a schema change migrates through the swap without
``ALTER``, which the grant contract does not include), ``INSERT ... FORMAT
Parquet``, a row-count check against the manifest and ``EXCHANGE TABLES``:
the same atomic pattern as ``load --reset``.

This module is importable and runnable standalone
(``python -m arshin_match.grsi``); the CLI subcommand ``arshin-match grsi``
mounts :func:`add_arguments` and :func:`run`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import random
import re
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import requests

from .ch import ClickHouseClient
from .config import Settings, load_settings
from .download import build_session
from .load import DEFAULT_SCHEMA_FILE, count_rows, ensure_schema, schema_statements

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 500
DEFAULT_MAX_RETRIES = 6
DEFAULT_RETRY_BACKOFF = 3.0  # seconds, doubled per attempt
DEFAULT_PAGE_PAUSE = 0.7  # seconds between pages (the WAF dislikes bursts)
DEFAULT_PAGE_TIMEOUT = 120.0  # seconds per page request
SCHEMA_VERSION = 2
OUT_SUBDIR = "grsi"
PARQUET_NAME = "grsi.parquet"
MANIFEST_NAME = "manifest.json"

# main and staging tables of the registry reference (db/init/01-schema.sql)
TABLE = "grsi"
STAGING_TABLE = "grsi_new"

# property names of the registry API (display titles in comments)
FIELD_GRSI = "foei:NumberSI"  # «Номер в госреестре»
FIELD_TITLE = "foei:NameSI"  # «Наименование СИ»
FIELD_MAKER = "foei:ManufacturerTotalSI"  # «Изготовитель»
FIELD_RECORD = "foei:number"  # «Номер записи»
FIELD_STATUS = "foei:StatusSI"  # «Статус»
FIELD_SYS_STATUS = "foei:status"  # «Системный статус»
FIELD_PROCEDURE = "foei:ProcedSI"  # «Процедура»
FIELD_PUB_DATE = "foei:date"  # «Дата опубликования» (dd.mm.yyyy)
FIELD_MPI = "foei:MPISI"  # «МПИ» (human readable, e.g. «1 год»)
FIELD_MPI_YEARS = "foei:YearSI"  # «Лет»
FIELD_PERIODIC = "foei:NextVerifSI"  # «Наличие периодической поверки»
FIELD_PARTY = "foei:PartVerifSI"  # «Допускается поверка партии»
FIELD_NOTATION = "foei:DesignationSI"  # «Обозначение типа СИ»

# properties with their own columns; everything else goes to `extra`
TYPED_FIELDS = frozenset(
    {
        FIELD_GRSI,
        FIELD_TITLE,
        FIELD_MAKER,
        FIELD_RECORD,
        FIELD_STATUS,
        FIELD_SYS_STATUS,
        FIELD_PROCEDURE,
        FIELD_PUB_DATE,
        FIELD_MPI,
        FIELD_MPI_YEARS,
        FIELD_PERIODIC,
        FIELD_PARTY,
        FIELD_NOTATION,
    }
)

# «Обозначение типа СИ» spells out its absence; an empty column reads better.
NOTATION_MISSING = "Обозначение отсутствует"


class GrsiError(RuntimeError):
    """The registry API could not be read or returned an error status."""


@dataclass(frozen=True)
class GrsiRecord:
    """One registry row plus the record number used for deduplication."""

    grsi: str
    title: str
    maker: str
    record_no: int
    status: str = ""
    sys_status: str = ""
    procedure: str = ""
    pub_date: dt.date | None = None
    mpi: str = ""
    mpi_years: int | None = None
    periodic: str = ""
    party_check: str = ""
    notation: str = ""
    fs_id: str = ""
    alfresco_id: str = ""
    extra: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Page:
    """One API page: the total registry size and its parsed records."""

    total: int
    records: list[GrsiRecord]


def _property_values(item: dict) -> dict[str, str]:
    """Map every property of a record to its stripped string value by name."""
    values: dict[str, str] = {}
    for prop in item.get("properties") or []:
        value = prop.get("value")
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value)
        values[str(prop.get("name"))] = "" if value is None else str(value).strip()
    return values


def _parse_pub_date(value: str) -> dt.date | None:
    """Parse «Дата опубликования» (``dd.mm.yyyy``); anything else is ``None``."""
    try:
        day, month, year = (int(part) for part in value.split("."))
        return dt.date(year, month, day)
    except (ValueError, AttributeError):
        return None


def _parse_years(value: str) -> int | None:
    """Parse «Лет» into an ``UInt16``-safe int; garbage becomes ``None``."""
    try:
        years = int(value)
    except (TypeError, ValueError):
        return None
    return years if 0 <= years <= 65535 else None


def _record_from_item(item: dict) -> GrsiRecord | None:
    """Build a record from one API item; ``None`` without a registry number."""
    values = _property_values(item)
    grsi = values.get(FIELD_GRSI, "")
    if not grsi:
        return None  # an entry without a registry number identifies nothing
    try:
        record_no = int(values.get(FIELD_RECORD) or 0)
    except ValueError:
        record_no = 0
    notation = values.get(FIELD_NOTATION, "")
    if notation == NOTATION_MISSING:
        notation = ""
    extra = {
        name: value
        for name, value in sorted(values.items())
        if value and name != "None" and name not in TYPED_FIELDS
    }
    return GrsiRecord(
        grsi=grsi,
        title=values.get(FIELD_TITLE, ""),
        maker=values.get(FIELD_MAKER, ""),
        record_no=record_no,
        status=values.get(FIELD_STATUS, ""),
        sys_status=values.get(FIELD_SYS_STATUS, ""),
        procedure=values.get(FIELD_PROCEDURE, ""),
        pub_date=_parse_pub_date(values.get(FIELD_PUB_DATE, "")),
        mpi=values.get(FIELD_MPI, ""),
        mpi_years=_parse_years(values.get(FIELD_MPI_YEARS, "")),
        periodic=values.get(FIELD_PERIODIC, ""),
        party_check=values.get(FIELD_PARTY, ""),
        notation=notation,
        fs_id=str(item.get("id") or ""),
        alfresco_id=str(item.get("alfrescoId") or ""),
        extra=extra,
    )


def parse_page(text: str) -> Page:
    """Parse one API page; the real status is in the JSON body, not the HTTP code."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise GrsiError(f"registry API returned no JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise GrsiError("registry API returned unexpected JSON (no object)")
    status = data.get("status")
    if status != 200:
        message = data.get("message") or "no message"
        raise GrsiError(f"registry API status {status}: {message}")
    result = data.get("result") or {}
    try:
        total = int(result.get("totalCount") or 0)
    except (TypeError, ValueError):
        total = 0
    records = [
        record
        for item in result.get("items") or []
        if (record := _record_from_item(item)) is not None
    ]
    return Page(total=total, records=records)


def page_count(total: int, page_size: int = DEFAULT_PAGE_SIZE) -> int:
    """Number of pages needed to walk ``total`` records at ``page_size``."""
    if total < 0:
        raise ValueError("total must be >= 0")
    if page_size < 1:
        raise ValueError("page_size must be >= 1")
    return -(-total // page_size)


def dedupe(records: Iterable[GrsiRecord]) -> list[GrsiRecord]:
    """One row per registry number: the smallest «Номер записи» wins.

    The output is sorted by registry number, so repeated runs over the same
    pages produce byte-identical datasets.
    """
    best: dict[str, GrsiRecord] = {}
    for record in records:
        current = best.get(record.grsi)
        if current is None or record.record_no < current.record_no:
            best[record.grsi] = record
    return sorted(best.values(), key=lambda r: r.grsi)


def read_manifest(out_dir: Path) -> dict | None:
    """Load ``out_dir/manifest.json``; ``None`` when absent or unreadable."""
    try:
        with open(Path(out_dir) / MANIFEST_NAME, encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def write_dataset(
    records: list[GrsiRecord], out_dir: Path, *, registry_total: int, fetched: int
) -> dict:
    """Write ``grsi.parquet`` (typed columns) and ``manifest.json``."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    table = pa.table(
        {
            "grsi": pa.array([r.grsi for r in records], pa.string()),
            "title": pa.array([r.title for r in records], pa.string()),
            "maker": pa.array([r.maker for r in records], pa.string()),
            "status": pa.array([r.status for r in records], pa.string()),
            "sys_status": pa.array([r.sys_status for r in records], pa.string()),
            "procedure": pa.array([r.procedure for r in records], pa.string()),
            "pub_date": pa.array([r.pub_date for r in records], pa.date32()),
            "mpi": pa.array([r.mpi for r in records], pa.string()),
            "mpi_years": pa.array([r.mpi_years for r in records], pa.uint16()),
            "periodic": pa.array([r.periodic for r in records], pa.string()),
            "party_check": pa.array([r.party_check for r in records], pa.string()),
            "notation": pa.array([r.notation for r in records], pa.string()),
            "record_id": pa.array([r.record_no for r in records], pa.uint64()),
            "fs_id": pa.array([r.fs_id for r in records], pa.string()),
            "alfresco_id": pa.array([r.alfresco_id for r in records], pa.string()),
            "extra": pa.array(
                [dict(r.extra) for r in records], pa.map_(pa.string(), pa.string())
            ),
        }
    )
    parquet_path = out_dir / PARQUET_NAME
    tmp = parquet_path.with_name(parquet_path.name + ".tmp")
    pq.write_table(table, tmp)
    tmp.rename(parquet_path)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "registry_total": registry_total,
        "fetched": fetched,
        "rows": len(records),
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    }
    with open(out_dir / MANIFEST_NAME, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return manifest


class GrsiExporter:
    """Page-by-page walker of the registry API with WAF-friendly pacing."""

    def __init__(
        self,
        settings: Settings,
        session: requests.Session | None = None,
        *,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff: float = DEFAULT_RETRY_BACKOFF,
        page_pause: float = DEFAULT_PAGE_PAUSE,
        timeout: float = DEFAULT_PAGE_TIMEOUT,
        progress=None,
    ) -> None:
        self.settings = settings
        self._session = session or build_session(settings)
        self.page_size = page_size
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.page_pause = page_pause
        self.timeout = timeout
        self.progress = progress or (lambda msg: logger.info("%s", msg))

    def fetch_page(self, page_number: int) -> Page:
        """Fetch one page with retries and exponential backoff."""
        params = {"pageNumber": page_number, "pageSize": self.page_size}
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                response = self._session.get(
                    self.settings.grsi_url, params=params, timeout=self.timeout
                )
                if response.status_code != 200:
                    raise GrsiError(f"HTTP {response.status_code}")
                return parse_page(response.text)
            except (requests.RequestException, GrsiError) as exc:
                last_exc = exc
                logger.warning(
                    "page %d attempt %d/%d failed: %s",
                    page_number,
                    attempt,
                    self.max_retries,
                    exc,
                )
                if attempt < self.max_retries:
                    # exponential backoff with a small jitter, the WAF
                    # punishes bursts for minutes (403 + Request ID)
                    delay = self.retry_backoff * 2 ** (attempt - 1)
                    time.sleep(delay * (1 + random.random() * 0.25))
        raise GrsiError(
            f"page {page_number} failed after {self.max_retries} attempts: {last_exc}"
        )

    def export(self, out_dir: Path) -> dict:
        """Walk every page, deduplicate and write the dataset; return manifest."""
        first = self.fetch_page(1)
        if first.total < 1 or not first.records:
            raise GrsiError("registry API returned no records")
        pages = page_count(first.total, self.page_size)
        self.progress(
            f"registry: {first.total:,} records, {pages} page(s) of {self.page_size}"
        )
        records = list(first.records)
        for page_number in range(2, pages + 1):
            time.sleep(self.page_pause)
            records.extend(self.fetch_page(page_number).records)
            self.progress(f"pages: {page_number}/{pages}, records: {len(records):,}")
        unique = dedupe(records)
        manifest = write_dataset(
            unique, out_dir, registry_total=first.total, fetched=len(records)
        )
        self.progress(
            f"done: {manifest['rows']:,} rows "
            f"({manifest['fetched'] - manifest['rows']} duplicate(s) dropped), "
            "manifest written"
        )
        return manifest


# -- loading -----------------------------------------------------------------------


def staging_ddl(
    database: str, staging: str, schema_file: Path = DEFAULT_SCHEMA_FILE
) -> str:
    """``CREATE`` for the staging table, taken from the ``grsi`` DDL of the schema.

    ``db/init/01-schema.sql`` stays the single source of truth for the registry
    schema; the statement is only retargeted to the staging name.  Building
    the staging from the DDL (instead of ``CREATE ... AS <main>``) is what
    lets a schema change migrate through ``EXCHANGE TABLES`` without ``ALTER``
    (not in the grant contract, AGENTS.md); EXCHANGE itself does not require
    identical structures (verified on ClickHouse 26.8).
    """
    pattern = re.compile(
        rf"^CREATE TABLE IF NOT EXISTS {re.escape(database)}\.grsi(?![\w])"
    )
    for statement in schema_statements(database, schema_file):
        if pattern.match(statement):
            return pattern.sub(
                f"CREATE TABLE IF NOT EXISTS {database}.{staging}", statement, count=1
            )
    raise GrsiError(f"the schema file does not define {database}.grsi")


def load_registry(
    client: ClickHouseClient,
    parquet_path: Path,
    expected_rows: int,
    *,
    table: str = TABLE,
    staging: str = STAGING_TABLE,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Atomically load ``grsi.parquet`` into ``database.grsi``.

    The parquet file goes into the staging table — dropped and recreated from
    the schema DDL (see :func:`staging_ddl`, so an interrupted run cannot
    leave partial data behind and a schema change migrates with the swap) —
    the row count is checked against the manifest, and only then
    ``EXCHANGE TABLES`` swaps staging and main; the old reference stays in
    staging as an implicit rollback until the next load.  ``TRUNCATE`` is
    deliberately not used: it needs a privilege outside the grant contract
    (AGENTS.md).  Returns a report dict.
    """
    if not isinstance(expected_rows, int) or expected_rows < 0:
        raise GrsiError("manifest has no valid 'rows' count")
    parquet_path = Path(parquet_path)
    if not parquet_path.is_file():
        raise GrsiError(
            f"{parquet_path} not found (run the command without --skip-download first)"
        )
    progress = progress or (lambda msg: logger.info("%s", msg))
    database = client.settings.db
    ensure_schema(client)  # idempotent; creates grsi_new on older databases
    if not client.has_table(table, database):
        raise GrsiError(
            f"{database}.{table} does not exist (apply db/init/01-schema.sql first)"
        )

    client.query(f"DROP TABLE IF EXISTS {database}.{staging}")
    client.query(staging_ddl(database, staging))
    progress(f"{database}.{staging}: inserting {parquet_path.name}")
    with open(parquet_path, "rb") as fh:
        client.insert_parquet(staging, fh)

    rows_loaded = count_rows(client, staging)
    if rows_loaded != expected_rows:
        raise GrsiError(
            f"{database}.{staging}: loaded {rows_loaded:,} row(s), "
            f"expected {expected_rows:,} (manifest) — main table untouched"
        )
    rows_before = count_rows(client, table)
    client.query(f"EXCHANGE TABLES {database}.{table} AND {database}.{staging}")
    progress(
        f"{database}: exchanged {table} <-> {staging} "
        f"({rows_before:,} -> {rows_loaded:,} row(s))"
    )
    return {
        "database": database,
        "table": table,
        "staging": staging,
        "manifest_rows": expected_rows,
        "rows_before": rows_before,
        "rows_loaded": rows_loaded,
        "exchanged": True,
    }


# -- CLI ---------------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match grsi`` (mounted by ``cli.py``)."""
    parser.add_argument(
        "--out",
        metavar="DIR",
        help=f"output directory (default: <ARSHIN_DATA_DIR>/{OUT_SUBDIR})",
    )
    parser.add_argument(
        "--skip-download",
        action="store_true",
        help="reuse the existing parquet dataset instead of calling the API",
    )
    parser.add_argument(
        "--no-load",
        action="store_true",
        help="do not load the dataset into ClickHouse",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the download plan without fetching anything",
    )
    parser.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )


def run(
    args: argparse.Namespace,
    settings: Settings | None = None,
    session: requests.Session | None = None,
    client: ClickHouseClient | None = None,
) -> int:
    """Execute ``arshin-match grsi``; return the process exit code."""
    settings = settings or load_settings()
    out_dir = (
        Path(args.out).expanduser() if args.out else settings.data_dir / OUT_SUBDIR
    )
    if args.dry_run:
        plan = {
            "url": settings.grsi_url,
            "page_size": DEFAULT_PAGE_SIZE,
            "pages": "ceil(totalCount / page_size), known after page 1",
            "out": str(out_dir),
            "artifacts": [PARQUET_NAME, MANIFEST_NAME],
            "load": "skipped (--dry-run)",
        }
        if args.json:
            print(json.dumps(plan, ensure_ascii=False))
        else:
            print(f"registry API: {plan['url']}")
            print(f"page size: {plan['page_size']} ({plan['pages']})")
            print(f"out dir: {out_dir}")
            print(f"artifacts: {', '.join(plan['artifacts'])}")
            print("load: skipped (--dry-run)")
            print("plan: nothing fetched (--dry-run)")
        return 0

    if args.skip_download:
        manifest = read_manifest(out_dir)
        if manifest is None or not (out_dir / PARQUET_NAME).is_file():
            raise GrsiError(
                f"--skip-download: no dataset in {out_dir} "
                "(run the command without --skip-download first)"
            )
        if manifest.get("schema_version") != SCHEMA_VERSION:
            raise GrsiError(
                f"--skip-download: dataset schema version "
                f"{manifest.get('schema_version')!r}, this build expects "
                f"{SCHEMA_VERSION} (run the command without --skip-download)"
            )
    else:
        manifest = GrsiExporter(settings, session).export(out_dir)

    load_report = None
    if not args.no_load:
        load_report = load_registry(
            client or ClickHouseClient(settings),
            out_dir / PARQUET_NAME,
            manifest.get("rows"),
        )
    if args.json:
        print(
            json.dumps(
                {
                    "out": str(out_dir),
                    "rows": manifest.get("rows"),
                    "manifest": manifest,
                    "load": load_report
                    if load_report is not None
                    else "skipped (--no-load)",
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"grsi: {manifest.get('rows', '?')} rows -> {out_dir / PARQUET_NAME}")
        if load_report is None:
            print("load: skipped (--no-load)")
        else:
            print(
                f"load: {load_report['rows_loaded']:,} row(s) -> "
                f"{load_report['database']}.{load_report['table']} "
                f"(exchanged via {load_report['staging']})"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point (``python -m arshin_match.grsi``)."""
    parser = argparse.ArgumentParser(
        prog="arshin-match grsi",
        description="Download the GRSI registry reference (FGIS Arshin registry 4).",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    try:
        return run(args)
    except (GrsiError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
