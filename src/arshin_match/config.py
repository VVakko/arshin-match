"""Configuration loading from the environment and ``.env``.

All settings come from environment variables; the code contains no paths or
passwords.  Values already present in the real environment win over ``.env``
entries (``override=False`` semantics).  The password is never printed:
``repr()``/``str()`` of :class:`Settings` redact it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values, find_dotenv

DEFAULT_CH_URL = "http://localhost:8123/"
DEFAULT_CH_USER = "arshin"
DEFAULT_DB = "arshin"
DEFAULT_DATA_DIR = "./data"
DEFAULT_EXPORTER_URL = "https://fgis.gost.ru/fundmetrology/exporter/poverki/"
DEFAULT_GRSI_URL = "https://fgis.gost.ru/fundmetrology/api/registry/4/data"
DEFAULT_HTTP_TIMEOUT = 180.0
MAX_DEFAULT_WORKERS = 12

_DB_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ConfigError(ValueError):
    """Raised when an environment variable holds an invalid value."""


def default_workers() -> int:
    """Default conversion processes: ``min(12, cpu_count)``."""
    return min(MAX_DEFAULT_WORKERS, os.cpu_count() or 1)


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the validated configuration."""

    ch_url: str
    ch_user: str
    ch_password: str
    db: str
    data_dir: Path
    workers: int
    proxy: str
    cookie: str
    exporter_url: str
    grsi_url: str
    http_timeout: float

    def __repr__(self) -> str:
        parts = []
        for name, value in self.__dict__.items():
            if name == "ch_password" and value:
                value = "***"
            parts.append(f"{name}={value!r}")
        return f"Settings({', '.join(parts)})"

    __str__ = __repr__


def _read_env(
    env_file: str | os.PathLike[str] | None,
    environ: Mapping[str, str] | None,
) -> dict[str, str]:
    """Merge ``.env`` values under the environment (the environment wins)."""
    if environ is None and env_file is None:
        found = find_dotenv(usecwd=True)
        env_file = Path(found) if found else None
    base = dict(os.environ) if environ is None else dict(environ)
    if env_file is not None:
        path = Path(env_file)
        if path.is_file():
            file_values = {
                k: v for k, v in dotenv_values(path).items() if v is not None
            }
            base = {**file_values, **base}
    return base


def _positive_int(name: str, raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value < 1:
        raise ConfigError(f"{name} must be >= 1, got {value}")
    return value


def _positive_float(name: str, raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if value <= 0:
        raise ConfigError(f"{name} must be > 0, got {value}")
    return value


def _http_url(name: str, raw: str) -> str:
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"{name} must be an absolute http(s) URL, got {raw!r}")
    return raw


def load_settings(
    env_file: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Build :class:`Settings` from the environment (and ``.env``).

    ``env_file`` overrides the automatic ``.env`` discovery; pass it to load a
    specific file.  ``environ`` replaces the real environment (tests); values
    in it win over ``env_file``.  An empty or whitespace-only value falls back
    to the variable's default.
    """
    values = _read_env(env_file, environ)

    def get(name: str, default: str = "") -> str:
        return (values.get(name) or "").strip() or default

    db = get("ARSHIN_DB", DEFAULT_DB)
    if not _DB_NAME_RE.fullmatch(db):
        raise ConfigError(f"ARSHIN_DB must be a plain identifier, got {db!r}")
    ch_user = get("ARSHIN_CH_USER", DEFAULT_CH_USER)
    if not ch_user:
        raise ConfigError("ARSHIN_CH_USER must not be empty")

    return Settings(
        ch_url=_http_url("ARSHIN_CH_URL", get("ARSHIN_CH_URL", DEFAULT_CH_URL)),
        ch_user=ch_user,
        ch_password=values.get("ARSHIN_CH_PASSWORD") or "",
        db=db,
        data_dir=Path(get("ARSHIN_DATA_DIR", DEFAULT_DATA_DIR)).expanduser(),
        workers=_positive_int(
            "ARSHIN_WORKERS", get("ARSHIN_WORKERS", str(default_workers()))
        ),
        proxy=get("ARSHIN_PROXY"),
        cookie=get("ARSHIN_COOKIE"),
        exporter_url=_http_url(
            "ARSHIN_EXPORTER_URL", get("ARSHIN_EXPORTER_URL", DEFAULT_EXPORTER_URL)
        ),
        grsi_url=_http_url("ARSHIN_GRSI_URL", get("ARSHIN_GRSI_URL", DEFAULT_GRSI_URL)),
        http_timeout=_positive_float(
            "ARSHIN_HTTP_TIMEOUT", get("ARSHIN_HTTP_TIMEOUT", str(DEFAULT_HTTP_TIMEOUT))
        ),
    )
