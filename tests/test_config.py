"""Tests for configuration loading and validation."""

import os
from pathlib import Path

import pytest

from arshin_match.config import (
    ConfigError,
    default_workers,
    load_settings,
)


def test_defaults_without_environment():
    s = load_settings(environ={})
    assert s.ch_url == "http://localhost:8123/"
    assert s.ch_user == "arshin"
    assert s.ch_password == ""
    assert s.db == "arshin"
    assert s.data_dir == Path("./data")
    assert s.workers == default_workers()
    assert s.proxy == ""
    assert s.cookie == ""
    assert s.exporter_url == "https://fgis.gost.ru/fundmetrology/exporter/poverki/"
    assert s.grsi_url == "https://fgis.gost.ru/fundmetrology/api/registry/4/data"
    assert s.http_timeout == 180.0


def test_default_workers_is_capped_at_12():
    assert default_workers() == min(12, os.cpu_count() or 1)


def test_environment_overrides():
    s = load_settings(
        environ={
            "ARSHIN_CH_URL": "http://radio:8123/",
            "ARSHIN_CH_USER": "meter",
            "ARSHIN_CH_PASSWORD": "secret",
            "ARSHIN_DB": "arshin_prod",
            "ARSHIN_DATA_DIR": "/srv/arshin",
            "ARSHIN_WORKERS": "4",
            "ARSHIN_PROXY": "http://proxy:8888",
            "ARSHIN_COOKIE": "session-cookie=abc",
            "ARSHIN_EXPORTER_URL": "https://example.test/export/",
            "ARSHIN_GRSI_URL": "https://example.test/api/registry/4/data",
            "ARSHIN_HTTP_TIMEOUT": "120",
        }
    )
    assert s.ch_url == "http://radio:8123/"
    assert s.ch_user == "meter"
    assert s.ch_password == "secret"
    assert s.db == "arshin_prod"
    assert s.data_dir == Path("/srv/arshin")
    assert s.workers == 4
    assert s.proxy == "http://proxy:8888"
    assert s.cookie == "session-cookie=abc"
    assert s.exporter_url == "https://example.test/export/"
    assert s.grsi_url == "https://example.test/api/registry/4/data"
    assert s.http_timeout == 120.0


def test_empty_values_fall_back_to_defaults():
    s = load_settings(environ={"ARSHIN_WORKERS": "  ", "ARSHIN_DB": ""})
    assert s.workers == default_workers()
    assert s.db == "arshin"


@pytest.mark.parametrize("value", ["0", "-3", "abc", "1.5"])
def test_invalid_workers(value):
    with pytest.raises(ConfigError, match="ARSHIN_WORKERS"):
        load_settings(environ={"ARSHIN_WORKERS": value})


@pytest.mark.parametrize("value", ["0", "-1", "soon"])
def test_invalid_timeout(value):
    with pytest.raises(ConfigError, match="ARSHIN_HTTP_TIMEOUT"):
        load_settings(environ={"ARSHIN_HTTP_TIMEOUT": value})


@pytest.mark.parametrize("value", ["not a url", "ftp://host/", "http://"])
def test_invalid_ch_url(value):
    with pytest.raises(ConfigError, match="ARSHIN_CH_URL"):
        load_settings(environ={"ARSHIN_CH_URL": value})


def test_invalid_exporter_url():
    with pytest.raises(ConfigError, match="ARSHIN_EXPORTER_URL"):
        load_settings(environ={"ARSHIN_EXPORTER_URL": "mailto:x@y"})


@pytest.mark.parametrize("value", ["bad db", "arshin;drop", "`x`"])
def test_invalid_db_name(value):
    with pytest.raises(ConfigError, match="ARSHIN_DB"):
        load_settings(environ={"ARSHIN_DB": value})


def test_password_is_redacted_in_repr():
    s = load_settings(environ={"ARSHIN_CH_PASSWORD": "top-secret"})
    assert "top-secret" not in repr(s)
    assert "top-secret" not in str(s)
    assert "***" in repr(s)
    assert s.ch_password == "top-secret"


def test_dotenv_file_is_loaded(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "ARSHIN_CH_URL=http://from-dotenv:8123/\nARSHIN_CH_PASSWORD=dotenv-pw\n"
    )
    monkeypatch.delenv("ARSHIN_CH_URL", raising=False)
    monkeypatch.setenv("ARSHIN_CH_URL", "http://from-shell:8123/")
    monkeypatch.delenv("ARSHIN_CH_PASSWORD", raising=False)
    s = load_settings()
    # Real environment wins over .env; unset variables come from .env.
    assert s.ch_url == "http://from-shell:8123/"
    assert s.ch_password == "dotenv-pw"


def test_explicit_env_file(tmp_path):
    f = tmp_path / "custom.env"
    f.write_text("ARSHIN_DB=from_file\n")
    s = load_settings(env_file=f, environ={})
    assert s.db == "from_file"
