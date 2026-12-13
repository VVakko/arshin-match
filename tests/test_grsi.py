"""Tests for the ГРСИ registry export and load.

The fixture ``grsi-page.json.gz`` is a real first page of the registry API
(``pageSize=500``), gzipped.  Page walking runs against a fake session that
serves synthetic pages built from parsed fixture records.  The staging load
is unit-tested against a fake client (statement order, manifest check,
exchange) and end-to-end with the ``db`` marker on scratch tables
(``grsi_matchtest``/``grsi_new_matchtest`` — the DB user may only create
tables inside ``ARSHIN_DB``, so no scratch database).
"""

import argparse
import datetime as dt
import gzip
import io
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import requests

from arshin_match import grsi
from arshin_match.ch import ClickHouseClient
from arshin_match.config import load_settings
from arshin_match.grsi import (
    GrsiError,
    GrsiExporter,
    GrsiRecord,
    dedupe,
    load_registry,
    page_count,
    parse_page,
    read_manifest,
    run,
    write_dataset,
)
from arshin_match.load import DEFAULT_SCHEMA_FILE, ensure_schema, schema_statements

FIXTURE = Path(__file__).parent / "fixtures" / "grsi-page.json.gz"


@pytest.fixture
def fixture_page():
    return parse_page(gzip.open(FIXTURE, "rt", encoding="utf-8").read())


@pytest.fixture
def settings(tmp_path):
    return load_settings(
        environ={
            "ARSHIN_DATA_DIR": str(tmp_path),
            "ARSHIN_GRSI_URL": "https://fgis.test/api/registry/4/data",
        }
    )


# -- page parsing ---------------------------------------------------------------


def test_parse_page_fixture(fixture_page):
    assert fixture_page.total == 103519
    assert len(fixture_page.records) == 500
    first = fixture_page.records[0]
    assert first.grsi == "95699-25"
    assert first.title.startswith("Система автоматизированная")
    assert "Рос" in first.maker
    assert first.record_no == 197470
    assert all(r.grsi for r in fixture_page.records)
    # full schema (v2): scalar properties in their own columns
    assert first.status == "Действует"
    assert first.sys_status == "Опубликована"
    assert first.procedure == "Стандартная"
    assert first.pub_date == dt.date(2025, 6, 17)
    assert first.periodic in {"Да", "Нет"}
    assert first.party_check in {"Да", "Нет"}
    assert first.fs_id and first.alfresco_id
    # typed properties never leak into `extra`, the rest is kept by API name
    assert grsi.FIELD_MPI not in first.extra
    assert grsi.FIELD_TITLE not in first.extra
    assert "foei:DescriptionSI" in first.extra
    assert all(
        grsi.TYPED_FIELDS.isdisjoint(r.extra) and "" not in r.extra.values()
        for r in fixture_page.records
    )


def test_record_full_schema_and_extra():
    item = {
        "id": 1426100,
        "alfrescoId": "abc-def",
        "properties": [
            {"name": "foei:NumberSI", "value": "1-1"},
            {"name": "foei:StatusSI", "value": "Не действует"},
            {"name": "foei:date", "value": "17.06.2025"},
            {"name": "foei:YearSI", "value": "4"},
            {"name": "foei:DesignationSI", "value": ["Обозначение отсутствует"]},
            {"name": "foei:DescriptionSI", "value": "op.pdf"},
            {"name": "foei:NoteSI", "value": ""},
            {"name": None, "value": "без имени"},
        ],
    }
    record = grsi._record_from_item(item)
    assert record.status == "Не действует"
    assert record.pub_date == dt.date(2025, 6, 17)
    assert record.mpi_years == 4
    assert record.notation == ""  # «Обозначение отсутствует» -> empty
    assert record.fs_id == "1426100"
    assert record.alfresco_id == "abc-def"
    # empty values and nameless properties are dropped from `extra`
    assert record.extra == {"foei:DescriptionSI": "op.pdf"}


def test_parse_date_and_years_garbage_is_none():
    assert grsi._parse_pub_date("17.06.2025") == dt.date(2025, 6, 17)
    assert grsi._parse_pub_date("2025-06-17") is None
    assert grsi._parse_pub_date("") is None
    assert grsi._parse_years("4") == 4
    assert grsi._parse_years("четыре") is None
    assert grsi._parse_years("70000") is None  # outside UInt16


def test_parse_page_error_status_arrives_with_http_200():
    body = json.dumps({"status": 403, "message": "Forbidden, Request ID 42"})
    with pytest.raises(GrsiError, match="403.*Request ID 42"):
        parse_page(body)


def test_parse_page_rejects_non_json():
    with pytest.raises(GrsiError, match="no JSON"):
        parse_page("<html>antibot</html>")


def test_parse_page_rejects_non_object():
    with pytest.raises(GrsiError, match="no object"):
        parse_page("[1, 2, 3]")


def test_parse_page_skips_records_without_registry_number():
    body = json.dumps(
        {
            "status": 200,
            "result": {
                "totalCount": 2,
                "items": [
                    {"properties": [{"name": "foei:NameSI", "value": "без номера"}]},
                    {
                        "properties": [
                            {"name": "foei:NumberSI", "value": "1-1"},
                            {"name": "foei:number", "value": "not-a-number"},
                        ]
                    },
                ],
            },
        }
    )
    page = parse_page(body)
    assert page.total == 2
    assert [r.grsi for r in page.records] == ["1-1"]
    assert page.records[0].record_no == 0  # unparsable record number -> 0


def test_page_count():
    assert page_count(0) == 0
    assert page_count(1) == 1
    assert page_count(500) == 1
    assert page_count(501) == 2
    assert page_count(103519, 500) == 208


# -- deduplication ----------------------------------------------------------------


def test_dedupe_keeps_smallest_record_number():
    records = [
        GrsiRecord("2-2", "title b", "maker b", 50),
        GrsiRecord("1-1", "title a", "", 7),
        GrsiRecord("2-2", "title b first", "maker b first", 9),
        GrsiRecord("2-2", "title b best", "maker b best", 3),
    ]
    unique = dedupe(records)
    assert [r.grsi for r in unique] == ["1-1", "2-2"]
    assert unique[1].title == "title b best"  # record_no 3 wins
    assert dedupe([]) == []


# -- fake API session -------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text


class FakeApiSession:
    """Serves pre-baked pages keyed by pageNumber; records every call."""

    def __init__(self, pages: dict[int, str], fail_first=0):
        self.pages = pages
        self.fail_first = fail_first
        self.calls = []

    def get(self, url, params=None, **kwargs):
        self.calls.append({"url": url, "params": dict(params or {})})
        if len(self.calls) <= self.fail_first:
            raise requests.ConnectionError("connection reset")
        return FakeResponse(200, self.pages[(params or {})["pageNumber"]])


def make_page(total: int, records: list[GrsiRecord]) -> str:
    items = [
        {
            "properties": [
                {"name": "foei:NumberSI", "value": r.grsi},
                {"name": "foei:NameSI", "value": r.title},
                {"name": "foei:ManufacturerTotalSI", "value": r.maker},
                {"name": "foei:number", "value": str(r.record_no)},
            ]
        }
        for r in records
    ]
    return json.dumps(
        {"status": 200, "result": {"totalCount": total, "items": items}},
        ensure_ascii=False,
    )


def rec(grsi_no: str, record_no: int, title: str = "") -> GrsiRecord:
    return GrsiRecord(
        grsi_no, title or f"Счетчик {grsi_no}", f"maker {grsi_no}", record_no
    )


def make_exporter(settings, session, **kwargs):
    kwargs.setdefault("page_size", 2)
    kwargs.setdefault("retry_backoff", 0)
    kwargs.setdefault("page_pause", 0)
    return GrsiExporter(settings, session, **kwargs)


# -- exporter ---------------------------------------------------------------------


def test_fetch_page_retries_with_exponential_backoff(settings, monkeypatch):
    delays: list[float] = []
    monkeypatch.setattr(grsi.time, "sleep", delays.append)
    session = FakeApiSession({1: make_page(1, [rec("1-1", 1)])}, fail_first=2)
    page = make_exporter(settings, session, retry_backoff=1.0).fetch_page(1)
    assert [r.grsi for r in page.records] == ["1-1"]
    assert len(delays) == 2
    assert delays[0] >= 1.0 and delays[1] >= 2.0  # 1 s, then 2 s (+ jitter)


def test_fetch_page_gives_up_after_max_retries(settings):
    session = FakeApiSession({}, fail_first=99)
    with pytest.raises(GrsiError, match="failed after 6 attempts"):
        make_exporter(settings, session).fetch_page(3)


def test_fetch_page_rejects_error_status(settings):
    session = FakeApiSession({1: json.dumps({"status": 500, "message": "oops"})})
    with pytest.raises(GrsiError, match="failed after"):
        make_exporter(settings, session, max_retries=1).fetch_page(1)


def test_export_walks_pages_and_writes_dataset(settings, tmp_path):
    out = tmp_path / "grsi"
    pages = {
        1: make_page(5, [rec("100-00", 10), rec("101-00", 11)]),
        2: make_page(5, [rec("102-00", 12), rec("103-00", 13)]),
        3: make_page(5, [rec("104-00", 14), rec("102-00", 5)]),  # duplicate, wins
    }
    session = FakeApiSession(pages)
    manifest = make_exporter(settings, session).export(out)
    assert [c["params"]["pageNumber"] for c in session.calls] == [1, 2, 3]
    assert [c["params"]["pageSize"] for c in session.calls] == [2, 2, 2]
    assert manifest["registry_total"] == 5
    assert manifest["fetched"] == 6
    assert manifest["rows"] == 5

    table = pq.read_table(out / "grsi.parquet")
    assert table.column_names == [
        "grsi",
        "title",
        "maker",
        "status",
        "sys_status",
        "procedure",
        "pub_date",
        "mpi",
        "mpi_years",
        "periodic",
        "party_check",
        "notation",
        "record_id",
        "fs_id",
        "alfresco_id",
        "extra",
    ]
    rows = table.to_pylist()
    assert [r["grsi"] for r in rows] == [f"10{i}-00" for i in range(5)]
    assert rows[2]["title"] == "Счетчик 102-00"  # the winning duplicate row

    on_disk = read_manifest(out)
    assert on_disk == manifest


def test_export_raises_on_empty_registry(settings, tmp_path):
    session = FakeApiSession({1: make_page(0, [])})
    with pytest.raises(GrsiError, match="no records"):
        make_exporter(settings, session).export(tmp_path / "grsi")


def test_write_dataset_roundtrip(tmp_path):
    records = [rec("79430-20", 1, "Счетчик СЭТ")]
    manifest = write_dataset(records, tmp_path, registry_total=1, fetched=1)
    assert manifest["schema_version"] == grsi.SCHEMA_VERSION == 2
    assert manifest["rows"] == 1
    assert read_manifest(tmp_path)["registry_total"] == 1
    assert read_manifest(tmp_path / "missing") is None
    schema = pq.read_table(tmp_path / "grsi.parquet").schema
    assert str(schema.field("pub_date").type) == "date32[day]"
    assert str(schema.field("mpi_years").type) == "uint16"
    assert str(schema.field("record_id").type) == "uint64"
    assert schema.field("extra").type.equals(pa.map_(pa.string(), pa.string()))


# -- staging load (fake client) ------------------------------------------------------


class FakeDbClient:
    """Stands in for ClickHouseClient; records SQL and answers row counts."""

    def __init__(self, staging_rows: int, main_rows: int = 0):
        self.settings = load_settings(environ={"ARSHIN_CH_URL": "http://db.test:8123/"})
        self.staging_rows = staging_rows
        self.main_rows = main_rows
        self.queries: list[str] = []
        self.inserts: list[tuple[str, bytes]] = []

    def query(self, sql, fmt=None):
        self.queries.append(sql)
        if sql == "SELECT count() FROM arshin.grsi_new":
            return str(self.staging_rows).encode()
        if sql == "SELECT count() FROM arshin.grsi":
            return str(self.main_rows).encode()
        return b""

    def has_table(self, table, database=None):
        return True

    def insert_parquet(self, table, source):
        self.inserts.append((table, source.read()))


def test_schema_file_declares_grsi_new():
    statements = schema_statements("arshin", DEFAULT_SCHEMA_FILE)
    assert "CREATE TABLE IF NOT EXISTS arshin.grsi_new AS arshin.grsi" in statements


def test_load_registry_staging_then_exchange(tmp_path):
    out = tmp_path / "grsi"
    write_dataset([rec("1-1", 1), rec("2-2", 2)], out, registry_total=2, fetched=2)
    client = FakeDbClient(staging_rows=2, main_rows=99)
    report = load_registry(client, out / "grsi.parquet", 2, progress=lambda msg: None)
    assert report["rows_before"] == 99
    assert report["rows_loaded"] == 2
    assert report["manifest_rows"] == 2
    assert report["exchanged"] is True
    assert client.inserts[0][0] == "grsi_new"
    assert pq.read_table(io.BytesIO(client.inserts[0][1])).num_rows == 2
    drop = "DROP TABLE IF EXISTS arshin.grsi_new"
    exchange = "EXCHANGE TABLES arshin.grsi AND arshin.grsi_new"
    assert drop in client.queries and exchange in client.queries
    idx = client.queries.index(drop)
    # staging comes from the schema DDL (not `AS grsi`) — that is the migration
    create = client.queries[idx + 1]
    assert create.startswith("CREATE TABLE IF NOT EXISTS arshin.grsi_new")
    assert "Map(String, String)" in create
    assert client.queries.index(exchange) > idx


def test_staging_ddl_retargets_the_grsi_statement():
    ddl = grsi.staging_ddl("arshin", "grsi_new")
    assert ddl.startswith("CREATE TABLE IF NOT EXISTS arshin.grsi_new")
    assert "Map(String, String)" in ddl
    assert grsi.staging_ddl("mydb", "stage").startswith(
        "CREATE TABLE IF NOT EXISTS mydb.stage"
    )


def test_staging_ddl_requires_grsi_in_schema(tmp_path):
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE IF NOT EXISTS arshin.poverki (x UInt8);", "utf-8")
    with pytest.raises(GrsiError, match="does not define"):
        grsi.staging_ddl("arshin", "grsi_new", schema)


def test_load_registry_manifest_mismatch_blocks_exchange(tmp_path):
    out = tmp_path / "grsi"
    write_dataset([rec("1-1", 1)], out, registry_total=1, fetched=1)
    client = FakeDbClient(staging_rows=1)
    with pytest.raises(GrsiError, match="loaded 1 row\\(s\\), expected 2"):
        load_registry(client, out / "grsi.parquet", 2, progress=lambda msg: None)
    assert not any(q.startswith("EXCHANGE") for q in client.queries)


def test_load_registry_rejects_bad_manifest_rows(tmp_path):
    out = tmp_path / "grsi"
    write_dataset([rec("1-1", 1)], out, registry_total=1, fetched=1)
    client = FakeDbClient(staging_rows=1)
    with pytest.raises(GrsiError, match="no valid 'rows'"):
        load_registry(client, out / "grsi.parquet", None, progress=lambda msg: None)


def test_load_registry_requires_parquet_file(tmp_path):
    with pytest.raises(GrsiError, match="not found"):
        load_registry(
            FakeDbClient(0), tmp_path / "missing.parquet", 0, progress=lambda m: None
        )


# -- run() --------------------------------------------------------------------------


def make_args(**overrides):
    base = dict(out=None, skip_download=False, no_load=False, dry_run=False, json=False)
    base.update(overrides)
    return argparse.Namespace(**base)


class ExplodingSession:
    def get(self, *args, **kwargs):
        raise AssertionError("no network access allowed")


def test_run_dry_run_json_touches_no_network(settings, capsys):
    code = run(make_args(dry_run=True, json=True), settings, ExplodingSession())
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["url"] == "https://fgis.test/api/registry/4/data"
    assert plan["page_size"] == 500
    assert plan["out"] == str(settings.data_dir / "grsi")
    assert plan["load"] == "skipped (--dry-run)"


def test_run_dry_run_text(settings, capsys):
    code = run(make_args(dry_run=True), settings, ExplodingSession())
    assert code == 0
    out = capsys.readouterr().out
    assert "https://fgis.test/api/registry/4/data" in out
    assert "--dry-run" in out


def test_run_skip_download_requires_existing_dataset(settings):
    with pytest.raises(GrsiError, match="--skip-download"):
        run(make_args(skip_download=True), settings, ExplodingSession())


def test_run_skip_download_reuses_dataset(settings, tmp_path, capsys):
    out = tmp_path / "grsi"
    write_dataset([rec("1-1", 1), rec("2-2", 2)], out, registry_total=2, fetched=2)
    code = run(
        make_args(skip_download=True, no_load=True, json=True, out=str(out)),
        settings,
        ExplodingSession(),
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == 2
    assert report["load"] == "skipped (--no-load)"


def test_run_skip_download_rejects_old_schema(settings, tmp_path):
    out = tmp_path / "grsi"
    write_dataset([rec("1-1", 1)], out, registry_total=1, fetched=1)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    manifest["schema_version"] = 1  # a dataset built by the old 3-column code
    (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(GrsiError, match="schema version"):
        run(make_args(skip_download=True, no_load=True), settings, ExplodingSession())


def test_run_downloads_and_loads(settings, tmp_path, capsys):
    pages = {1: make_page(2, [rec("1-1", 1), rec("2-2", 2)])}
    client = FakeDbClient(staging_rows=2)
    code = run(make_args(json=True), settings, FakeApiSession(pages), client)
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == 2
    assert report["load"]["exchanged"] is True
    assert report["load"]["rows_loaded"] == 2
    assert (settings.data_dir / "grsi" / "grsi.parquet").is_file()


def test_run_no_load_never_builds_a_db_client(settings, monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("--no-load must not touch ClickHouse")

    monkeypatch.setattr(grsi, "ClickHouseClient", explode)
    pages = {1: make_page(2, [rec("1-1", 1), rec("2-2", 2)])}
    code = run(make_args(no_load=True), settings, FakeApiSession(pages))
    assert code == 0


# -- live ClickHouse (manual: make test-db) -------------------------------------------

SCRATCH_MAIN = "grsi_matchtest"
SCRATCH_STAGING = "grsi_new_matchtest"


@pytest.fixture
def db_client():
    """Client on the configured DB with scratch clones of grsi and grsi_new."""
    client = ClickHouseClient(load_settings())
    ensure_schema(client)
    db = client.settings.db
    for scratch in (SCRATCH_MAIN, SCRATCH_STAGING):
        client.query(f"DROP TABLE IF EXISTS {db}.{scratch}")
        client.query(f"CREATE TABLE {db}.{scratch} AS {db}.grsi")
    try:
        yield client
    finally:
        for scratch in (SCRATCH_MAIN, SCRATCH_STAGING):
            client.query(f"DROP TABLE IF EXISTS {db}.{scratch}")


def scratch_count(client, table):
    db = client.settings.db
    return int(client.query(f"SELECT count() FROM {db}.{table}").strip())


@pytest.mark.db
def test_load_registry_exchange_on_scratch_tables(db_client, tmp_path):
    out = tmp_path / "grsi"
    records = [rec("79430-20", 1, "Счетчик СЭТ"), rec("83258-21", 2)]
    write_dataset(records, out, registry_total=2, fetched=2)
    report = load_registry(
        db_client,
        out / "grsi.parquet",
        2,
        table=SCRATCH_MAIN,
        staging=SCRATCH_STAGING,
        progress=lambda msg: None,
    )
    assert report["rows_before"] == 0
    assert report["rows_loaded"] == 2
    db = db_client.settings.db
    rows = (
        db_client.query(
            f"SELECT grsi, title, maker FROM {db}.{SCRATCH_MAIN} ORDER BY grsi "
            "FORMAT TSV"
        )
        .decode()
        .splitlines()
    )
    assert rows == [
        "79430-20\tСчетчик СЭТ\tmaker 79430-20",
        "83258-21\tСчетчик 83258-21\tmaker 83258-21",
    ]
    # after the swap the staging table holds the old (empty) main content
    assert scratch_count(db_client, SCRATCH_STAGING) == 0


@pytest.mark.db
def test_load_registry_mismatch_keeps_main_untouched(db_client, tmp_path):
    db = db_client.settings.db
    db_client.query(
        f"INSERT INTO {db}.{SCRATCH_MAIN} (grsi, title, maker) "
        "VALUES ('1-1', 'старые данные', 'старый изготовитель')"
    )
    out = tmp_path / "grsi"
    write_dataset([rec("79430-20", 1)], out, registry_total=1, fetched=1)
    with pytest.raises(GrsiError, match="expected 99"):
        load_registry(
            db_client,
            out / "grsi.parquet",
            99,
            table=SCRATCH_MAIN,
            staging=SCRATCH_STAGING,
            progress=lambda msg: None,
        )
    assert scratch_count(db_client, SCRATCH_MAIN) == 1  # no exchange happened


@pytest.mark.db
def test_load_registry_migrates_old_schema(db_client, tmp_path):
    """A main table on the old 3-column schema gets the full schema via EXCHANGE.

    There is no ALTER in the grant contract, so the migration path is exactly
    the staging swap: staging is created from the schema DDL, loaded, and the
    exchange gives the main table the new structure together with the data.
    """
    db = db_client.settings.db
    db_client.query(f"DROP TABLE IF EXISTS {db}.{SCRATCH_MAIN}")
    db_client.query(
        f"CREATE TABLE {db}.{SCRATCH_MAIN} "
        "(grsi String, title String, maker String) ENGINE = MergeTree ORDER BY grsi"
    )
    db_client.query(
        f"INSERT INTO {db}.{SCRATCH_MAIN} VALUES ('1-1', 'старое', 'старый')"
    )
    out = tmp_path / "grsi"
    write_dataset([rec("79430-20", 1, "Счетчик СЭТ")], out, registry_total=1, fetched=1)
    report = load_registry(
        db_client,
        out / "grsi.parquet",
        1,
        table=SCRATCH_MAIN,
        staging=SCRATCH_STAGING,
        progress=lambda msg: None,
    )
    assert report["rows_before"] == 1
    assert report["rows_loaded"] == 1
    columns = db_client.query(
        "SELECT groupArray(name) FROM system.columns "
        f"WHERE database = '{db}' AND table = '{SCRATCH_MAIN}'"
    ).decode()
    assert "mpi_years" in columns and "extra" in columns
    assert scratch_count(db_client, SCRATCH_MAIN) == 1


# -- live check (manual: make test-internet) ----------------------------------------


@pytest.mark.internet
def test_first_page_live():
    """The first registry page over the RF proxy (needs ARSHIN_PROXY in .env)."""
    settings = load_settings()
    page = GrsiExporter(settings).fetch_page(1)
    assert page.total > 100_000
    assert len(page.records) > 1
    assert all(r.grsi for r in page.records)
