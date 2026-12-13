"""Tests for the parquet -> ClickHouse loader.

Pure-python tests (manifest, file discovery, schema DDL) run everywhere; the
end-to-end tests carry the ``db`` marker and need a running ClickHouse
(``make test-db``).  They work in a scratch database (``arshin_loadtest``)
that is dropped after every test, so a production database is never touched.
"""

import datetime as dt
import json
from dataclasses import replace
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from arshin_match.ch import ClickHouseClient
from arshin_match.config import load_settings
from arshin_match.load import (
    LoadError,
    count_rows,
    discover_parquet_files,
    ensure_schema,
    load_dataset,
    read_manifest,
    schema_statements,
)
from arshin_match.toparquet import MANIFEST_NAME, PARQUET_SCHEMA, SCHEMA_VERSION

SCRATCH_DB = "arshin_loadtest"


# -- fixture dataset -------------------------------------------------------------


def make_row(serial: str, verification_date: dt.date | None) -> dict:
    """One full 16-column row with the given serial and verification date."""
    return {
        "vri_id": f"vri-{serial}",
        "org_title": "ФГУ «Ростест-Москва»",
        "mit_number": "79430-20",
        "mit_title": "Счетчики электрической энергии",
        "mit_notation": "Меркурий-231",
        "mi_modification": "АММ-01",
        "mi_number": serial,
        "verification_date": verification_date,
        "valid_date": verification_date + dt.timedelta(days=365)
        if verification_date
        else None,
        "result_docnum": "123/24",
        "applicability": "1",
        "created": dt.datetime(2024, 5, 1, 12, 0, 0),
        "modified": None,
        "link_id": "",
        "doc_id": "",
        "note": "",
    }


def write_dataset(
    out_dir: Path, parts: dict[str, list[dict]], *, rows: int | None = None
) -> Path:
    """Write a mini dataset: ``{partition: rows}`` parts + manifest.json."""
    total = rows if rows is not None else sum(len(r) for r in parts.values())
    for year, row_list in parts.items():
        part_dir = out_dir / f"verification_year={year}"
        part_dir.mkdir(parents=True, exist_ok=True)
        table = pa.Table.from_pylist(row_list, schema=PARQUET_SCHEMA)
        pq.write_table(table, part_dir / "part-1-0.parquet")
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_date": "20261201",
        "rows": total,
    }
    (out_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return out_dir


@pytest.fixture
def dataset(tmp_path):
    """5 rows: three dated 2024, two with a NULL (garbage) verification date."""
    return write_dataset(
        tmp_path / "poverki_parquet",
        {
            "2024": [
                make_row("1001", dt.date(2024, 5, 1)),
                make_row("1002", dt.date(2024, 6, 1)),
                make_row("1003", dt.date(2024, 7, 1)),
            ],
            "other": [make_row("1004", None), make_row("1005", None)],
        },
    )


# -- manifest and file discovery (no DB) ------------------------------------------


def test_read_manifest_ok(tmp_path):
    ds = write_dataset(tmp_path, {"2024": [make_row("1", dt.date(2024, 1, 1))]})
    assert read_manifest(ds)["rows"] == 1


def test_read_manifest_missing(tmp_path):
    with pytest.raises(LoadError, match="manifest"):
        read_manifest(tmp_path)


def test_read_manifest_bad_version(tmp_path):
    ds = write_dataset(tmp_path, {"2024": [make_row("1", dt.date(2024, 1, 1))]})
    manifest = json.loads((ds / MANIFEST_NAME).read_text())
    manifest["schema_version"] = SCHEMA_VERSION + 1
    (ds / MANIFEST_NAME).write_text(json.dumps(manifest))
    with pytest.raises(LoadError, match="schema_version"):
        read_manifest(ds)


def test_read_manifest_bad_rows(tmp_path):
    ds = write_dataset(
        tmp_path, {"2024": [make_row("1", dt.date(2024, 1, 1))]}, rows=-3
    )
    with pytest.raises(LoadError, match="rows"):
        read_manifest(ds)


def test_discover_parquet_files_skips_other_files(tmp_path):
    (tmp_path / "verification_year=2024").mkdir()
    (tmp_path / "verification_year=other").mkdir()
    for name in (
        "verification_year=2024/part-2-1.parquet",
        "verification_year=2024/part-1-0.parquet",
        "verification_year=other/part-1-0.parquet",
        "report.xlsx",
    ):
        (tmp_path / name).write_bytes(b"x")
    found = discover_parquet_files(tmp_path)
    assert [str(p.relative_to(tmp_path)) for p in found] == [
        "verification_year=2024/part-1-0.parquet",
        "verification_year=2024/part-2-1.parquet",
        "verification_year=other/part-1-0.parquet",
    ]


def test_reset_on_custom_table_is_rejected(dataset):
    # Raised before any client use, so no DB is needed.
    with pytest.raises(LoadError, match="reset"):
        load_dataset(None, dataset, table="other_table", reset=True)


# -- schema DDL (no DB) -------------------------------------------------------------


def test_schema_statements_default_database():
    statements = schema_statements("arshin")
    joined = "\n".join(statements)
    assert "CREATE DATABASE IF NOT EXISTS arshin" in joined
    for table in ("poverki", "grsi", "billing", "poverki_new"):
        assert f"CREATE TABLE IF NOT EXISTS arshin.{table}" in joined
    assert "--" not in joined  # comment lines are stripped
    # COMMENT literals keep their semicolons: they must not split statements.
    assert (
        "COMMENT 'verification date; garbage dates (0001-, 1899-) are NULL'" in joined
    )


def test_schema_statements_renamed_database():
    joined = "\n".join(schema_statements("arshin_scratch"))
    assert "CREATE DATABASE IF NOT EXISTS arshin_scratch" in joined
    assert "arshin_scratch.poverki" in joined
    assert "arshin_scratch.poverki_new" in joined


# -- end-to-end against a running ClickHouse ---------------------------------------


@pytest.fixture
def client():
    """Client on a scratch database, dropped before and after every test."""
    settings = replace(load_settings(), db=SCRATCH_DB)
    client = ClickHouseClient(settings)
    client.query(f"DROP DATABASE IF EXISTS {SCRATCH_DB}")
    yield client
    client.query(f"DROP DATABASE IF EXISTS {SCRATCH_DB}")


@pytest.mark.db
def test_load_applies_schema_and_count_matches_manifest(client, dataset):
    report = load_dataset(client, dataset)
    assert report["manifest_rows"] == 5
    assert report["rows_after"] == 5
    assert report["exchanged"] is False
    for table in ("poverki", "poverki_new", "grsi", "billing"):
        assert client.has_table(table), table
    assert count_rows(client, "poverki") == 5
    # Garbage dates arrive as NULL and the typed values survive the round trip.
    nulls = client.query(
        f"SELECT count() FROM {SCRATCH_DB}.poverki WHERE verification_date IS NULL"
    ).strip()
    assert nulls == b"2"
    serials = (
        client.query(f"SELECT mi_number FROM {SCRATCH_DB}.poverki ORDER BY mi_number")
        .decode()
        .split()
    )
    assert serials == ["1001", "1002", "1003", "1004", "1005"]


@pytest.mark.db
def test_load_appends_on_second_run(client, dataset):
    load_dataset(client, dataset)
    report = load_dataset(client, dataset)
    assert report["rows_before"] == 5
    assert report["rows_after"] == 10
    assert count_rows(client, "poverki") == 10


@pytest.mark.db
def test_reset_exchanges_tables(client, dataset):
    load_dataset(client, dataset)  # poverki: 5 rows
    other = write_dataset(
        dataset.parent / "new_dataset",
        {"2025": [make_row("2001", dt.date(2025, 1, 1))]},
    )
    report = load_dataset(client, other, reset=True)
    assert report["exchanged"] is True
    assert report["rows_after"] == 1
    assert count_rows(client, "poverki") == 1  # new snapshot is live
    assert count_rows(client, "poverki_new") == 5  # old one kept for rollback
    serial = client.query(f"SELECT mi_number FROM {SCRATCH_DB}.poverki").strip()
    assert serial == b"2001"


@pytest.mark.db
def test_reset_recreates_partial_staging(client, dataset):
    # A previous interrupted run left partial data in the staging table.
    load_dataset(client, dataset, table="poverki_new")
    assert count_rows(client, "poverki_new") == 5
    report = load_dataset(client, dataset, reset=True)
    assert report["rows_after"] == 5  # not 10: staging was recreated first


@pytest.mark.db
def test_manifest_mismatch_is_detected(client, dataset):
    bad = write_dataset(
        dataset.parent / "bad",
        {"2024": [make_row("1001", dt.date(2024, 5, 1))]},
        rows=999,
    )
    with pytest.raises(LoadError, match="expected"):
        load_dataset(client, bad)


@pytest.mark.db
def test_load_into_missing_custom_table_fails(client, dataset):
    with pytest.raises(LoadError, match="does not exist"):
        load_dataset(client, dataset, table="no_such_table")


@pytest.mark.db
def test_ensure_schema_is_idempotent(client, dataset):
    ensure_schema(client)
    ensure_schema(client)  # second pass must not fail
    assert client.has_table("poverki")
