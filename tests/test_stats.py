"""Tests for the ``stats`` diagnostics: every ClickHouse query is mocked.

The fake client answers the three queries (row count, ``system.parts``
breakdown, top ГРСИ) with canned ``JSONCompact`` payloads, so the tests
verify parsing, aggregation and the CLI report without a database.
"""

import json

import pytest

from arshin_match import cli, stats
from arshin_match.ch import ClickHouseError
from arshin_match.config import load_settings

PARTS_ROWS = [
    ("1970", 2, 4169, 1_000_000),
    ("2024", 30, 93_874_129, 5_000_000_000),
    ("2025", 25, 92_861_895, 4_000_000_000),
]
TOP_ROWS = [
    ("79430-20", 12_345_678),
    ("63524-16", 7_654_321),
    ("", 1234),
]


def jsoncompact(columns: list[str], rows: list[list]) -> bytes:
    payload = {
        "meta": [{"name": name, "type": "UInt64"} for name in columns],
        "data": rows,
        "rows": len(rows),
    }
    return json.dumps(payload).encode()


class FakeClient:
    """Stands in for ClickHouseClient; records SQL, answers the stats queries."""

    def __init__(self, settings, *args, **kwargs):
        self.settings = settings
        self.queries: list[str] = []

    def query(self, sql, fmt=None):
        self.queries.append(sql)
        if sql.startswith("SELECT count() FROM arshin.poverki"):
            return b"186740193\n"
        if "system.parts" in sql:
            return jsoncompact(
                ["partition", "parts", "rows", "bytes"], [list(r) for r in PARTS_ROWS]
            )
        if "GROUP BY mit_number" in sql:
            return jsoncompact(["mit_number", "rows"], [list(r) for r in TOP_ROWS[:2]])
        raise AssertionError(f"unexpected query: {sql}")


@pytest.fixture
def settings():
    return load_settings(environ={"ARSHIN_CH_URL": "http://db.test:8123/"})


def use_fake(monkeypatch):
    monkeypatch.setattr(stats, "ClickHouseClient", FakeClient)


# -- collect_stats ------------------------------------------------------------------


def test_collect_stats_totals(settings):
    client = FakeClient(settings)
    report = stats.collect_stats(client)
    assert report["database"] == "arshin" and report["table"] == "poverki"
    assert report["rows"] == 186_740_193
    assert report["partitions"] == 3
    assert report["parts"] == 57
    assert report["bytes_on_disk"] == 9_001_000_000
    assert report["by_year"] == {
        "1970": 4169,
        "2024": 93_874_129,
        "2025": 92_861_895,
    }
    assert report["partitions_detail"][1] == {
        "partition": "2024",
        "parts": 30,
        "rows": 93_874_129,
        "bytes": 5_000_000_000,
    }


def test_collect_stats_queries_and_top(settings):
    client = FakeClient(settings)
    report = stats.collect_stats(client, top=2)
    assert len(client.queries) == 3
    assert "AND active" in client.queries[1]
    assert "bytes_on_disk" in client.queries[1]
    assert "LIMIT 2" in client.queries[2]
    assert report["top_grsi"] == [
        {"mit_number": "79430-20", "rows": 12_345_678},
        {"mit_number": "63524-16", "rows": 7_654_321},
    ]


def test_collect_stats_rejects_bad_top(settings):
    with pytest.raises(ValueError):
        stats.collect_stats(FakeClient(settings), top=0)


def test_collect_stats_propagates_server_errors(settings):
    class BrokenClient(FakeClient):
        def query(self, sql, fmt=None):
            raise ClickHouseError("missing grants")

    with pytest.raises(ClickHouseError, match="missing grants"):
        stats.collect_stats(BrokenClient(settings))


# -- CLI ------------------------------------------------------------------------------


def test_run_json(settings, monkeypatch, capsys):
    use_fake(monkeypatch)
    args = cli.build_parser().parse_args(["stats", "--json"])
    assert stats.run(args, settings) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == 186_740_193
    assert report["top_grsi"][0]["mit_number"] == "79430-20"


def test_run_text(settings, monkeypatch, capsys):
    use_fake(monkeypatch)
    args = cli.build_parser().parse_args(["stats"])
    assert stats.run(args, settings) == 0
    out = capsys.readouterr().out
    assert "rows: 186,740,193" in out
    assert "57 active in 3 partition(s)" in out
    assert "1970=4,169" in out
    assert "79430-20" in out


def test_cli_mounts_stats(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    use_fake(monkeypatch)
    assert cli.main(["stats", "--json", "--top", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["top_grsi"]
