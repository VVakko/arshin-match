"""argparse front-end for the ``arshin-match`` console script.

Every command lives in its own module and exposes ``add_arguments(parser)``
and ``run(args, settings) -> int``; this file only mounts them onto
subparsers.  Modules that are not implemented yet are still advertised (the
README lists the full command set) and answer with a clear "not implemented
yet" until their module appears — mounting needs no change here.

``doctor`` is implemented here: it checks DB connectivity, the server
version, the presence of the schema and free disk space in the data
directory, and exits 0 (no failures) or 1.  Common flags: ``--json``
(machine-readable report, per command), ``--verbose`` (DEBUG logging on
stderr); ``--dry-run`` is defined by the commands that can plan without
acting.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

from . import __version__
from .ch import ClickHouseClient, ClickHouseError
from .config import ConfigError, Settings, load_settings

logger = logging.getLogger(__name__)

# Snapshot (~12 GB) plus parquet (~16 GB) must fit into ARSHIN_DATA_DIR.
MIN_FREE_BYTES = 30 * 1024**3

# Schema objects the CLI expects in ``ARSHIN_DB`` (db/init/01-schema.sql).
REQUIRED_TABLES = ("poverki", "grsi", "billing", "poverki_new")
HELPER_VIEWS = ("electro", "last_poverka")

# command name -> (module, help).  A missing module keeps a stub handler.
SUBCOMMANDS = (
    ("download", "arshin_match.download", "download the verification snapshot"),
    (
        "to-parquet",
        "arshin_match.toparquet",
        "convert the snapshot to a parquet dataset",
    ),
    ("load", "arshin_match.load", "load the parquet dataset into ClickHouse"),
    (
        "grsi",
        "arshin_match.grsi",
        "download the GRSI registry reference (grsi, title, maker)",
    ),
    ("match", "arshin_match.match", "match a billing XLSX against the database"),
    (
        "resolve",
        "arshin_match.resolve",
        "assign GRSI numbers using serial and billing-model evidence",
    ),
    (
        "update",
        "arshin_match.update",
        "download -> to-parquet -> load --reset -> doctor",
    ),
    ("stats", "arshin_match.stats", "row counts, partitions, years, size"),
    ("selftest", "arshin_match.selftest", "offline end-to-end check on fixtures"),
)


# -- doctor ----------------------------------------------------------------------


def _check(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def _fmt_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024.0 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TiB"  # unreachable, keeps mypy happy


def _data_dir_free(data_dir: Path) -> tuple[Path, int]:
    """Free bytes of the filesystem holding ``data_dir`` (walks up to an
    existing ancestor so a not-yet-created directory is still measurable)."""
    path = data_dir
    while not path.exists() and path.parent != path:
        path = path.parent
    return path, shutil.disk_usage(path).free


def doctor_checks(client: ClickHouseClient, settings: Settings) -> list[dict]:
    """Run all doctor checks and return them as ``{name, status, detail}``."""
    checks: list[dict] = []
    try:
        version = client.server_info()
    except ClickHouseError as exc:
        checks.append(_check("connectivity", "fail", str(exc)))
        return checks
    checks.append(_check("connectivity", "ok", f"{settings.ch_url} is reachable"))
    checks.append(_check("version", "ok", version))

    try:
        names = set(
            client.query(
                f"SELECT name FROM system.tables WHERE database = '{settings.db}'"
            )
            .decode()
            .split()
        )
    except ClickHouseError as exc:
        checks.append(_check("schema", "fail", str(exc)))
    else:
        missing = [t for t in REQUIRED_TABLES if t not in names]
        missing_views = [v for v in HELPER_VIEWS if v not in names]
        if not missing and not missing_views:
            checks.append(
                _check(
                    "schema",
                    "ok",
                    f"{settings.db}: {len(REQUIRED_TABLES)} table(s) and "
                    f"{len(HELPER_VIEWS)} view(s) present",
                )
            )
        elif "poverki" in missing:
            checks.append(
                _check(
                    "schema",
                    "warn",
                    f"{settings.db}: no schema yet (missing: "
                    f"{', '.join(missing + missing_views)}); "
                    "load applies db/init/01-schema.sql automatically",
                )
            )
        else:
            checks.append(
                _check(
                    "schema",
                    "warn",
                    f"{settings.db}: missing "
                    f"{', '.join(missing + missing_views)}; re-run load to "
                    "self-heal the schema",
                )
            )

    try:
        path, free = _data_dir_free(settings.data_dir)
    except OSError as exc:
        checks.append(_check("disk", "fail", f"{settings.data_dir}: {exc}"))
    else:
        status = "ok" if free >= MIN_FREE_BYTES else "warn"
        checks.append(
            _check(
                "disk",
                status,
                f"{_fmt_bytes(free)} free at {path} "
                f"(want >= {_fmt_bytes(MIN_FREE_BYTES)} for snapshot + parquet)",
            )
        )
    return checks


def run_doctor(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Execute ``arshin-match doctor``; exit 0 when nothing failed."""
    settings = settings or load_settings()
    checks = doctor_checks(ClickHouseClient(settings), settings)
    ok = all(check["status"] != "fail" for check in checks)
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}, ensure_ascii=False))
        return 0 if ok else 1
    width = max(len(check["name"]) for check in checks)
    for check in checks:
        print(f"{check['name']:<{width}}  {check['status']:<4}  {check['detail']}")
    if not ok:
        summary = "FAILURES, see above"
    elif any(check["status"] == "warn" for check in checks):
        summary = "warnings, see above"
    else:
        summary = "all checks passed"
    print(f"doctor: {summary}")
    return 0 if ok else 1


# -- parser assembly ---------------------------------------------------------------


def _import_optional(module_name: str):
    """Import ``module_name`` if it exists, else return ``None``."""
    try:
        if find_spec(module_name) is None:
            return None
    except ModuleNotFoundError:  # parent package missing
        return None
    return import_module(module_name)


def _stub_handler(name: str):
    def handler(args: argparse.Namespace, settings: Settings | None = None) -> int:
        print(f"error: command '{name}' is not implemented yet", file=sys.stderr)
        return 2

    return handler


def build_parser() -> argparse.ArgumentParser:
    """Full ``arshin-match`` parser with one subcommand per module."""
    parser = argparse.ArgumentParser(
        prog="arshin-match",
        description=(
            "Match billing meter serials against the FGIS Arshin "
            "verification database (ClickHouse)."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    doctor = subparsers.add_parser(
        "doctor", help="check DB connectivity, version, schema and disk space"
    )
    doctor.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )
    doctor.add_argument(
        "--verbose", action="store_true", help="DEBUG logging on stderr"
    )
    doctor.set_defaults(handler=run_doctor)

    for name, module_name, help_text in SUBCOMMANDS:
        sub = subparsers.add_parser(name, help=help_text)
        module = _import_optional(module_name)
        if module is not None:
            module.add_arguments(sub)
            sub.set_defaults(handler=module.run)
        else:
            sub.set_defaults(handler=_stub_handler(name))
        sub.add_argument(
            "--verbose", action="store_true", help="DEBUG logging on stderr"
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Console-script entry point (``arshin-match``)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help(sys.stderr)
        return 2
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        return handler(args, settings)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        if args.verbose:
            raise  # a traceback helps more than a one-line error
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
