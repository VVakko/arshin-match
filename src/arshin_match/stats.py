"""Database volume diagnostics: rows, partitions, years, size, top ГРСИ.

Read-only queries over the HTTP client (AGENTS.md contract): the row count
and the top registry numbers come from ``arshin.poverki``, the partition
breakdown and the on-disk size from ``system.parts`` (``bytes_on_disk`` is a
``system.parts`` column, not a table column).  Results are requested as
``FORMAT JSONCompact`` so parsing needs no delimiter guessing.  Mounted as
``arshin-match stats`` by ``cli.py`` and runnable standalone
(``python -m arshin_match.stats``).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from .ch import ClickHouseClient, _check_ident
from .config import Settings, load_settings
from .load import MAIN_TABLE

logger = logging.getLogger(__name__)

DEFAULT_TOP = 10


def _fmt_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024.0 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TiB"  # unreachable, keeps linters happy


def _query_json(client: ClickHouseClient, sql: str) -> list[dict]:
    """Run ``sql`` with ``FORMAT JSONCompact`` and return rows as dicts."""
    payload = json.loads(client.query(sql, fmt="JSONCompact").decode())
    names = [column["name"] for column in payload["meta"]]
    return [dict(zip(names, row, strict=True)) for row in payload["data"]]


def collect_stats(client: ClickHouseClient, *, top: int = DEFAULT_TOP) -> dict:
    """Collect the diagnostics report as a plain dict (``--json`` payload).

    ``by_year`` maps the partition key (the verification year, garbage dates
    under ``1970``) to its row count; ``partitions_detail`` keeps the active
    part count and bytes per partition; ``top_grsi`` lists the ``top`` most
    frequent ``mit_number`` values.
    """
    if top < 1:
        raise ValueError(f"top must be >= 1, got {top}")
    database = _check_ident("database", client.settings.db)
    table = _check_ident("table", MAIN_TABLE)
    qualified = f"{database}.{table}"

    rows = int(client.query(f"SELECT count() FROM {qualified}").strip())
    parts = _query_json(
        client,
        "SELECT partition, count() AS parts, sum(rows) AS rows, "
        "sum(bytes_on_disk) AS bytes FROM system.parts "
        f"WHERE database = '{database}' AND table = '{table}' AND active "
        "GROUP BY partition ORDER BY partition",
    )
    top_grsi = _query_json(
        client,
        f"SELECT mit_number, count() AS rows FROM {qualified} "
        f"GROUP BY mit_number ORDER BY rows DESC, mit_number LIMIT {top}",
    )
    return {
        "database": database,
        "table": table,
        "rows": rows,
        "partitions": len(parts),
        "parts": sum(int(part["parts"]) for part in parts),
        "bytes_on_disk": sum(int(part["bytes"]) for part in parts),
        "by_year": {str(part["partition"]): int(part["rows"]) for part in parts},
        "partitions_detail": [
            {
                "partition": str(part["partition"]),
                "parts": int(part["parts"]),
                "rows": int(part["rows"]),
                "bytes": int(part["bytes"]),
            }
            for part in parts
        ],
        "top_grsi": [
            {"mit_number": row["mit_number"], "rows": int(row["rows"])}
            for row in top_grsi
        ],
    }


# -- CLI ---------------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match stats`` (mounted by ``cli.py``)."""
    parser.add_argument(
        "--top",
        type=int,
        metavar="N",
        default=DEFAULT_TOP,
        help=f"how many top ГРСИ registry numbers to list (default: {DEFAULT_TOP})",
    )
    parser.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )


def run(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Execute ``arshin-match stats``; return the process exit code."""
    settings = settings or load_settings()
    report = collect_stats(ClickHouseClient(settings), top=args.top)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
        return 0
    print(f"table: {report['database']}.{report['table']}")
    print(f"rows: {report['rows']:,}")
    print(
        f"parts: {report['parts']} active in {report['partitions']} partition(s), "
        f"{_fmt_bytes(report['bytes_on_disk'])} on disk"
    )
    years = " ".join(f"{year}={count:,}" for year, count in report["by_year"].items())
    print(f"by year: {years}")
    print(f"top {len(report['top_grsi'])} registry numbers:")
    for entry in report["top_grsi"]:
        number = entry["mit_number"] or "(empty)"
        print(f"  {number:<16} {entry['rows']:>13,}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point (``python -m arshin_match.stats``)."""
    parser = argparse.ArgumentParser(
        prog="arshin-match stats",
        description="Report row counts, partitions, years, size and top registry "
        "numbers of the verification table.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
