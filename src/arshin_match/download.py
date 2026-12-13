"""Download the ФГИС «Аршин» verification snapshots from the exporter page.

The exporter directory (``ARSHIN_EXPORTER_URL``) is a plain nginx file
listing; next to it the registry publishes a machine-readable
``manifest.json``.  Files are monthly base snapshots
``poverki.snapshot.YYYYMMDD.csv.zip`` and daily deltas
``poverki.delta.YYYYMMDD--YYYYMMDD.csv.zip``.  The manifest carries exact
sizes and md5 checksums; the HTML listing is a fallback (sizes only, no
md5).  ``fgis.gost.ru`` does not serve TLS from outside Russia, so the
proxy and the optional session cookie come from the environment.

Snapshots are ~12 GB, so downloads go in Range chunks with retries and are
resumable: every chunk is stored as its own part file next to the
destination and the parts are merged (then verified by size and md5) only
once all of them are complete.  This module is importable as a library and
also runnable standalone (``python -m arshin_match.download``); the CLI
subcommand ``arshin-match download`` mounts :func:`add_arguments` and
:func:`run`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import shutil
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urljoin

import requests

from .config import Settings, load_settings

logger = logging.getLogger(__name__)

DEFAULT_CHUNK_SIZE = 200 * 1024 * 1024  # Range chunk, same as the prototype
DEFAULT_DOWNLOAD_TIMEOUT = 600.0  # seconds per chunk, snapshots are ~12 GB
DEFAULT_MAX_RETRIES = 5
DEFAULT_RETRY_BACKOFF = 5.0
COPY_BLOCK = 4 * 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

_DATE_RE = re.compile(r"\d{8}")
# canonical file name shared by manifest.json and the HTML listing
_NAME_RE = re.compile(r"poverki\.(snapshot|delta)\.(\d{8}(?:--\d{8})?)\.csv\.zip")
# nginx listing line:
# <a href="poverki.snapshot.20261201.csv.zip">…</a>  30-Nov-2026 22:02  12171846302
_LISTING_RE = re.compile(
    r'<a href="poverki\.(?P<kind>snapshot|delta)\.'
    r'(?P<id>\d{8}(?:--\d{8})?)\.csv\.zip">[^<]*</a>'
    r"\s+(?P<date>\d{2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2})?"
    r"\s+(?P<size>\d[\d,]*)?"
)


class DownloadError(RuntimeError):
    """The exporter page could not be read or a file failed to download."""


@dataclass(frozen=True)
class ExportFile:
    """One downloadable file advertised by the exporter."""

    kind: str  # "snapshot" or "delta"
    id: str  # "20261201" or "20261101--20261102"
    filename: str
    size: int | None = None
    md5: str | None = None
    published: str | None = None


def _delta_end(file: ExportFile) -> str:
    """Last date of a delta id ``YYYYMMDD--YYYYMMDD`` (the whole id otherwise)."""
    return file.id.split("--")[-1]


def parse_manifest(text: str) -> list[ExportFile]:
    """Parse the exporter ``manifest.json`` (exact sizes and md5 checksums).

    The manifest's delta ``id`` is only the end date, so the canonical
    ``YYYYMMDD--YYYYMMDD`` id is taken from the filename to match the HTML
    listing; the entry ``id`` is a fallback for unexpected names.
    """
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise DownloadError(f"manifest.json is not valid JSON: {exc}") from exc
    files = []
    for kind in ("snapshots", "deltas"):
        for entry in data.get(kind, []):
            filename = str(entry["relativeUri"])
            match = _NAME_RE.fullmatch(filename)
            if match:
                file_kind, file_id = match.groups()
            else:
                file_kind = "snapshot" if kind == "snapshots" else "delta"
                file_id = str(entry["id"])
            files.append(
                ExportFile(
                    kind=file_kind,
                    id=file_id,
                    filename=filename,
                    size=int(entry["size"]) if entry.get("size") else None,
                    md5=(entry.get("md5sum") or "").lower() or None,
                    published=entry.get("published"),
                )
            )
    return files


def parse_listing(html: str) -> list[ExportFile]:
    """Parse the nginx HTML directory listing (fallback, no md5 checksums)."""
    files = []
    for m in _LISTING_RE.finditer(html):
        size = m.group("size")
        files.append(
            ExportFile(
                kind=m.group("kind"),
                id=m.group("id"),
                filename=f"poverki.{m.group('kind')}.{m.group('id')}.csv.zip",
                size=int(size.replace(",", "")) if size else None,
                published=m.group("date"),
            )
        )
    return files


def select_files(
    files: list[ExportFile],
    date: str | None = None,
    with_deltas: bool = False,
) -> list[ExportFile]:
    """Pick the base snapshot (newest not newer than ``date``) and its deltas.

    With ``with_deltas`` the returned list continues with every delta whose
    end date is after the chosen snapshot and not newer than ``date``, in
    chronological order — the full chain to bring the snapshot up to date.
    """
    if date is not None and not _DATE_RE.fullmatch(date):
        raise ValueError(f"date must be YYYYMMDD, got {date!r}")
    snapshots = sorted((f for f in files if f.kind == "snapshot"), key=lambda f: f.id)
    if date:
        snapshots = [f for f in snapshots if f.id <= date]
    if not snapshots:
        raise DownloadError(
            "no base snapshot on the exporter page"
            + (f" not newer than {date}" if date else "")
        )
    chosen = snapshots[-1]
    result = [chosen]
    if with_deltas:
        deltas = sorted((f for f in files if f.kind == "delta"), key=_delta_end)
        result += [
            f
            for f in deltas
            if _delta_end(f) > chosen.id and (date is None or _delta_end(f) <= date)
        ]
    return result


def plan_chunks(
    size: int, chunk_size: int = DEFAULT_CHUNK_SIZE
) -> list[tuple[int, int]]:
    """Split ``size`` bytes into inclusive ``(start, end)`` Range chunks."""
    if size < 0:
        raise ValueError("size must be >= 0")
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    return [
        (start, min(start + chunk_size, size) - 1)
        for start in range(0, size, chunk_size)
    ]


def _file_md5(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(COPY_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def build_session(
    settings: Settings, session: requests.Session | None = None
) -> requests.Session:
    """Session with the proxy and the session cookie from the environment."""
    s = session or requests.Session()
    if settings.proxy:
        s.proxies.update({"http": settings.proxy, "https": settings.proxy})
        # requests quirk: proxies from the shell environment are merged at
        # request level and silently win over ``session.proxies``; an explicit
        # ARSHIN_PROXY must not be overridden by a stray https_proxy export.
        s.trust_env = False
    if settings.cookie:
        s.headers["Cookie"] = settings.cookie
    s.headers.setdefault("User-Agent", USER_AGENT)
    return s


class Downloader:
    """Resumable chunked downloader for the exporter files."""

    def __init__(
        self,
        settings: Settings,
        session: requests.Session | None = None,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff: float = DEFAULT_RETRY_BACKOFF,
        timeout: float = DEFAULT_DOWNLOAD_TIMEOUT,
        progress=None,
    ) -> None:
        self.settings = settings
        self._session = session or build_session(settings)
        self.chunk_size = chunk_size
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self.timeout = timeout
        self.progress = progress or (lambda msg: logger.info("%s", msg))

    # -- file list -----------------------------------------------------------

    def list_files(self) -> list[ExportFile]:
        """Advertised files: ``manifest.json`` when present, HTML listing else."""
        base = self.settings.exporter_url
        try:
            response = self._session.get(
                urljoin(base, "manifest.json"), timeout=self.timeout
            )
            if response.status_code == 200:
                files = parse_manifest(response.text)
                if files:
                    return files
                logger.warning("manifest.json held no files, falling back to listing")
        except requests.RequestException as exc:
            logger.warning(
                "manifest.json unavailable (%s), falling back to listing", exc
            )
        response = self._session.get(base, timeout=self.timeout)
        if response.status_code != 200:
            raise DownloadError(
                f"exporter page {base} returned HTTP {response.status_code}"
            )
        files = parse_listing(response.text)
        if not files:
            raise DownloadError(f"no poverki.*.csv.zip files found on {base}")
        return files

    # -- download ------------------------------------------------------------

    def download(
        self, file: ExportFile, dest_dir: Path, *, keep_parts: bool = False
    ) -> Path:
        """Download ``file`` into ``dest_dir``; return the destination path.

        Chunks are fetched into ``<filename>.parts/part-NNNNN`` and skipped
        when already complete, so an interrupted run resumes where it ended.
        The merged file is checked against the advertised size and md5.
        """
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / file.filename
        if dest.exists() and self._verified(dest, file):
            self.progress(f"{file.filename}: already complete, skipping")
            return dest
        if dest.exists():
            logger.warning("%s exists but fails verification, re-downloading", dest)
            dest.unlink()

        size = file.size if file.size is not None else self._remote_size(file.filename)
        chunks = plan_chunks(size, self.chunk_size)
        parts_dir = dest_dir / (file.filename + ".parts")
        parts_dir.mkdir(parents=True, exist_ok=True)
        url = urljoin(self.settings.exporter_url, file.filename)
        total = len(chunks)
        for index, (start, end) in enumerate(chunks, start=1):
            part = parts_dir / f"part-{index - 1:05d}"
            want = end - start + 1
            if part.exists() and part.stat().st_size == want:
                continue  # a previous run already fetched this chunk
            self.progress(f"{file.filename}: chunk {index}/{total}")
            self._fetch_chunk(url, start, end, part)

        merged = dest.with_name(dest.name + ".merging")
        try:
            with open(merged, "wb") as out:
                for index in range(total):
                    with open(parts_dir / f"part-{index:05d}", "rb") as part:
                        shutil.copyfileobj(part, out, COPY_BLOCK)
            if merged.stat().st_size != size:
                raise DownloadError(
                    f"{file.filename}: merged size {merged.stat().st_size} "
                    f"!= expected {size}"
                )
            if file.md5:
                got = _file_md5(merged)
                if got != file.md5.lower():
                    raise DownloadError(
                        f"{file.filename}: md5 {got} != expected {file.md5}"
                    )
            merged.rename(dest)
        finally:
            merged.unlink(missing_ok=True)
            if not keep_parts:
                shutil.rmtree(parts_dir, ignore_errors=True)
        self.progress(f"{file.filename}: done ({size} bytes)")
        return dest

    def _verified(self, path: Path, file: ExportFile) -> bool:
        if file.size is not None and path.stat().st_size != file.size:
            return False
        if file.md5 and _file_md5(path) != file.md5.lower():
            return False
        return file.size is not None or file.md5 is not None

    def _remote_size(self, filename: str) -> int:
        response = self._session.head(
            urljoin(self.settings.exporter_url, filename), timeout=self.timeout
        )
        length = (
            response.headers.get("Content-Length")
            if response.status_code == 200
            else None
        )
        if not length:
            raise DownloadError(f"cannot determine the size of {filename}")
        return int(length)

    def _fetch_chunk(self, url: str, start: int, end: int, part: Path) -> None:
        want = end - start + 1
        tmp = part.with_name(part.name + ".tmp")
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                with self._session.get(
                    url,
                    headers={"Range": f"bytes={start}-{end}"},
                    stream=True,
                    timeout=self.timeout,
                ) as response:
                    if response.status_code not in (200, 206):
                        raise DownloadError(f"HTTP {response.status_code}")
                    with open(tmp, "wb") as f:
                        for block in response.iter_content(COPY_BLOCK):
                            f.write(block)
                if tmp.stat().st_size != want:
                    raise DownloadError(
                        f"chunk bytes={start}-{end}: got {tmp.stat().st_size}, "
                        f"want {want}"
                    )
                tmp.rename(part)
                return
            except (requests.RequestException, DownloadError, OSError) as exc:
                last_exc = exc
                logger.warning(
                    "chunk bytes=%d-%d attempt %d/%d failed: %s",
                    start,
                    end,
                    attempt,
                    self.max_retries,
                    exc,
                )
                tmp.unlink(missing_ok=True)
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff * attempt)
        raise DownloadError(
            f"{url}: chunk bytes={start}-{end} failed after "
            f"{self.max_retries} attempts: {last_exc}"
        )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Flags of ``arshin-match download`` (mounted by ``cli.py``)."""
    parser.add_argument(
        "--date",
        metavar="YYYYMMDD",
        help="take the newest snapshot not newer than this date (default: newest)",
    )
    parser.add_argument(
        "--with-deltas",
        action="store_true",
        help="also download the daily deltas after the chosen snapshot",
    )
    parser.add_argument(
        "--keep-parts",
        action="store_true",
        help="keep the chunk part files after a successful merge",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the download plan without downloading anything",
    )
    parser.add_argument(
        "--json", action="store_true", help="machine-readable report on stdout"
    )


def run(
    args: argparse.Namespace,
    settings: Settings | None = None,
    session: requests.Session | None = None,
) -> int:
    """Execute ``arshin-match download``; return the process exit code."""
    settings = settings or load_settings()
    downloader = Downloader(settings, session)
    files = downloader.list_files()
    plan = select_files(files, args.date, args.with_deltas)
    if args.dry_run:
        if args.json:
            print(json.dumps([asdict(f) for f in plan], ensure_ascii=False))
        else:
            print(f"exporter: {settings.exporter_url}")
            print(f"data dir: {settings.data_dir}")
            for f in plan:
                size = f"{f.size} bytes" if f.size is not None else "size unknown"
                md5 = f" md5={f.md5}" if f.md5 else ""
                print(f"  {f.kind:<8} {f.filename}  {size}{md5}")
            print(f"plan: {len(plan)} file(s), nothing downloaded (--dry-run)")
        return 0
    destinations = [
        downloader.download(f, settings.data_dir, keep_parts=args.keep_parts)
        for f in plan
    ]
    if args.json:
        print(
            json.dumps(
                [
                    {"file": f.filename, "path": str(p), "bytes": p.stat().st_size}
                    for f, p in zip(plan, destinations, strict=True)
                ],
                ensure_ascii=False,
            )
        )
    else:
        for path in destinations:
            print(f"downloaded {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Standalone entry point (``python -m arshin_match.download``)."""
    parser = argparse.ArgumentParser(
        prog="arshin-match download",
        description="Download the FGIS Arshin verification snapshot.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr
    )
    try:
        return run(args)
    except (DownloadError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
