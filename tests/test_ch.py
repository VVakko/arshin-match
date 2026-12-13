"""Tests for the ClickHouse HTTP client with a mocked session (no DB needed)."""

import io
import logging

import pytest
import requests

from arshin_match.ch import ClickHouseClient, ClickHouseError
from arshin_match.config import load_settings

PASSWORD = "s3cret"


class FakeResponse:
    def __init__(self, status_code=200, content=b"", text=None):
        self.status_code = status_code
        self.content = content
        self.text = text if text is not None else content.decode()


class FakeSession:
    """Stands in for requests.Session; results pop one per request."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def settings():
    return load_settings(
        environ={
            "ARSHIN_CH_URL": "http://db.test:8123/",
            "ARSHIN_CH_PASSWORD": PASSWORD,
            "ARSHIN_HTTP_TIMEOUT": "42",
        }
    )


@pytest.fixture
def client(settings):
    def make(*results, **kwargs):
        session = FakeSession(*results) if results else FakeSession()
        return ClickHouseClient(settings, session, retry_backoff=0, **kwargs), session

    return make


def test_query_returns_body_and_sends_auth_and_timeout(client):
    client, session = client(FakeResponse(content=b"42\n"))
    assert client.query("SELECT 42") == b"42\n"
    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://db.test:8123/"
    assert call["params"] == {"query": "SELECT 42"}
    assert call["auth"] == ("arshin", PASSWORD)
    assert call["timeout"] == 42


def test_query_appends_format_and_strips_semicolon(client):
    client, session = client(FakeResponse(content=b"parquet-bytes"))
    assert client.query("SELECT a FROM t;", fmt="Parquet") == b"parquet-bytes"
    assert session.calls[0]["params"]["query"] == "SELECT a FROM t FORMAT Parquet"


def test_server_info_uses_get(client):
    client, session = client(FakeResponse(content=b"26.8.54.12\n"))
    assert client.server_info() == "26.8.54.12"
    assert session.calls[0]["method"] == "GET"
    assert session.calls[0]["params"] == {"query": "SELECT version()"}


def test_has_table(client):
    ch, session = client(FakeResponse(content=b"1\n"))
    assert ch.has_table("poverki") is True
    assert (
        session.calls[0]["params"]["query"] == "SELECT count() FROM system.tables "
        "WHERE database = 'arshin' AND name = 'poverki'"
    )

    ch, _ = client(FakeResponse(content=b"0\n"))
    assert ch.has_table("missing") is False


@pytest.mark.parametrize("name", ["tbl; DROP x", "a b", "`x`", ""])
def test_has_table_rejects_bad_names_without_request(client, name):
    client, session = client()
    with pytest.raises(ValueError, match="invalid table"):
        client.has_table(name)
    assert session.calls == []


def test_insert_parquet_streams_fileobj(client):
    client, session = client(FakeResponse())
    body = io.BytesIO(b"PAR1...")
    client.insert_parquet("poverki", body)
    call = session.calls[0]
    assert call["params"]["query"] == "INSERT INTO arshin.poverki FORMAT Parquet"
    assert call["data"] is body


def test_http_error_raises_with_server_message(client):
    client, _ = client(
        FakeResponse(status_code=400, text="Code: 62. Syntax error near 'SELEKT'")
    )
    with pytest.raises(ClickHouseError, match="HTTP 400"):
        client.query("SELEKT 1")


def test_server_message_password_is_redacted(client):
    client, _ = client(FakeResponse(status_code=403, text=f"bad password {PASSWORD}"))
    with pytest.raises(ClickHouseError) as excinfo:
        client.query("SELECT 1")
    assert PASSWORD not in str(excinfo.value)
    assert "***" in str(excinfo.value)


def test_network_errors_are_retried_then_raise(client):
    client, session = client(
        requests.ConnectionError("conn refused"),
        requests.Timeout("timed out"),
        requests.ConnectionError("conn refused"),
        max_retries=3,
    )
    with pytest.raises(ClickHouseError, match="unreachable"):
        client.query("SELECT 1")
    assert len(session.calls) == 3


def test_transient_failure_then_success(client):
    client, session = client(
        requests.ConnectionError("flaky"),
        FakeResponse(content=b"26.8.54.12"),
    )
    assert client.server_info() == "26.8.54.12"
    assert len(session.calls) == 2


def test_insert_retry_restarts_file_stream(client):
    client, session = client(
        requests.ConnectionError("flaky"),
        FakeResponse(),
    )
    body = io.BytesIO(b"PAR1data")
    client.insert_parquet("poverki", body)
    assert len(session.calls) == 2
    assert body.tell() == 0  # rewound before the successful attempt


def test_password_never_logged(client, caplog):
    ch, _ = client(
        requests.ConnectionError(f"auth failed pw={PASSWORD}"), max_retries=1
    )
    with caplog.at_level(logging.DEBUG, logger="arshin_match.ch"):
        with pytest.raises(ClickHouseError):
            ch.query("SELECT 1")
    assert PASSWORD not in caplog.text
