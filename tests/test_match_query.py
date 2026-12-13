"""Tests for the matching query (``match`` stage 2).

The SQL-shape tests run everywhere and pin the calibrated rules (AGENTS.md
"Matching rules"): the electricity filter inside the ``poverki`` subquery,
the normalized-serial join, the LEFT JOIN to ``grsi`` and the result order.
The end-to-end tests carry the ``db`` marker and need a running ClickHouse
(``make test-db``).  The DB user may only create tables inside ``ARSHIN_DB``
(AGENTS.md grant contract), so the fixture tests work in scratch tables
(``*_matchtest``, dropped after every test) instead of a scratch database;
only the invariant test uses the production tables, and only with
reads plus ``arshin.billing`` inserts under its own ``run_id``.
"""

import csv
import datetime as dt
import io
from dataclasses import replace
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from arshin_match import match as m
from arshin_match.ch import ClickHouseClient
from arshin_match.config import load_settings
from arshin_match.load import ensure_schema
from arshin_match.rules import electricity_filter_sql, serial_norm_sql
from arshin_match.toparquet import PARQUET_SCHEMA

RUN_ID = 20261213
SAMPLE = Path(__file__).parents[1] / "data" / "sample.xlsx"

# Scratch clones of the three tables (CREATE ... AS is granted in ARSHIN_DB).
SCRATCH = m.MatchTables(
    billing="billing_matchtest",
    poverki="poverki_matchtest",
    grsi="grsi_matchtest",
)


# -- SQL shape (no DB) ---------------------------------------------------------------


def test_match_sql_filter_is_inside_the_poverki_subquery():
    sql = m.match_sql(42, "arshin")
    subquery = sql[sql.index("FROM arshin.poverki") :]
    subquery = subquery[: subquery.index(") AS p")]
    assert electricity_filter_sql() in subquery


def test_match_sql_join_and_order():
    sql = m.match_sql(42, "arshin")
    assert f"ON b.serial_norm = {serial_norm_sql('p.mi_number')}" in sql
    assert "LEFT JOIN arshin.grsi AS g ON p.mit_number = g.grsi" in sql
    assert "WHERE b.run_id = 42" in sql
    assert sql.endswith("ORDER BY b.row_no ASC, p.verification_date DESC")


def test_match_sql_quotes_the_database():
    assert "FROM my_db.billing AS b" in m.match_sql(1, "my_db")
    assert "FROM my_db.poverki" in m.match_sql(1, "my_db")


def test_match_sql_custom_tables():
    tables = m.MatchTables(billing="b1", poverki="p1", grsi="g1")
    sql = m.match_sql(1, "arshin", tables)
    assert "FROM arshin.b1 AS b" in sql
    assert "FROM arshin.p1" in sql
    assert "LEFT JOIN arshin.g1 AS g" in sql


def test_match_sql_rejects_bad_identifiers():
    with pytest.raises(ValueError):
        m.match_sql(1, "bad;DROP")
    with pytest.raises(ValueError):
        m.match_sql("1; DROP TABLE x", "arshin")


def test_match_sql_run_id_is_coerced_to_int():
    assert "b.run_id = 42" in m.match_sql("42", "arshin")


def test_parse_match_response_roundtrip():
    schema = pa.schema(
        [
            ("row_no", pa.uint32()),
            ("mit_title", pa.string()),
            ("verification_date", pa.date32()),
        ]
    )
    rows = [
        {
            "row_no": 1,
            "mit_title": "Счетчики электрической энергии",
            "verification_date": dt.date(2024, 5, 1),
        },
        {"row_no": 2, "mit_title": "", "verification_date": None},
    ]
    buf = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), buf)
    parsed = m.parse_match_response(buf.getvalue())
    assert parsed.to_pylist() == rows


class StubClient:
    """Stands in for ClickHouseClient; answers every query with one payload."""

    def __init__(self, payload=b""):
        self.settings = load_settings(environ={"ARSHIN_CH_URL": "http://db.test:8123/"})
        self.payload = payload
        self.calls = []

    def query(self, sql, fmt=None):
        self.calls.append((sql, fmt))
        return self.payload


def match_payload(row_nos):
    buf = io.BytesIO()
    pq.write_table(
        pa.table({"row_no": pa.array(row_nos, pa.uint32())}),
        buf,
    )
    return buf.getvalue()


def test_run_match_parses_report():
    client = StubClient(match_payload([1, 1, 2]))
    table, report = m.run_match(client, 7, progress=lambda msg: None)
    assert table.num_rows == 3
    assert report == {"run_id": 7, "records": 3, "matched_rows": 2}
    sql, fmt = client.calls[0]
    assert fmt == "Parquet"
    assert "b.run_id = 7" in sql


def test_run_match_empty_answer():
    client = StubClient(match_payload([]))
    table, report = m.run_match(client, 7, progress=lambda msg: None)
    assert table.num_rows == 0
    assert report["records"] == 0 and report["matched_rows"] == 0


# -- fixture data (db) ---------------------------------------------------------------


def poverki_row(
    serial: str,
    title: str,
    mit_number: str = "79430-20",
    vdate: dt.date | None = None,
    valid: dt.date | None = None,
) -> dict:
    """One full 16-column verification row for the scratch table."""
    return {
        "vri_id": f"vri-{serial}-{mit_number}-{vdate}",
        "org_title": "ФГУ «Ростест-Москва»",
        "mit_number": mit_number,
        "mit_title": title,
        "mit_notation": "Меркурий-231",
        "mi_modification": "АММ-01",
        "mi_number": serial,
        "verification_date": vdate,
        "valid_date": valid,
        "result_docnum": "123/24",
        "applicability": "1",
        "created": dt.datetime(2024, 5, 1, 12, 0, 0),
        "modified": None,
        "link_id": "",
        "doc_id": "",
        "note": "",
    }


# The snapshot of the expected answer: (row_no, serial_norm, mit_number,
# verification_date) in the exact order the query must return.
EXPECTED_HITS = [
    (1, "1001", "79430-20", dt.date(2025, 1, 10)),
    (1, "1001", "79430-20", dt.date(2024, 5, 1)),
    (3, "1003", "83258-21", dt.date(2023, 3, 3)),
    (4, "1004", "63524-16", dt.date(2022, 2, 2)),
]

POVERKI_FIXTURE = [
    # row 1: two electricity verifications (both must hit, freshest first)
    poverki_row("1001", "Счетчики электрической энергии", vdate=dt.date(2024, 5, 1)),
    poverki_row("1001", "Счетчики электрической энергии", vdate=dt.date(2025, 1, 10)),
    # row 2: a heat meter — the ЭНЕРГ branch must reject it via ТЕПЛ
    poverki_row(
        "1002",
        "Счетчики тепловой энергии теплосчетчиков",
        mit_number="12345-67",
        vdate=dt.date(2024, 1, 1),
    ),
    # row 3: old-style title, matches only the СЧЕТЧИК+СТАТИЧ/ФАЗ branches
    poverki_row(
        "1003",
        "Счетчики трехфазные статические",
        mit_number="83258-21",
        vdate=dt.date(2023, 3, 3),
    ),
    # row 4: serial with spaces and leading zeros on both sides of the join
    poverki_row(
        "00 1004",
        "Счетчики ватт-часов активной энергии",
        mit_number="63524-16",
        vdate=dt.date(2022, 2, 2),
    ),
]

BILLING_FIXTURE = [
    m.BillingRow(row_no=1, serial="1001", serial_norm="1001"),
    m.BillingRow(row_no=2, serial="1002", serial_norm="1002"),
    m.BillingRow(row_no=3, serial="001003", serial_norm="1003"),
    m.BillingRow(row_no=4, serial=" 00 1004 ", serial_norm="1004"),
    m.BillingRow(row_no=5, serial="9999", serial_norm="9999"),  # no record
]


@pytest.fixture
def client():
    """Client on the configured database; the tests only touch scratch tables."""
    return ClickHouseClient(load_settings())


@pytest.fixture
def populated(client):
    """Scratch table clones loaded with the fixture data and one billing run."""
    ensure_schema(client)  # idempotent; self-heals a missing schema
    db = client.settings.db
    for scratch, base in (
        (SCRATCH.poverki, "poverki"),
        (SCRATCH.grsi, "grsi"),
        (SCRATCH.billing, "billing"),
    ):
        client.query(f"DROP TABLE IF EXISTS {db}.{scratch}")
        client.query(f"CREATE TABLE {db}.{scratch} AS {db}.{base}")
    try:
        table = pa.Table.from_pylist(POVERKI_FIXTURE, schema=PARQUET_SCHEMA)
        buf = io.BytesIO()
        pq.write_table(table, buf)
        buf.seek(0)
        client.insert_parquet(SCRATCH.poverki, buf)
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows(
            [
                ["79430-20", "Счетчики электрической энергии Меркурий-231", "ИНКО"],
                ["99999-99", "Не используется в фикстуре", "Кто-то"],
            ]
        )
        client.insert_csv(SCRATCH.grsi, buf.getvalue().encode("utf-8"))
        client.insert_csv(SCRATCH.billing, m.billing_csv(BILLING_FIXTURE, RUN_ID))
        yield client
    finally:
        for scratch in (SCRATCH.poverki, SCRATCH.grsi, SCRATCH.billing):
            client.query(f"DROP TABLE IF EXISTS {db}.{scratch}")


# -- end-to-end against a running ClickHouse ------------------------------------------


@pytest.mark.db
def test_match_hits_snapshot(populated):
    table, report = m.run_match(
        populated, RUN_ID, tables=SCRATCH, progress=lambda msg: None
    )
    assert report["records"] == len(EXPECTED_HITS)
    assert report["matched_rows"] == 3  # billing rows 2 and 5 miss
    hits = [
        (r["row_no"], r["serial_norm"], r["mit_number"], r["verification_date"])
        for r in table.to_pylist()
    ]
    assert hits == EXPECTED_HITS


@pytest.mark.db
def test_match_left_join_grsi(populated):
    table, _ = m.run_match(populated, RUN_ID, tables=SCRATCH, progress=lambda msg: None)
    by_row = {r["row_no"]: r for r in table.to_pylist()}
    assert by_row[1]["maker"] == "ИНКО"
    assert by_row[1]["grsi_title"] == "Счетчики электрической энергии Меркурий-231"
    # registry numbers absent from grsi still produce a row, with empty maker
    assert by_row[3]["mit_number"] == "83258-21"
    assert by_row[3]["maker"] == ""


@pytest.mark.db
def test_match_other_run_id_is_isolated(populated):
    table, report = m.run_match(
        populated, RUN_ID + 1, tables=SCRATCH, progress=lambda msg: None
    )
    assert table.num_rows == 0
    assert report["matched_rows"] == 0


@pytest.mark.db
def test_sample_all_250_serials_found():
    """Invariant: every serial of data/sample.xlsx must hit.

    Runs against the production database (full 582M-row scan, minutes); the
    billing rows are written under their own ``run_id`` and never disturb
    other runs.  The long timeout covers the full-column pass.
    """
    settings = replace(load_settings(), http_timeout=1800)
    client = ClickHouseClient(settings)
    extract = m.read_billing(SAMPLE)
    assert len(extract.rows) == 250
    run_id = m.new_run_id()
    m.upload_billing(client, extract.rows, run_id, progress=lambda msg: None)
    _, report = m.run_match(client, run_id, progress=lambda msg: None)
    assert report["matched_rows"] == 250
    assert report["records"] >= 250
