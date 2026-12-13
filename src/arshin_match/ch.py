"""ClickHouse HTTP client (the CLI <-> DB contract in AGENTS.md).

The CLI reaches ClickHouse only over HTTP 8123 with ``requests`` — no native
driver and no ``clickhouse-connect``.  Credentials come from
:class:`~arshin_match.config.Settings` and are never written to logs or
exception messages.  Network failures are retried; server-side errors are
raised immediately with the server's own message.
"""

from __future__ import annotations

import logging
import re
import time
from typing import BinaryIO

import requests

from .config import Settings

logger = logging.getLogger(__name__)

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MAX_ERROR_CHARS = 500


class ClickHouseError(RuntimeError):
    """ClickHouse returned an error or stayed unreachable."""


def _check_ident(name: str, value: str) -> str:
    """Validate a database/table identifier before interpolating it into SQL."""
    if not _IDENT_RE.fullmatch(value):
        raise ValueError(f"invalid {name}: {value!r}")
    return value


class ClickHouseClient:
    """Thin HTTP client for the operations the CLI needs (AGENTS.md table)."""

    def __init__(
        self,
        settings: Settings,
        session: requests.Session | None = None,
        *,
        max_retries: int = 3,
        retry_backoff: float = 1.0,
    ) -> None:
        self.settings = settings
        self._session = session or requests.Session()
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff

    # -- low level ---------------------------------------------------------

    def _redact(self, text: str) -> str:
        password = self.settings.ch_password
        return text.replace(password, "***") if password else text

    def _request(
        self, method: str, *, query: str, data: object | None = None
    ) -> requests.Response:
        params = {"query": query}
        auth = (self.settings.ch_user, self.settings.ch_password)
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            logger.debug(
                "ClickHouse %s attempt %d/%d: %.120s",
                method,
                attempt,
                self.max_retries,
                query,
            )
            if data is not None and hasattr(data, "seek"):
                data.seek(0)  # a retried upload must restart from the top
            try:
                response = self._session.request(
                    method,
                    self.settings.ch_url,
                    params=params,
                    auth=auth,
                    data=data,
                    timeout=self.settings.http_timeout,
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_exc = exc
                logger.warning(
                    "ClickHouse request failed (attempt %d/%d): %s",
                    attempt,
                    self.max_retries,
                    self._redact(str(exc)),
                )
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff * attempt)
                continue
            if response.status_code != 200:
                raise ClickHouseError(
                    f"ClickHouse returned HTTP {response.status_code}: "
                    f"{self._redact(response.text[:_MAX_ERROR_CHARS])}"
                )
            return response
        raise ClickHouseError(
            f"ClickHouse unreachable at {self.settings.ch_url} "
            f"after {self.max_retries} attempts: {self._redact(str(last_exc))}"
        ) from last_exc

    # -- public API (AGENTS.md contract) ------------------------------------

    def query(self, sql: str, fmt: str | None = None) -> bytes:
        """Run ``sql`` and return the raw response body.

        ``fmt`` appends ``FORMAT <fmt>`` to the query (e.g. ``"Parquet"``
        to stream results instead of ``INTO OUTFILE``).
        """
        sql = sql.strip().rstrip(";")
        if fmt:
            sql = f"{sql} FORMAT {fmt}"
        return self._request("POST", query=sql).content

    def server_info(self) -> str:
        """Connectivity check: the server version string."""
        return self._request("GET", query="SELECT version()").text.strip()

    def has_table(self, table: str, database: str | None = None) -> bool:
        """Schema check: does ``database.table`` exist?"""
        db = _check_ident("database", database or self.settings.db)
        name = _check_ident("table", table)
        sql = (
            "SELECT count() FROM system.tables "
            f"WHERE database = '{db}' AND name = '{name}'"
        )
        return self.query(sql).strip() == b"1"

    def insert_parquet(self, table: str, source: BinaryIO) -> None:
        """Stream a parquet file into ``database.table`` (INSERT ... FORMAT Parquet)."""
        db = _check_ident("database", self.settings.db)
        name = _check_ident("table", table)
        self._request(
            "POST",
            query=f"INSERT INTO {db}.{name} FORMAT Parquet",
            data=source,
        )

    def insert_csv(self, table: str, data: bytes) -> None:
        """Upload CSV bytes into ``database.table`` (INSERT ... FORMAT CSV).

        Used by ``match`` to load the billing list into ``arshin.billing``;
        the caller builds the CSV so quoting is identical in tests and in
        production.
        """
        db = _check_ident("database", self.settings.db)
        name = _check_ident("table", table)
        self._request(
            "POST",
            query=f"INSERT INTO {db}.{name} FORMAT CSV",
            data=data,
        )
