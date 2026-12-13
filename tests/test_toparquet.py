"""Tests for the snapshot -> parquet conversion (fixture: mini-snapshot.zip).

The fixture mirrors the real exporter layout: stored nested base snapshots
plus delta archives holding ``;``-separated UTF-8 CSVs (16 columns, no
header).  It holds 25 well-formed rows and 1 malformed row; expected
partition split: 2020:4 2021:5 2022:3 2023:3 2024:4 2025:2 other:4.
"""

import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from arshin_match import toparquet

FIXTURE = Path(__file__).parent / "fixtures" / "mini-snapshot.zip"

EXPECTED_ROWS = 25
EXPECTED_BAD = 1
EXPECTED_BY_YEAR = {
    "2020": 4,
    "2021": 5,
    "2022": 3,
    "2023": 3,
    "2024": 4,
    "2025": 2,
    "other": 4,
}


def read_parts(out_dir: Path) -> pa.Table:
    """Concatenate every parquet part of the dataset into one table."""
    parts = sorted(out_dir.rglob("*.parquet"))
    assert parts, "no parquet parts written"
    return pa.concat_tables([pq.read_table(p) for p in parts])


# -- value parsing ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2024-05-06", dt.date(2024, 5, 6)),
        ("1970-01-01", dt.date(1970, 1, 1)),
        ("2149-12-31", dt.date(2149, 12, 31)),
        ("", None),  # empty
        ("0001-01-01", None),  # garbage below ClickHouse Date range
        ("1899-12-30", None),  # garbage below range
        ("2150-01-01", None),  # above range
        ("2024-13-01", None),  # month 13
        ("2024-02-30", None),  # day 30 in February
        ("2024/05/06", None),  # wrong separator
        ("2024-5-6", None),  # not zero padded
        ("garbage", None),
    ],
)
def test_parse_date(value, expected):
    assert toparquet.parse_date(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2024-01-02 03:04:05.123", dt.datetime(2024, 1, 2, 3, 4, 5, 123000)),
        ("2026-11-02 14:07:50.51", dt.datetime(2026, 11, 2, 14, 7, 50, 510000)),
        ("2024-01-02 03:04:05", dt.datetime(2024, 1, 2, 3, 4, 5)),
        ("2024-01-02T03:04:05.1", dt.datetime(2024, 1, 2, 3, 4, 5, 100000)),
        ("0001-01-01 00:00:00.000", None),  # garbage below DateTime64 range
        ("", None),
        ("2024-01-02", None),  # date only
        ("2024-01-02 25:00:00", None),  # hour 25
        ("2024-01-02 03:04:05.", None),  # dot without digits
        ("2024-01-02 03:04:05.1234567", None),  # too many fraction digits
    ],
)
def test_parse_timestamp(value, expected):
    assert toparquet.parse_timestamp(value) == expected


def test_partition_year():
    assert toparquet.partition_year(dt.date(2024, 3, 1)) == "2024"
    assert toparquet.partition_year(None) == "other"


# -- enumeration ------------------------------------------------------------------


def test_enumerate_units():
    units = toparquet.enumerate_units(FIXTURE)
    by_name = {Path(u.name).name: u for u in units}
    # old.csv sits two snapshot layers deep; delta1 one layer deep;
    # the delta archive itself is a unit at the top layer (its CSVs are
    # read by the worker, not enumerated).
    assert set(by_name) == {"old.csv", "delta1.csv", "poverki.delta.A--B.csv.zip"}
    assert by_name["old.csv"].chain[-1].endswith("poverki.snapshot.old.csv.zip")
    assert by_name["delta1.csv"].chain[-1].endswith("poverki.snapshot.mini.csv.zip")
    assert by_name["poverki.delta.A--B.csv.zip"].chain == ()


def test_find_snapshot(tmp_path):
    copy = tmp_path / "poverki.snapshot.20261201.csv.zip"
    copy.write_bytes(FIXTURE.read_bytes())
    assert toparquet.find_snapshot(tmp_path) == copy
    with pytest.raises(toparquet.ToParquetError):
        toparquet.find_snapshot(tmp_path / "empty")


# -- conversion --------------------------------------------------------------------


def test_convert_row_counts(tmp_path):
    """Input well-formed rows == output rows; manifest agrees."""
    out = tmp_path / "poverki_parquet"
    manifest = toparquet.convert(FIXTURE, out, workers=1)

    table = read_parts(out)
    assert len(table) == EXPECTED_ROWS
    assert manifest["rows"] == EXPECTED_ROWS
    assert manifest["bad_rows"] == EXPECTED_BAD
    assert manifest["by_year"] == EXPECTED_BY_YEAR
    assert sum(manifest["by_year"].values()) == EXPECTED_ROWS

    on_disk = {}
    for part_dir in out.glob("verification_year=*"):
        year = part_dir.name.removeprefix("verification_year=")
        count = sum(pq.read_metadata(p).num_rows for p in part_dir.glob("*.parquet"))
        on_disk[year] = count
    assert on_disk == EXPECTED_BY_YEAR


def test_convert_manifest_file(tmp_path):
    out = tmp_path / "ds"
    toparquet.convert(FIXTURE, out, workers=1)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == toparquet.SCHEMA_VERSION
    assert manifest["snapshot"] == FIXTURE.name
    assert manifest["snapshot_date"] is None  # fixture name has no YYYYMMDD
    assert manifest["units"] == 3
    assert manifest["parquet_files"] >= 1


def test_convert_schema_is_typed(tmp_path):
    out = tmp_path / "ds"
    toparquet.convert(FIXTURE, out, workers=1)
    schema = read_parts(out).schema
    assert schema.field("verification_date").type == pa.date32()
    assert schema.field("valid_date").type == pa.date32()
    assert schema.field("created").type == pa.timestamp("ms")
    assert schema.field("modified").type == pa.timestamp("ms")
    for name in ("vri_id", "org_title", "mi_number", "applicability"):
        assert schema.field(name).type == pa.string()


def test_convert_values_and_nulls(tmp_path):
    out = tmp_path / "ds"
    toparquet.convert(FIXTURE, out, workers=1)
    rows = {r["vri_id"]: r for r in read_parts(out).to_pylist()}
    assert len(rows) == EXPECTED_ROWS

    ok = rows["OLD0"]
    assert ok["verification_date"] == dt.date(2020, 1, 10)
    assert ok["created"] == dt.datetime(2024, 1, 2, 3, 4, 5, 123000)
    # the real snapshot stores ms with 1-3 digits
    assert ok["modified"] == dt.datetime(2026, 11, 2, 14, 7, 50, 510000)

    # garbage dates -> NULL and the "other" partition
    for garbage in ("G1", "G2", "G3"):
        assert rows[garbage]["verification_date"] is None
    assert (out / "verification_year=other").is_dir()
    assert rows["T1"]["created"] is None  # 0001-... timestamp -> NULL
    assert rows["T1"]["valid_date"] == dt.date(2030, 2, 1)
    assert rows["V1"]["valid_date"] is None  # empty valid_date stays NULL

    # quoted fields with ; and "" survive the CSV round trip
    assert rows["A240"]["org_title"] == 'АО "ННПО ""ИМЕНИ ФРУНЗ""; филиал"'
    # serials with spaces are kept verbatim (normalisation is a match-time rule)
    assert rows["A25a"]["mi_number"] == "01 052 136"


def test_convert_part_names_unique(tmp_path):
    out = tmp_path / "ds"
    toparquet.convert(FIXTURE, out, workers=1)
    names = [p.name for p in out.rglob("*.parquet")]
    assert len(names) == len(set(names))
    pattern = re.compile(rf"^part-{os.getpid()}-\d+\.parquet$")
    assert all(pattern.match(n) for n in names)


def test_convert_twice_leaves_no_stale_parts(tmp_path):
    out = tmp_path / "ds"
    toparquet.convert(FIXTURE, out, workers=1)
    first_parts = len(list(out.rglob("*.parquet")))
    manifest = toparquet.convert(FIXTURE, out, workers=1, force=True)
    # the previous parts are gone: the forced rebuild writes the same number
    # of parts and the manifest still describes exactly what is on disk
    assert len(list(out.rglob("*.parquet"))) == first_parts
    assert manifest["rows"] == EXPECTED_ROWS
    assert len(read_parts(out)) == EXPECTED_ROWS


def test_convert_with_workers(tmp_path):
    """Multiprocessing path: same totals, PID-unique part names."""
    out = tmp_path / "ds"
    manifest = toparquet.convert(FIXTURE, out, workers=2)
    assert manifest["rows"] == EXPECTED_ROWS
    assert manifest["bad_rows"] == EXPECTED_BAD
    assert manifest["by_year"] == EXPECTED_BY_YEAR
    assert len(read_parts(out)) == EXPECTED_ROWS


# -- up-to-date detection -----------------------------------------------------------


def fingerprints(out_dir: Path) -> dict:
    """``path -> mtime_ns`` of the manifest and every part: any rewrite shows."""
    files = [out_dir / "manifest.json", *sorted(out_dir.rglob("*.parquet"))]
    return {p.relative_to(out_dir): p.stat().st_mtime_ns for p in files}


def test_convert_second_run_skips_and_returns_manifest(tmp_path):
    """A ready dataset is not rebuilt: files untouched, manifest returned."""
    out = tmp_path / "ds"
    toparquet.convert(FIXTURE, out, workers=1)
    before = fingerprints(out)
    manifest = toparquet.convert(FIXTURE, out, workers=1)
    on_disk = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest == on_disk
    assert fingerprints(out) == before


def test_convert_force_rebuilds(tmp_path):
    out = tmp_path / "ds"
    toparquet.convert(FIXTURE, out, workers=1)
    before = fingerprints(out)
    manifest = toparquet.convert(FIXTURE, out, workers=1, force=True)
    assert fingerprints(out) != before
    assert manifest["rows"] == EXPECTED_ROWS
    assert len(read_parts(out)) == EXPECTED_ROWS


def test_convert_rebuilds_changed_snapshot(tmp_path):
    """A different snapshot file (name or size) triggers a rebuild."""
    out = tmp_path / "ds"
    snap_a = tmp_path / "poverki.snapshot.20261201.csv.zip"
    snap_b = tmp_path / "poverki.snapshot.20261202.csv.zip"
    snap_a.write_bytes(FIXTURE.read_bytes())
    toparquet.convert(snap_a, out, workers=1)

    snap_b.write_bytes(FIXTURE.read_bytes())
    manifest = toparquet.convert(snap_b, out, workers=1)
    assert manifest["snapshot"] == snap_b.name
    assert manifest["snapshot_date"] == "20261202"
    assert len(read_parts(out)) == EXPECTED_ROWS


def test_dataset_matches(tmp_path):
    out = tmp_path / "ds"
    manifest = toparquet.convert(FIXTURE, out, workers=1)
    assert toparquet.dataset_matches(FIXTURE, out) == manifest
    assert toparquet.dataset_matches(FIXTURE, tmp_path / "missing") is None
    assert toparquet.dataset_matches(tmp_path / "nope.zip", out) is None

    def rewrite(**changes):
        text = json.dumps({**manifest, **changes})
        (out / "manifest.json").write_text(text, encoding="utf-8")

    rewrite(snapshot="poverki.snapshot.other.csv.zip")
    assert toparquet.dataset_matches(FIXTURE, out) is None
    rewrite(source_bytes=manifest["source_bytes"] + 1)
    assert toparquet.dataset_matches(FIXTURE, out) is None
    rewrite(schema_version=manifest["schema_version"] + 1)
    assert toparquet.dataset_matches(FIXTURE, out) is None
    rewrite(parquet_files=manifest["parquet_files"] + 1)
    assert toparquet.dataset_matches(FIXTURE, out) is None  # parts missing


def test_dataset_matches_md5(tmp_path):
    """A recorded md5 is verified; a mismatch (or missing md5) rebuilds."""
    out = tmp_path / "ds"
    digest = hashlib.md5(FIXTURE.read_bytes()).hexdigest()
    manifest = toparquet.convert(FIXTURE, out, workers=1, source_md5=digest)
    assert manifest["source_md5"] == digest
    assert toparquet.dataset_matches(FIXTURE, out) is not None
    # the exporter advertises a different digest -> not this snapshot
    assert toparquet.dataset_matches(FIXTURE, out, source_md5="0" * 32) is None

    # a manifest recording a wrong digest describes a corrupt dataset
    tampered = {**manifest, "source_md5": "0" * 32}
    (out / "manifest.json").write_text(json.dumps(tampered), encoding="utf-8")
    assert toparquet.dataset_matches(FIXTURE, out) is None
    rebuilt = toparquet.convert(FIXTURE, out, workers=1)
    assert "source_md5" not in rebuilt  # rebuilt, not the tampered manifest
