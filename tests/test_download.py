"""Tests for the exporter page parsing and the chunked downloader (no network).

The HTML fixture is a real nginx listing from the exporter page; the
manifest JSON mirrors its structure.  Downloads run against a fake session
that serves Range slices of an in-memory body.
"""

import hashlib
import json
from pathlib import Path

import pytest
import requests

from arshin_match.config import load_settings
from arshin_match.download import (
    Downloader,
    DownloadError,
    ExportFile,
    build_session,
    parse_listing,
    parse_manifest,
    plan_chunks,
    run,
    select_files,
)

FIXTURE = Path(__file__).parent / "fixtures" / "exporter-page.html"

MANIFEST = json.dumps(
    {
        "id": "poverki",
        "snapshots": [
            {
                "id": "20261101",
                "relativeUri": "poverki.snapshot.20261101.csv.zip",
                "size": 12006051983,
                "md5sum": "20BF19C2848CF5148F96F8C20F3B7C75",
                "published": "2026-11-01T01:00:01+03:00",
            },
            {
                "id": "20261201",
                "relativeUri": "poverki.snapshot.20261201.csv.zip",
                "size": 12171846302,
                "md5sum": "33c5609ebc9c8e14daaaef6d6af23496",
            },
        ],
        "deltas": [
            {
                "id": "20261202",
                "prevId": "20261201",
                "relativeUri": "poverki.delta.20261201--20261202.csv.zip",
                "size": 6471505,
                "md5sum": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            }
        ],
    }
)


# -- file list ---------------------------------------------------------------


def test_parse_listing_finds_snapshots_and_deltas():
    files = parse_listing(FIXTURE.read_text())
    snapshots = [f for f in files if f.kind == "snapshot"]
    deltas = [f for f in files if f.kind == "delta"]
    assert [f.id for f in snapshots] == ["20261101", "20261201"]
    assert len(deltas) == 42
    latest = snapshots[-1]
    assert latest.filename == "poverki.snapshot.20261201.csv.zip"
    assert latest.size == 12171846302
    assert latest.published == "30-Nov-2026 22:02"
    assert deltas[0].id == "20261101--20261102"
    assert deltas[0].size == 498592
    assert all(f.md5 is None for f in files)  # the listing has no checksums


def test_parse_manifest_has_sizes_and_md5():
    files = parse_manifest(MANIFEST)
    assert [f.kind for f in files] == ["snapshot", "snapshot", "delta"]
    snap = files[-2]
    assert snap.id == "20261201"
    assert snap.size == 12171846302
    assert snap.md5 == "33c5609ebc9c8e14daaaef6d6af23496"  # lower-cased
    assert files[0].md5 == "20bf19c2848cf5148f96f8c20f3b7c75"
    assert files[-1].id == "20261201--20261202"


def test_parse_manifest_rejects_garbage():
    with pytest.raises(DownloadError, match="not valid JSON"):
        parse_manifest("<html>antibot</html>")


def test_select_default_is_newest_snapshot():
    files = parse_manifest(MANIFEST)
    assert [f.id for f in select_files(files)] == ["20261201"]


def test_select_with_date_picks_older_snapshot():
    files = parse_manifest(MANIFEST)
    assert [f.id for f in select_files(files, date="20261130")] == ["20261101"]


def test_select_no_snapshot_before_date_raises():
    files = parse_manifest(MANIFEST)
    with pytest.raises(DownloadError, match="20260101"):
        select_files(files, date="20260101")


def test_select_rejects_bad_date():
    with pytest.raises(ValueError, match="YYYYMMDD"):
        select_files([], date="2026-12-01")


def test_select_with_deltas_chains_after_snapshot():
    files = parse_listing(FIXTURE.read_text())
    plan = select_files(files, date="20261205", with_deltas=True)
    assert plan[0].id == "20261201"
    ends = [f.id.split("--")[1] for f in plan[1:]]
    assert ends == sorted(ends)
    assert ends[0] == "20261202"
    assert ends[-1] == "20261205"  # bounded by --date
    assert all(f.kind == "delta" for f in plan[1:])


def test_select_deltas_without_date_takes_all():
    files = parse_listing(FIXTURE.read_text())
    plan = select_files(files, with_deltas=True)
    # snapshot 20261201 + the deltas ending 20261202..20261213
    assert len(plan) == 1 + 12
    assert plan[0].id == "20261201"


# -- chunk plan --------------------------------------------------------------


def test_plan_chunks_covers_every_byte_once():
    assert plan_chunks(0) == []
    assert plan_chunks(10, 10) == [(0, 9)]
    assert plan_chunks(250, 100) == [(0, 99), (100, 199), (200, 249)]
    chunks = plan_chunks(12171846302, 200 * 1024 * 1024)
    assert chunks[0][0] == 0
    assert chunks[-1][1] == 12171846302 - 1
    assert sum(end - start + 1 for start, end in chunks) == 12171846302


# -- downloader against a fake session ----------------------------------------

BODY = bytes(range(256)) * 40  # 10240 bytes
BODY_MD5 = hashlib.md5(BODY).hexdigest()


class FakeResponse:
    def __init__(self, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    @property
    def text(self):
        return self.content.decode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]


class FakeSession:
    """Serves Range slices of BODY; records every request."""

    def __init__(self, fail_first=0):
        self.calls = []
        self.fail_first = fail_first

    def _serve(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if len(self.calls) <= self.fail_first:
            raise requests.ConnectionError("connection reset")
        if url.endswith("manifest.json"):
            return FakeResponse(404)
        range_header = kwargs.get("headers", {}).get("Range")
        if range_header:
            start, end = (int(x) for x in range_header[6:].split("-"))
            return FakeResponse(206, BODY[start : end + 1])
        return FakeResponse(200, BODY, {"Content-Length": str(len(BODY))})

    def get(self, url, **kwargs):
        return self._serve("GET", url, **kwargs)

    def head(self, url, **kwargs):
        return self._serve("HEAD", url, **kwargs)


@pytest.fixture
def settings(tmp_path):
    return load_settings(
        environ={
            "ARSHIN_DATA_DIR": str(tmp_path),
            "ARSHIN_EXPORTER_URL": "https://fgis.test/poverki/",
        }
    )


@pytest.fixture
def snapshot_file():
    return ExportFile(
        kind="snapshot",
        id="20261201",
        filename="poverki.snapshot.20261201.csv.zip",
        size=len(BODY),
        md5=BODY_MD5,
    )


@pytest.fixture
def downloader(settings, snapshot_file):
    def make(session=None, **kwargs):
        kwargs.setdefault("chunk_size", 3000)
        kwargs.setdefault("retry_backoff", 0)
        return Downloader(settings, session or FakeSession(), **kwargs)

    return make


def test_download_assembles_chunks_and_removes_parts(
    downloader, snapshot_file, tmp_path
):
    session = FakeSession()
    dest = downloader(session).download(snapshot_file, tmp_path)
    assert dest.read_bytes() == BODY
    assert dest.name == snapshot_file.filename
    assert not (tmp_path / (snapshot_file.filename + ".parts")).exists()
    ranges = [c["headers"]["Range"] for c in session.calls]
    assert ranges == [
        "bytes=0-2999",
        "bytes=3000-5999",
        "bytes=6000-8999",
        "bytes=9000-10239",
    ]


def test_download_skips_complete_file_without_requests(
    downloader, snapshot_file, tmp_path
):
    (tmp_path / snapshot_file.filename).write_bytes(BODY)
    session = FakeSession()
    dest = downloader(session).download(snapshot_file, tmp_path)
    assert dest.exists()
    assert session.calls == []


def test_download_resumes_from_existing_parts(downloader, snapshot_file, tmp_path):
    parts = tmp_path / (snapshot_file.filename + ".parts")
    parts.mkdir()
    (parts / "part-00000").write_bytes(BODY[0:3000])
    session = FakeSession()
    dest = downloader(session).download(snapshot_file, tmp_path)
    assert dest.read_bytes() == BODY
    ranges = [c["headers"]["Range"] for c in session.calls]
    assert ranges == ["bytes=3000-5999", "bytes=6000-8999", "bytes=9000-10239"]


def test_download_keep_parts_keeps_the_parts_dir(downloader, snapshot_file, tmp_path):
    dest = downloader().download(snapshot_file, tmp_path, keep_parts=True)
    assert dest.read_bytes() == BODY
    assert (tmp_path / (snapshot_file.filename + ".parts") / "part-00000").exists()


def test_download_size_mismatch_raises(downloader, snapshot_file, tmp_path):
    broken = ExportFile(
        kind="snapshot",
        id=snapshot_file.id,
        filename=snapshot_file.filename,
        size=len(BODY) + 10,
    )
    with pytest.raises(DownloadError, match="failed after"):
        downloader().download(broken, tmp_path)


def test_download_md5_mismatch_raises(downloader, snapshot_file, tmp_path):
    wrong = ExportFile(
        kind="snapshot",
        id=snapshot_file.id,
        filename=snapshot_file.filename,
        size=len(BODY),
        md5="0" * 32,
    )
    with pytest.raises(DownloadError, match="md5"):
        downloader().download(wrong, tmp_path)
    assert not (tmp_path / snapshot_file.filename).exists()


def test_download_retries_failed_chunks(downloader, snapshot_file, tmp_path):
    session = FakeSession(fail_first=2)
    dest = downloader(session).download(snapshot_file, tmp_path)
    assert dest.read_bytes() == BODY
    assert len(session.calls) == 6  # two failures + four chunks


def test_download_uses_head_when_size_unknown(settings, tmp_path):
    unknown = ExportFile(
        kind="snapshot",
        id="20261201",
        filename="poverki.snapshot.20261201.csv.zip",
    )
    dest = Downloader(
        settings, FakeSession(), chunk_size=300, retry_backoff=0
    ).download(unknown, tmp_path)
    assert dest.read_bytes() == BODY


# -- session, list_files, run --------------------------------------------------


def test_build_session_applies_proxy_and_cookie():
    settings = load_settings(
        environ={
            "ARSHIN_PROXY": "http://proxy.test:8888",
            "ARSHIN_COOKIE": "session-cookie=abc",
        }
    )
    session = build_session(settings)
    assert session.proxies == {
        "http": "http://proxy.test:8888",
        "https": "http://proxy.test:8888",
    }
    assert session.headers["Cookie"] == "session-cookie=abc"
    # an explicit ARSHIN_PROXY must not lose to a shell https_proxy export
    assert session.trust_env is False


def test_build_session_without_proxy_trusts_env():
    session = build_session(load_settings(environ={}))
    assert session.trust_env is True


def test_list_files_prefers_manifest(settings):
    class ManifestSession(FakeSession):
        def get(self, url, **kwargs):
            self.calls.append({"method": "GET", "url": url, **kwargs})
            if url.endswith("manifest.json"):
                return FakeResponse(200, MANIFEST.encode())
            raise AssertionError("HTML page must not be fetched")

    files = Downloader(settings, ManifestSession()).list_files()
    assert [f.id for f in files] == ["20261101", "20261201", "20261201--20261202"]


def test_list_files_falls_back_to_html_listing(settings):
    class HtmlSession(FakeSession):
        def get(self, url, **kwargs):
            self.calls.append({"method": "GET", "url": url, **kwargs})
            if url.endswith("manifest.json"):
                return FakeResponse(404)
            return FakeResponse(200, FIXTURE.read_bytes())

    files = Downloader(settings, HtmlSession()).list_files()
    assert len(files) == 44


def make_args(**overrides):
    import argparse

    base = dict(
        date=None, with_deltas=False, keep_parts=False, dry_run=False, json=False
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def test_run_dry_run_prints_plan_without_downloading(settings, capsys):
    class ListSession(FakeSession):
        def get(self, url, **kwargs):
            self.calls.append({"method": "GET", "url": url, **kwargs})
            if url.endswith("manifest.json"):
                return FakeResponse(404)
            return FakeResponse(200, FIXTURE.read_bytes())

    session = ListSession()
    code = run(make_args(dry_run=True, with_deltas=True), settings, session)
    assert code == 0
    out = capsys.readouterr().out
    assert "poverki.snapshot.20261201.csv.zip" in out
    assert "--dry-run" in out
    # only manifest + page were requested, no Range downloads
    assert [c["url"] for c in session.calls] == [
        "https://fgis.test/poverki/manifest.json",
        "https://fgis.test/poverki/",
    ]


def test_run_json_dry_run_is_machine_readable(settings, capsys):
    class ListSession(FakeSession):
        def get(self, url, **kwargs):
            self.calls.append({"method": "GET", "url": url, **kwargs})
            if url.endswith("manifest.json"):
                return FakeResponse(200, MANIFEST.encode())
            raise AssertionError

    code = run(
        make_args(dry_run=True, json=True, with_deltas=True), settings, ListSession()
    )
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert [f["filename"] for f in plan] == [
        "poverki.snapshot.20261201.csv.zip",
        "poverki.delta.20261201--20261202.csv.zip",
    ]
