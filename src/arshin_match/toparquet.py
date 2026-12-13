"""Convert the ФГИС «Аршин» snapshot zip into a partitioned parquet dataset.

The snapshot is a zip of zips: every monthly base snapshot embeds the
previous month's snapshot (stored uncompressed) plus that month's delta
archives, and the archives hold the CSV files — ``;``-separated UTF-8,
16 columns, no header.  Nested archives are read through a seekable view
into the parent file, so nothing is ever unpacked to disk.

Rows are typed at conversion time (SPEC §4.3): ``verification_date`` and
``valid_date`` become ``date32``, ``created``/``modified`` ``timestamp[ms]``,
everything else stays ``string`` so the load is a plain
``INSERT ... FORMAT Parquet``.  Dates outside the ClickHouse target range
(``0001-…``, ``1899-…`` garbage) become NULL.  Output is partitioned as
``verification_year=YYYY`` (garbage/empty dates go to
``verification_year=other``); part names carry the worker PID so processes
never overwrite each other.  A ``manifest.json`` records the row counts so
``load`` can verify it inserted exactly what was converted.

A finished dataset is not rebuilt when its manifest already describes the
snapshot (schema version, file name, byte size and — when recorded — the
md5 digest); ``force=True`` (``--force``) rebuilds regardless.

Runnable standalone (``python -m arshin_match.toparquet``); the CLI
subcommand ``arshin-match to-parquet`` mounts :func:`add_arguments` and
:func:`run`.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import logging
import multiprocessing
import os
import re
import shutil
import struct
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .config import Settings, load_settings

logger = logging.getLogger(__name__)

COLUMNS = [
    "vri_id",
    "org_title",
    "mit_number",
    "mit_title",
    "mit_notation",
    "mi_modification",
    "mi_number",
    "verification_date",
    "valid_date",
    "result_docnum",
    "applicability",
    "created",
    "modified",
    "link_id",
    "doc_id",
    "note",
]
DATE_COLUMNS = ("verification_date", "valid_date")
TIMESTAMP_COLUMNS = ("created", "modified")

# ClickHouse target ranges: Date is 1970..2149, DateTime64(3) is 1970..2262.
MIN_DATE = dt.date(1970, 1, 1)
MAX_DATE = dt.date(2149, 12, 31)
MIN_TS = dt.datetime(1970, 1, 1)
MAX_TS = dt.datetime(2262, 12, 31, 23, 59, 59, 999000)

FLUSH_ROWS = 250_000  # rows buffered per worker before a part is written
SCHEMA_VERSION = 1
DATASET_DIRNAME = "poverki_parquet"
MANIFEST_NAME = "manifest.json"
OTHER_PARTITION = "other"

_SNAPSHOT_DATE_RE = re.compile(r"poverki\.snapshot\.(\d{8})\.csv\.zip")


class ToParquetError(RuntimeError):
    """The snapshot could not be read or converted."""


def _parquet_type(name: str) -> pa.DataType:
    if name in DATE_COLUMNS:
        return pa.date32()
    if name in TIMESTAMP_COLUMNS:
        return pa.timestamp("ms")
    return pa.string()


PARQUET_SCHEMA = pa.schema([(c, _parquet_type(c)) for c in COLUMNS])


# -- typed value parsing ------------------------------------------------------


def _date_parts(value: str) -> dt.date | None:
    """Parse ``YYYY-MM-DD`` without range checks; ``None`` if malformed."""
    if len(value) != 10 or value[4] != "-" or value[7] != "-":
        return None
    if not (value[:4].isdigit() and value[5:7].isdigit() and value[8:10].isdigit()):
        return None
    try:
        return dt.date(int(value[:4]), int(value[5:7]), int(value[8:10]))
    except ValueError:  # e.g. month 13, day 32
        return None


def parse_date(value: str) -> dt.date | None:
    """``YYYY-MM-DD`` inside the ClickHouse ``Date`` range, else ``None``."""
    date = _date_parts(value)
    if date is None or date < MIN_DATE or date > MAX_DATE:
        return None
    return date


def parse_timestamp(value: str) -> dt.datetime | None:
    """``YYYY-MM-DD HH:MM:SS[.fff]`` inside the ``DateTime64(3)`` range.

    Anything malformed or out of range (the snapshot holds ``0001-…``
    garbage) becomes ``None``; a fractional part of 1–6 digits is
    truncated to milliseconds.
    """
    if len(value) < 19 or value[10] not in " T":
        return None
    date = _date_parts(value[:10])
    if date is None:
        return None
    time_part = value[11:19]
    if (
        len(time_part) != 8
        or time_part[2] != ":"
        or time_part[5] != ":"
        or not (
            time_part[:2].isdigit()
            and time_part[3:5].isdigit()
            and time_part[6:8].isdigit()
        )
    ):
        return None
    millis = 0
    rest = value[19:]
    if rest:
        frac = rest[1:]
        if rest[0] != "." or not (1 <= len(frac) <= 6) or not frac.isdigit():
            return None
        millis = int(frac[:3].ljust(3, "0"))
    try:
        stamp = dt.datetime(
            date.year,
            date.month,
            date.day,
            int(time_part[:2]),
            int(time_part[3:5]),
            int(time_part[6:8]),
            millis * 1000,
        )
    except ValueError:  # e.g. hour 25
        return None
    if stamp < MIN_TS or stamp > MAX_TS:
        return None
    return stamp


def _rows_to_table(rows: list[list[str]]) -> pa.Table:
    """Build one typed parquet table from raw CSV rows (all 16 columns)."""
    columns = list(zip(*rows, strict=True))
    arrays = []
    for index, name in enumerate(COLUMNS):
        values = columns[index]
        if name in DATE_COLUMNS:
            values = [parse_date(v) for v in values]
        elif name in TIMESTAMP_COLUMNS:
            values = [parse_timestamp(v) for v in values]
        arrays.append(pa.array(values, type=_parquet_type(name)))
    return pa.Table.from_arrays(arrays, schema=PARQUET_SCHEMA)


# -- streaming access to nested archives --------------------------------------


class _SubFile(io.RawIOBase):
    """Seekable read-only view of one byte range of a parent file."""

    def __init__(self, f: io.IOBase, start: int, length: int) -> None:
        self.f = f
        self.start = start
        self.length = length
        self.pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == os.SEEK_SET:
            self.pos = offset
        elif whence == os.SEEK_CUR:
            self.pos += offset
        else:
            self.pos = self.length + offset
        return self.pos

    def tell(self) -> int:
        return self.pos

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = self.length - self.pos
        n = min(n, self.length - self.pos)
        if n <= 0:
            return b""
        self.f.seek(self.start + self.pos)
        data = self.f.read(n)
        self.pos += len(data)
        return data

    def readinto(self, b: bytearray) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)


def _entry_bounds(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> tuple[int, int]:
    """(offset, compressed size) of a stored entry's data, read from its
    local header — this is what lets a nested archive open in place."""
    zf.fp.seek(info.header_offset)
    header = zf.fp.read(30)
    (signature,) = struct.unpack("<I", header[:4])
    if signature != 0x04034B50:
        raise ToParquetError(f"{info.filename}: bad local header")
    name_len, extra_len = struct.unpack("<HH", header[26:30])
    return info.header_offset + 30 + name_len + extra_len, info.compress_size


def _open_nested(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> zipfile.ZipFile:
    """Open a nested archive without extracting it.

    The exporter stores nested archives uncompressed, so they can be read
    through a view into the parent file; a compressed one is small enough
    to buffer in memory (the monthly deltas are a few MB).
    """
    if info.compress_type == zipfile.ZIP_STORED:
        start, size = _entry_bounds(zf, info)
        return zipfile.ZipFile(_SubFile(zf.fp, start, size))
    return zipfile.ZipFile(io.BytesIO(zf.read(info)))


# -- work enumeration ----------------------------------------------------------


@dataclass(frozen=True)
class Unit:
    """One unit of work: a CSV file or a small archive holding CSVs."""

    chain: tuple[str, ...]  # nested snapshot archives leading to the layer
    name: str  # entry name inside that layer
    size: int  # uncompressed size, used to balance the workers


def enumerate_units(snapshot: Path) -> list[Unit]:
    """Walk the zip-of-zips layers and list the CSV-bearing units.

    Entries named ``poverki.snapshot*`` are previous base snapshots: they
    are opened and walked recursively.  Everything else ending in ``.csv``
    or ``.zip`` (the deltas) is a unit.
    """
    root = zipfile.ZipFile(snapshot)
    units: list[Unit] = []
    try:

        def walk(zf: zipfile.ZipFile, chain: tuple[str, ...]) -> None:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                low = info.filename.lower()
                if low.endswith(".zip"):
                    if "poverki.snapshot" in low:
                        nested = _open_nested(zf, info)
                        try:
                            walk(nested, chain + (info.filename,))
                        finally:
                            nested.close()
                    else:
                        units.append(Unit(chain, info.filename, info.file_size))
                elif low.endswith(".csv"):
                    units.append(Unit(chain, info.filename, info.file_size))

        walk(root, ())
    finally:
        root.close()
    return units


def find_snapshot(data_dir: Path) -> Path:
    """Newest ``poverki.snapshot.*.csv.zip`` in ``data_dir``."""
    candidates = sorted(Path(data_dir).glob("poverki.snapshot.*.csv.zip"))
    if not candidates:
        raise ToParquetError(f"no poverki.snapshot.*.csv.zip in {data_dir}")
    return candidates[-1]


# -- per-worker conversion ------------------------------------------------------


class _PartWriter:
    """Buffers rows per partition year and writes typed parquet parts."""

    def __init__(self, out_dir: Path, start_seq: int = 0) -> None:
        self.out_dir = Path(out_dir)
        self.pid = os.getpid()
        # continues across units of one worker so parts never overwrite
        self.seq = start_seq
        self.rows = 0
        self.bad_rows = 0
        self.files = 0
        self.by_year: dict[str, int] = {}
        self._buf: dict[str, list[list[str]]] = {}
        self._pending = 0

    def add_row(self, row: list[str]) -> None:
        if len(row) != len(COLUMNS):
            self.bad_rows += 1
            return
        self.rows += 1
        year = partition_year(parse_date(row[COLUMNS.index("verification_date")]))
        self.by_year[year] = self.by_year.get(year, 0) + 1
        self._buf.setdefault(year, []).append(row)
        self._pending += 1
        if self._pending >= FLUSH_ROWS:
            self.flush()

    def flush(self) -> None:
        for year, rows in self._buf.items():
            part_dir = self.out_dir / f"verification_year={year}"
            part_dir.mkdir(parents=True, exist_ok=True)
            path = part_dir / f"part-{self.pid}-{self.seq:05d}.parquet"
            pq.write_table(
                _rows_to_table(rows), path, compression="snappy", use_dictionary=True
            )
            self.seq += 1
            self.files += 1
        self._buf.clear()
        self._pending = 0


def partition_year(verification_date: dt.date | None) -> str:
    """Partition key: the verification year, or ``other`` for garbage dates."""
    return str(verification_date.year) if verification_date else OTHER_PARTITION


def _stream_csv(opened: io.IOBase, writer: _PartWriter) -> None:
    text = io.TextIOWrapper(opened, encoding="utf-8", newline="")
    for row in csv.reader(text, delimiter=";"):
        writer.add_row(row)


def _consume_archive(data: bytes, writer: _PartWriter) -> None:
    """Process a small (delta) archive: CSVs directly or one zip layer down."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            low = info.filename.lower()
            if low.endswith(".csv"):
                _stream_csv(zf.open(info), writer)
            elif low.endswith(".zip"):
                _consume_archive(zf.read(info), writer)


_W: dict = {}  # per-worker state: root archive, layer cache, output dir


def _init_worker(snapshot: str, out_dir: str) -> None:
    _W["root"] = zipfile.ZipFile(snapshot)
    _W["chains"] = {(): _W["root"]}
    _W["out_dir"] = Path(out_dir)


def _get_layer(chain: tuple[str, ...]) -> zipfile.ZipFile:
    layers = _W["chains"]
    layer = layers.get(chain)
    if layer is None:
        layer = _W["root"]
        for name in chain:
            layer = _open_nested(layer, layer.getinfo(name))
        layers[chain] = layer
    return layer


def _process_unit(unit: Unit) -> dict:
    layer = _get_layer(unit.chain)
    writer = _PartWriter(_W["out_dir"], _W.get("seq", 0))
    if unit.name.lower().endswith(".csv"):
        _stream_csv(layer.open(unit.name), writer)
    else:
        _consume_archive(layer.read(unit.name), writer)
    writer.flush()
    _W["seq"] = writer.seq
    return {
        "rows": writer.rows,
        "bad_rows": writer.bad_rows,
        "by_year": writer.by_year,
        "files": writer.files,
    }


# -- orchestration ---------------------------------------------------------------


def _file_md5(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_manifest(out_dir: Path) -> dict | None:
    """Load ``out_dir/manifest.json``; ``None`` when absent or unreadable."""
    try:
        with open(Path(out_dir) / MANIFEST_NAME, encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def dataset_matches(
    snapshot: Path, out_dir: Path, source_md5: str | None = None
) -> dict | None:
    """Return the dataset manifest if ``out_dir`` already holds this snapshot.

    The dataset is up to date when the manifest records the same schema
    version, snapshot file name and byte size, its parts are still on disk,
    and any md5 digest — recorded in the manifest or advertised by the
    exporter (``source_md5``) — matches the file.  The digest is computed
    only when one of the two is known, so the common check is free.
    """
    snapshot = Path(snapshot)
    out_dir = Path(out_dir)
    manifest = read_manifest(out_dir)
    if manifest is None:
        return None
    if manifest.get("schema_version") != SCHEMA_VERSION:
        return None
    if manifest.get("snapshot") != snapshot.name:
        return None
    try:
        size = snapshot.stat().st_size
    except OSError:
        return None
    if manifest.get("source_bytes") != size:
        return None
    recorded = manifest.get("source_md5")
    if recorded or source_md5:
        digest = _file_md5(snapshot)
        if recorded and digest != str(recorded).lower():
            return None
        if source_md5 and digest != source_md5.lower():
            return None
    parts = list(out_dir.glob("verification_year=*/*.parquet"))
    if not parts or len(parts) != manifest.get("parquet_files"):
        return None
    return manifest


def _clean_dataset(out_dir: Path) -> None:
    """Remove the parts and manifest of a previous conversion, if any."""
    manifest = out_dir / MANIFEST_NAME
    manifest.unlink(missing_ok=True)
    for part_dir in out_dir.glob("verification_year=*"):
        if part_dir.is_dir():
            shutil.rmtree(part_dir)


def convert(
    snapshot: Path,
    out_dir: Path,
    workers: int = 1,
    progress: Callable[[str], None] | None = None,
    force: bool = False,
    source_md5: str | None = None,
) -> dict:
    """Convert ``snapshot`` into a partitioned parquet dataset in ``out_dir``.

    When the directory already holds a conversion of this exact snapshot
    (:func:`dataset_matches`) the files are left untouched and the existing
    manifest is returned; ``force=True`` rebuilds regardless.  Otherwise
    any previous dataset parts in ``out_dir`` are removed first, so the
    manifest always describes exactly what the directory holds.  Returns
    the manifest dict (also written to ``out_dir/manifest.json``);
    ``source_md5`` (the digest advertised by the exporter) is recorded in
    it when given, so later runs can verify the snapshot cheaply.
    """
    snapshot = Path(snapshot)
    out_dir = Path(out_dir)
    progress = progress or (lambda msg: logger.info("%s", msg))
    if not force:
        existing = dataset_matches(snapshot, out_dir, source_md5)
        if existing is not None:
            progress(
                f"{snapshot.name}: dataset up to date in {out_dir}, "
                "skipping (--force to rebuild)"
            )
            return existing
    _clean_dataset(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    units = enumerate_units(snapshot)
    if not units:
        raise ToParquetError(f"{snapshot}: no CSV files found in any layer")
    units.sort(key=lambda u: -u.size)
    progress(
        f"{snapshot.name}: {len(units)} unit(s), "
        f"{sum(u.size for u in units):,} uncompressed bytes"
    )

    totals: dict = {"rows": 0, "bad_rows": 0, "files": 0, "by_year": {}}

    def accumulate(stats: dict) -> None:
        totals["rows"] += stats["rows"]
        totals["bad_rows"] += stats["bad_rows"]
        totals["files"] += stats["files"]
        for year, count in stats["by_year"].items():
            totals["by_year"][year] = totals["by_year"].get(year, 0) + count

    if workers <= 1:
        _init_worker(str(snapshot), str(out_dir))
        for done, unit in enumerate(units, start=1):
            accumulate(_process_unit(unit))
            progress(f"units: {done}/{len(units)}, rows: {totals['rows']:,}")
    else:
        with multiprocessing.Pool(
            workers,
            initializer=_init_worker,
            initargs=(str(snapshot), str(out_dir)),
        ) as pool:
            try:
                for done, stats in enumerate(
                    pool.imap_unordered(_process_unit, units, chunksize=1), start=1
                ):
                    accumulate(stats)
                    progress(f"units: {done}/{len(units)}, rows: {totals['rows']:,}")
            except KeyboardInterrupt:
                pool.terminate()
                pool.join()
                raise

    match = _SNAPSHOT_DATE_RE.search(snapshot.name)
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "snapshot": snapshot.name,
        "snapshot_date": match.group(1) if match else None,
        "source_bytes": snapshot.stat().st_size,
        "units": len(units),
        "rows": totals["rows"],
        "bad_rows": totals["bad_rows"],
        "parquet_files": totals["files"],
        "by_year": dict(sorted(totals["by_year"].items())),
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
    }
    if source_md5:
        manifest["source_md5"] = source_md5.lower()
    with open(out_dir / MANIFEST_NAME, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    progress(
        f"done: {manifest['rows']:,} rows, "
        f"{manifest['parquet_files']} part(s), manifest written"
    )
    return manifest


# -- CLI --------------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match to-parquet`` (mounted by ``cli.py``)."""
    parser.add_argument(
        "--snapshot",
        metavar="FILE",
        help="snapshot zip to convert (default: newest in ARSHIN_DATA_DIR)",
    )
    parser.add_argument(
        "--out",
        metavar="DIR",
        help=f"output dataset directory (default: ARSHIN_DATA_DIR/{DATASET_DIRNAME})",
    )
    parser.add_argument(
        "--workers",
        type=int,
        metavar="N",
        help="conversion processes (default: ARSHIN_WORKERS)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="rebuild even if an existing dataset already matches the snapshot",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the conversion plan without writing anything",
    )
    parser.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )


def run(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Execute ``arshin-match to-parquet``; return the process exit code."""
    settings = settings or load_settings()
    snapshot = (
        Path(args.snapshot) if args.snapshot else find_snapshot(settings.data_dir)
    )
    if not snapshot.is_file():
        raise ToParquetError(f"snapshot not found: {snapshot}")
    out_dir = Path(args.out) if args.out else settings.data_dir / DATASET_DIRNAME
    workers = args.workers or settings.workers

    if args.dry_run:
        units = enumerate_units(snapshot)
        plan = {
            "snapshot": str(snapshot),
            "out": str(out_dir),
            "workers": workers,
            "units": len(units),
            "uncompressed_bytes": sum(u.size for u in units),
            "dataset_up_to_date": (not args.force)
            and dataset_matches(snapshot, out_dir) is not None,
        }
        if args.json:
            print(json.dumps(plan, ensure_ascii=False))
        else:
            print(f"snapshot: {snapshot}")
            print(f"out: {out_dir}")
            print(f"workers: {workers}")
            print(
                f"units: {plan['units']}, "
                f"uncompressed: {plan['uncompressed_bytes']:,} bytes"
            )
            if plan["dataset_up_to_date"]:
                print("dataset already matches the snapshot, would skip")
            print("nothing converted (--dry-run)")
        return 0

    manifest = convert(snapshot, out_dir, workers, force=args.force)
    if args.json:
        print(json.dumps(manifest, ensure_ascii=False))
    else:
        print(f"snapshot: {manifest['snapshot']}")
        print(f"out: {out_dir}")
        print(f"rows: {manifest['rows']:,}, bad rows: {manifest['bad_rows']}")
        print(f"parts: {manifest['parquet_files']}")
        years = " ".join(f"{y}={c:,}" for y, c in manifest["by_year"].items())
        print(f"by year: {years}")
        print(f"manifest: {out_dir / MANIFEST_NAME}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point (``python -m arshin_match.toparquet``)."""
    parser = argparse.ArgumentParser(
        prog="arshin-match to-parquet",
        description="Convert the FGIS Arshin snapshot to a parquet dataset.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    try:
        return run(args)
    except (ToParquetError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
