"""Tests for the offline end-to-end self-test (``arshin-match selftest``).

The unit tests run everywhere and pin the fixture invariants: 10 000 rows,
a 100-PU billing list, and expected hits that agree with the calibrated
filter (AGENTS.md) — derived from the generated rows, never hand-copied.
The conversion test runs the real ``toparquet`` pipeline locally (no DB).
The end-to-end test carries the ``db`` marker and needs a running
ClickHouse (``make test-db``); it works in scratch tables (``*_selftest``,
the ``*_matchtest`` pattern — the DB user may only create tables inside
``ARSHIN_DB``) and the sample invariant part scans the production
``poverki`` (minutes on the full 582M-row table, skipped when empty).
"""

import datetime as dt
from dataclasses import replace
from pathlib import Path

import pytest

from arshin_match import selftest as st
from arshin_match.ch import ClickHouseClient
from arshin_match.config import load_settings
from arshin_match.rules import is_power_meter, normalize_serial
from arshin_match.toparquet import parse_date

REPO_ROOT = Path(__file__).parents[1]


@pytest.fixture(scope="module")
def fx():
    return st.build_fixture()


def test_fixture_row_count_and_shape(fx):
    assert len(fx.rows) == st.FIXTURE_ROWS
    assert all(len(row) == 16 for row in fx.rows)


def test_fixture_is_deterministic():
    assert st.build_fixture().rows == st.build_fixture().rows


def test_fixture_billing_size(fx):
    assert len(fx.billing) == st.FIXTURE_PUS
    assert [r.row_no for r in fx.billing] == list(range(1, st.FIXTURE_PUS + 1))
    assert all(r.serial_norm == normalize_serial(r.serial) for r in fx.billing)


def test_fixture_exercises_normalization(fx):
    variants = [r for r in fx.billing if r.serial != r.serial_norm]
    assert variants
    assert any(" " in r.serial for r in variants)
    assert any(r.serial.startswith("0") for r in variants)


def test_fixture_expected_counts(fx):
    assert fx.matched_rows == st.FIXTURE_MATCHED_ROWS
    assert fx.records == st.FIXTURE_RECORDS
    assert len(fx.hits) == st.FIXTURE_RECORDS


def test_expected_hits_exist_in_rows_and_pass_the_filter(fx):
    """Every expected hit is a real generated row whose title passes."""
    by_norm: dict[str, set[tuple[str, dt.date | None]]] = {}
    for row in fx.rows:
        by_norm.setdefault(normalize_serial(row[6]), set()).add(
            (row[2], parse_date(row[7]))
        )
    for _row_no, norm, mit, vdate in fx.hits:
        assert (mit, vdate) in by_norm[norm]
    titles = {}
    for row in fx.rows:
        titles.setdefault(normalize_serial(row[6]), set()).add(row[3])
    for norm in {h[1] for h in fx.hits}:
        assert any(is_power_meter(t) for t in titles[norm])


def test_non_matching_pus_are_absent_or_filtered(fx):
    """Billing rows without a hit reference absent or filtered-out serials."""
    titles: dict[str, set[str]] = {}
    for row in fx.rows:
        titles.setdefault(normalize_serial(row[6]), set()).add(row[3])
    hit_rows = {h[0] for h in fx.hits}
    checked_absent = checked_filtered = 0
    for pu in fx.billing:
        if pu.row_no in hit_rows:
            continue
        pu_titles = titles.get(pu.serial_norm)
        if pu_titles is None:
            checked_absent += 1
            continue
        assert not any(is_power_meter(t) for t in pu_titles)
        checked_filtered += 1
    assert (checked_absent, checked_filtered) == (st.ABSENT_COUNT, 15)


def test_expected_hits_are_ordered_row_no_then_date_desc(fx):
    keys = [(h[0], -(h[3] or dt.date.min).toordinal()) for h in fx.hits]
    assert keys == sorted(keys)


def test_write_snapshot_and_convert(tmp_path):
    """The generated zip goes through the real toparquet pipeline."""
    fx = st.build_fixture()
    snapshot = st.write_snapshot(tmp_path / "s.zip", fx.rows)
    manifest = st.convert(snapshot, tmp_path / "ds", workers=1, progress=lambda m: None)
    assert manifest["rows"] == st.FIXTURE_ROWS
    assert manifest["parquet_files"] >= 1
    assert manifest["bad_rows"] == 0
    assert (tmp_path / "ds" / "manifest.json").is_file()


def test_scratch_tables_are_plain_names():
    for name in (st.SCRATCH.billing, st.SCRATCH.poverki, st.SCRATCH.grsi):
        assert name.endswith("_selftest")


def test_default_paths_point_into_the_repo():
    assert st.DEFAULT_SAMPLE_FILE == REPO_ROOT / "data" / "sample.xlsx"
    assert st.DEFAULT_FIXTURE_DIR == REPO_ROOT / "tests" / "fixtures"


@pytest.mark.db
def test_selftest_end_to_end(tmp_path):
    """Full self-test against a running ClickHouse (scratch tables only)."""
    settings = replace(load_settings(), http_timeout=int(st.SAMPLE_MATCH_TIMEOUT))
    client = ClickHouseClient(settings)
    report = st.run_selftest(client, tmp_path, progress=lambda msg: None)
    statuses = {c["name"]: c["status"] for c in report["checks"]}
    assert statuses["fixture-pipeline"] == "ok"
    # ok on a loaded database, skip on an empty one — never fail silently.
    assert statuses["sample-invariant"] in ("ok", "skip")
    assert report["ok"]
    for scratch in (st.SCRATCH.poverki, st.SCRATCH.grsi, st.SCRATCH.billing):
        assert not client.has_table(scratch, client.settings.db)
