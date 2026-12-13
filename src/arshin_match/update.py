"""Monthly full-rebuild orchestrator: ``download → to-parquet → load --reset → doctor``.

The stages themselves live in their own modules; this file only chains them,
stops at the first failure and prints a per-stage report (``--json`` for a
machine-readable one).  ``--dry-run`` prints the stage plan without touching
the network or the database.  The module is mounted as ``arshin-match
update`` by ``cli.py`` and also runnable standalone
(``python -m arshin_match.update``).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from .ch import ClickHouseClient
from .cli import doctor_checks
from .config import Settings, load_settings
from .download import Downloader, select_files
from .load import MAIN_TABLE, STAGING_TABLE, load_dataset
from .toparquet import (
    DATASET_DIRNAME,
    MANIFEST_NAME,
    ToParquetError,
    convert,
    dataset_matches,
    find_snapshot,
)

logger = logging.getLogger(__name__)

# Stage order of the monthly rebuild (SPEC §5: one step with a report).
STAGE_NAMES = ("download", "to-parquet", "load", "doctor")


class UpdateError(RuntimeError):
    """A stage of the rebuild failed in a way the report should surface."""


def stage_plan(settings: Settings, date: str | None, dataset_dir: Path) -> list[dict]:
    """Describe the four stages without executing anything (``--dry-run``)."""
    try:
        snapshot_name = find_snapshot(settings.data_dir).name
    except ToParquetError:
        snapshot_name = "newest snapshot from the exporter"
    return [
        {
            "stage": "download",
            "status": "planned",
            "seconds": 0.0,
            "detail": (
                f"{settings.exporter_url} -> {settings.data_dir}, "
                + (f"snapshot not newer than {date}" if date else "newest snapshot")
            ),
        },
        {
            "stage": "to-parquet",
            "status": "planned",
            "seconds": 0.0,
            "detail": (
                f"{snapshot_name} -> {dataset_dir}, {settings.workers} worker(s)"
            ),
        },
        {
            "stage": "load",
            "status": "planned",
            "seconds": 0.0,
            "detail": (
                f"{dataset_dir} -> {settings.db}.{STAGING_TABLE}, "
                f"EXCHANGE TABLES with {settings.db}.{MAIN_TABLE}"
            ),
        },
        {
            "stage": "doctor",
            "status": "planned",
            "seconds": 0.0,
            "detail": "connectivity, version, schema, disk",
        },
    ]


def _run_stage(name: str, runner) -> dict:
    """Execute one stage, timing it; any exception becomes a failed report."""
    start = time.monotonic()
    try:
        detail = runner()
        status = "ok"
    except Exception as exc:
        detail = str(exc) or exc.__class__.__name__
        status = "fail"
        logger.debug("stage %s failed", name, exc_info=True)
    return {
        "stage": name,
        "status": status,
        "seconds": round(time.monotonic() - start, 1),
        "detail": detail,
    }


def execute(
    settings: Settings, date: str | None = None, force: bool = False
) -> tuple[bool, list[dict]]:
    """Run the four stages in order; return ``(ok, per-stage reports)``.

    The first failed stage aborts the pipeline; the remaining stages are
    reported as ``skipped``.  The download stage fetches the base snapshot
    (deltas are a manual ``arshin-match download --with-deltas`` concern:
    the parquet dataset is always rebuilt from the base snapshot alone).
    The to-parquet stage is a no-op when the existing dataset already
    matches the snapshot (``manifest.json``); ``force=True`` rebuilds it.
    """
    dataset_dir = settings.data_dir / DATASET_DIRNAME
    ctx: dict = {}

    def do_download() -> str:
        downloader = Downloader(settings)
        plan = select_files(downloader.list_files(), date)
        paths = [downloader.download(f, settings.data_dir) for f in plan]
        ctx["snapshot"] = paths[0]
        ctx["source_md5"] = plan[0].md5
        return f"{len(paths)} file(s), snapshot {ctx['snapshot'].name}"

    def do_convert() -> str:
        snapshot = ctx["snapshot"]
        source_md5 = ctx.get("source_md5")
        if not force:
            existing = dataset_matches(snapshot, dataset_dir, source_md5)
            if existing is not None:
                return (
                    f"dataset up to date, skipped: {existing['rows']:,} rows, "
                    f"{existing['parquet_files']} part(s), "
                    f"manifest {dataset_dir / MANIFEST_NAME}"
                )
        manifest = convert(
            snapshot, dataset_dir, settings.workers, source_md5=source_md5
        )
        return (
            f"{manifest['rows']:,} rows, {manifest['parquet_files']} part(s), "
            f"manifest {dataset_dir / MANIFEST_NAME}"
        )

    def do_load() -> str:
        client = ClickHouseClient(settings)
        ctx["client"] = client
        report = load_dataset(client, dataset_dir, reset=True)
        return (
            f"rows {report['rows_before']:,} -> {report['rows_after']:,}, "
            f"exchanged: {report['exchanged']}"
        )

    def do_doctor() -> str:
        checks = doctor_checks(ctx["client"], settings)
        failed = [c for c in checks if c["status"] == "fail"]
        if failed:
            reasons = "; ".join(f"{c['name']}: {c['detail']}" for c in failed)
            raise UpdateError(f"doctor reported failures — {reasons}")
        return ", ".join(f"{c['name']}: {c['status']}" for c in checks)

    reports: list[dict] = []
    ok = True
    runners = (do_download, do_convert, do_load, do_doctor)
    for name, runner in zip(STAGE_NAMES, runners, strict=True):
        if not ok:
            reports.append(
                {
                    "stage": name,
                    "status": "skipped",
                    "seconds": 0.0,
                    "detail": "previous stage failed",
                }
            )
            continue
        report = _run_stage(name, runner)
        reports.append(report)
        ok = report["status"] == "ok"
    return ok, reports


# -- CLI ---------------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match update`` (mounted by ``cli.py``)."""
    parser.add_argument(
        "--date",
        metavar="YYYYMMDD",
        help="download the newest snapshot not newer than this date (default: newest)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="rebuild the parquet dataset even if it already matches the snapshot",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the stage plan without executing anything",
    )
    parser.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )


def run(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Execute ``arshin-match update``; return the process exit code."""
    settings = settings or load_settings()
    if args.dry_run:
        plan = stage_plan(settings, args.date, settings.data_dir / DATASET_DIRNAME)
        if args.json:
            print(
                json.dumps(
                    {"dry_run": True, "ok": True, "stages": plan}, ensure_ascii=False
                )
            )
        else:
            for stage in plan:
                print(f"{stage['stage']:<10}  {stage['detail']}")
            print("update: plan only, nothing executed (--dry-run)")
        return 0

    ok, reports = execute(settings, args.date, force=args.force)
    if args.json:
        print(json.dumps({"ok": ok, "stages": reports}, ensure_ascii=False))
    else:
        for report in reports:
            print(
                f"{report['stage']:<10}  {report['status']:<7} "
                f"{report['seconds']:>7.1f}s  {report['detail']}"
            )
        print("update: " + ("all stages completed" if ok else "FAILED, see above"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point (``python -m arshin_match.update``)."""
    parser = argparse.ArgumentParser(
        prog="arshin-match update",
        description="Rebuild the database: download -> to-parquet -> load --reset "
        "-> doctor.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
