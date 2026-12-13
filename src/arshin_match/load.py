"""Load a typed parquet dataset into ClickHouse.

The dataset directory produced by :mod:`arshin_match.toparquet` holds
partitioned parquet parts plus a ``manifest.json``; the loader streams every
part into the database with ``INSERT ... FORMAT Parquet`` (network retries
live in :class:`~arshin_match.ch.ClickHouseClient`) and then verifies that the
table holds exactly ``manifest["rows"]`` rows — what was converted is what
was loaded.

``init/*.sql`` only runs on an empty container volume, so the loader applies
``db/init/01-schema.sql`` itself whenever the main table is missing; the DDL is
idempotent (``IF NOT EXISTS``) and is re-applied on every load to self-heal a
partially created schema (e.g. a missing ``poverki_new``).

``--reset`` (the monthly full rebuild) loads into the staging table
``poverki_new`` and then swaps it with ``poverki`` atomically via
``EXCHANGE TABLES``; the old snapshot stays in ``poverki_new`` as an implicit
rollback until the next load drops and recreates it.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections.abc import Callable
from pathlib import Path

from .ch import ClickHouseClient, _check_ident
from .config import DEFAULT_DB, Settings, load_settings
from .toparquet import DATASET_DIRNAME, MANIFEST_NAME, SCHEMA_VERSION

logger = logging.getLogger(__name__)

MAIN_TABLE = "poverki"
STAGING_TABLE = "poverki_new"

# db/init/01-schema.sql lives next to the repository, not inside the package;
# parents: load.py -> arshin_match -> src -> repo root.
DEFAULT_SCHEMA_FILE = (
    Path(__file__).resolve().parents[2] / "db" / "init" / "01-schema.sql"
)


class LoadError(RuntimeError):
    """The dataset could not be loaded or did not match its manifest."""


# -- dataset side --------------------------------------------------------------


def read_manifest(dataset_dir: Path) -> dict:
    """Read and validate ``dataset_dir/manifest.json``."""
    path = Path(dataset_dir) / MANIFEST_NAME
    if not path.is_file():
        raise LoadError(
            f"{dataset_dir}: {MANIFEST_NAME} not found (run to-parquet first)"
        )
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LoadError(f"{path}: unreadable manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise LoadError(f"{path}: manifest must be a JSON object")
    version = manifest.get("schema_version")
    if version != SCHEMA_VERSION:
        raise LoadError(
            f"{path}: schema_version {version!r}, this build expects {SCHEMA_VERSION}"
        )
    rows = manifest.get("rows")
    if not isinstance(rows, int) or rows < 0:
        raise LoadError(f"{path}: manifest has no valid 'rows' count")
    return manifest


def discover_parquet_files(dataset_dir: Path) -> list[Path]:
    """All parquet parts under ``dataset_dir``, in a stable order.

    ``rglob("*.parquet")`` deliberately matches only parquet files — result
    workbooks written next to a dataset must never be picked up.
    """
    return sorted(Path(dataset_dir).rglob("*.parquet"))


# -- schema side ---------------------------------------------------------------


def _split_statements(sql: str) -> list[str]:
    """Split a schema file into statements.

    ``--`` comment lines are dropped and statements end at ``;``, but only
    outside single-quoted literals — the ``COMMENT '…'`` strings contain both.
    """
    statements: list[str] = []
    buf: list[str] = []
    quote = False
    i, n = 0, len(sql)
    while i < n:
        char = sql[i]
        if quote:
            if char == "\\" and i + 1 < n:  # escaped character inside literal
                buf.append(sql[i : i + 2])
                i += 2
                continue
            if char == "'":
                quote = False
        elif char == "'":
            quote = True
        elif sql.startswith("--", i):
            while i < n and sql[i] != "\n":
                i += 1
            continue
        elif char == ";":
            statements.append("".join(buf).strip())
            buf.clear()
            i += 1
            continue
        buf.append(char)
        i += 1
    if tail := "".join(buf).strip():
        statements.append(tail)
    return statements


def schema_statements(
    database: str, schema_file: Path = DEFAULT_SCHEMA_FILE
) -> list[str]:
    """DDL statements of ``db/init/01-schema.sql`` for ``database``.

    The file is written for the default database name; when a different
    ``ARSHIN_DB`` is configured, the plain identifier is substituted (word
    boundaries keep names like ``arshin_new`` untouched).
    """
    sql = Path(schema_file).read_text(encoding="utf-8")
    if database != DEFAULT_DB:
        sql = re.sub(rf"\b{DEFAULT_DB}\b", database, sql)
    return _split_statements(sql)


def ensure_schema(
    client: ClickHouseClient, schema_file: Path = DEFAULT_SCHEMA_FILE
) -> None:
    """Apply the idempotent schema DDL to the client's database."""
    database = client.settings.db
    for statement in schema_statements(database, schema_file):
        client.query(statement)


def count_rows(client: ClickHouseClient, table: str) -> int:
    """``SELECT count()`` over ``database.table``."""
    database = _check_ident("database", client.settings.db)
    name = _check_ident("table", table)
    return int(client.query(f"SELECT count() FROM {database}.{name}").strip())


# -- loading ---------------------------------------------------------------------


def load_dataset(
    client: ClickHouseClient,
    dataset_dir: Path,
    *,
    table: str = MAIN_TABLE,
    reset: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Stream every parquet part of ``dataset_dir`` into ClickHouse.

    Without ``reset`` the parts are appended to ``table`` and the row count is
    verified to grow by exactly ``manifest["rows"]``.  With ``reset`` the parts
    go to the staging table ``poverki_new`` (dropped and recreated first, so an
    interrupted previous run cannot leave partial data) and are then swapped
    with ``poverki`` atomically; ``reset`` only makes sense for the main table.

    Returns a report dict: database, table, reset flag, file count, manifest
    rows, row counts before/after and whether the exchange happened.
    """
    if reset and table != MAIN_TABLE:
        raise LoadError(
            "--reset swaps poverki_new with poverki; it cannot target another table"
        )
    progress = progress or (lambda msg: logger.info("%s", msg))
    dataset_dir = Path(dataset_dir)
    manifest = read_manifest(dataset_dir)
    files = discover_parquet_files(dataset_dir)
    if not files:
        raise LoadError(f"{dataset_dir}: no parquet files found")

    database = client.settings.db
    ensure_schema(client)
    target = STAGING_TABLE if reset else table
    if not client.has_table(target, database):
        raise LoadError(f"target table {database}.{target} does not exist")

    if reset:
        # DROP + CREATE (not TRUNCATE): TRUNCATE needs a dedicated privilege
        # outside the CLI<->DB grant contract (AGENTS.md); DROP and CREATE
        # are granted, and CREATE ... AS clones the full DDL of the main
        # table (engine, ORDER BY, skip indexes, defaults).
        client.query(f"DROP TABLE {database}.{STAGING_TABLE}")
        client.query(
            f"CREATE TABLE {database}.{STAGING_TABLE} AS {database}.{MAIN_TABLE}"
        )
        rows_before = 0
    else:
        rows_before = count_rows(client, target)

    total = manifest["rows"]
    progress(f"{database}.{target}: {total:,} manifest row(s) in {len(files)} file(s)")
    for done, path in enumerate(files, start=1):
        with open(path, "rb") as fh:
            client.insert_parquet(target, fh)
        progress(f"  {done}/{len(files)} {path.name}")

    rows_after = count_rows(client, target)
    expected = total if reset else rows_before + total
    if rows_after != expected:
        raise LoadError(
            f"{database}.{target}: loaded {rows_after:,} row(s), "
            f"expected {expected:,} (before {rows_before:,} + manifest {total:,})"
        )

    exchanged = False
    if reset:
        client.query(
            f"EXCHANGE TABLES {database}.{MAIN_TABLE} AND {database}.{STAGING_TABLE}"
        )
        exchanged = True
        progress(f"{database}: exchanged {MAIN_TABLE} <-> {STAGING_TABLE}")

    return {
        "database": database,
        "table": table,
        "reset": reset,
        "files": len(files),
        "manifest_rows": total,
        "rows_before": rows_before,
        "rows_after": rows_after,
        "exchanged": exchanged,
    }


# -- CLI -------------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match load`` (mounted by ``cli.py``)."""
    parser.add_argument(
        "--dataset",
        metavar="DIR",
        help=f"parquet dataset directory (default: ARSHIN_DATA_DIR/{DATASET_DIRNAME})",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help=f"load into {STAGING_TABLE} and EXCHANGE TABLES with {MAIN_TABLE}",
    )
    parser.add_argument(
        "--table",
        metavar="NAME",
        default=MAIN_TABLE,
        help=f"target table (default: {MAIN_TABLE})",
    )
    parser.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )


def run(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Execute ``arshin-match load``; return the process exit code."""
    settings = settings or load_settings()
    dataset_dir = (
        Path(args.dataset) if args.dataset else settings.data_dir / DATASET_DIRNAME
    )
    if not dataset_dir.is_dir():
        raise LoadError(f"dataset directory not found: {dataset_dir}")
    client = ClickHouseClient(settings)
    report = load_dataset(client, dataset_dir, table=args.table, reset=args.reset)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"database: {report['database']}")
        print(f"table: {report['table']} (reset: {report['reset']})")
        print(f"files: {report['files']}")
        print(
            f"rows: {report['rows_before']:,} -> {report['rows_after']:,} "
            f"(manifest {report['manifest_rows']:,})"
        )
        if report["exchanged"]:
            print(f"exchanged: {MAIN_TABLE} <-> {STAGING_TABLE}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point (``python -m arshin_match.load``)."""
    parser = argparse.ArgumentParser(
        prog="arshin-match load",
        description="Load the parquet dataset into ClickHouse.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    try:
        return run(args)
    except (LoadError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
