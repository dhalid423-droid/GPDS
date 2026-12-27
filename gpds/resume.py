"""
Resumable HTTP downloads for GPDS installations.

If a network interruption (or process kill) happens mid-download, the
bytes already fetched stay on disk as ``<dest>.part`` plus a small JSON
sidecar (ETag / total size). The next attempt sends an HTTP ``Range``
request and continues from the byte offset already on disk instead of
starting over. Completed downloads are finalized atomically with
``os.replace`` and remembered in a ``<dest>.json`` sidecar so repeat
installs can reuse them without touching the network.

Only the standard library is used, and this module is imported lazily
by ``gpds.store`` so Python startup cost is unaffected.
"""
import hashlib
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

_TRANSIENT_MARKERS = (
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
    "connection refused",
    "error sending request",
    "failed to fetch",
    "temporarily unavailable",
    "service unavailable",
    "too many requests",
    "broken pipe",
    "remote end closed",
    "incomplete read",
    "name or service not known",
    "getaddrinfo",
    "network is unreachable",
    "eof occurred",
    "503",
    "502",
    "429",
)

_DETERMINISTIC_HTTP_CODES = (400, 401, 403, 404, 410, 422)


def is_transient_network_error(text) -> bool:
    """Heuristic: True when an installer/tool error looks retryable."""
    low = str(text or "").lower()
    return any(marker in low for marker in _TRANSIENT_MARKERS)


class _RestartDownload(Exception):
    """Internal control flow: discard the partial file and start over."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json(path: Path, data: dict) -> None:
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _final_meta_path(dest: Path) -> Path:
    return dest.with_name(dest.name + ".json")


def _part_meta_path(dest: Path) -> Path:
    return dest.with_name(dest.name + ".part.json")


def _already_complete(url: str, dest: Path) -> bool:
    """True when dest is a finalized download of this URL (verified)."""
    if not dest.is_file():
        return False
    meta = _load_json(_final_meta_path(dest))
    if meta.get("url") != url:
        return False
    expected = meta.get("sha256")
    if expected:
        try:
            return _sha256_file(dest) == expected
        except OSError:
            return False
    return True


def _finalize(url: str, dest: Path, part: Path, etag: Optional[str]) -> Path:
    digest = _sha256_file(part)
    os.replace(part, dest)
    _save_json(_final_meta_path(dest), {
        "url": url,
        "etag": etag,
        "size": dest.stat().st_size,
        "sha256": digest,
    })
    _part_meta_path(dest).unlink(missing_ok=True)
    return dest


def _download_once(url, dest, *, chunk_size, progress, interrupt_after, timeout) -> Path:
    part = dest.with_name(dest.name + ".part")
    part_meta_path = _part_meta_path(dest)
    meta = _load_json(part_meta_path)
    if meta.get("url") != url:
        meta = {}
        part.unlink(missing_ok=True)

    existing = part.stat().st_size if part.is_file() else 0
    headers = {}
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 416:
            total = meta.get("total")
            if existing > 0 and total is not None and existing >= int(total):
                return _finalize(url, dest, part, meta.get("etag"))
            part.unlink(missing_ok=True)
            part_meta_path.unlink(missing_ok=True)
            raise _RestartDownload("range unsatisfiable; restarting download")
        raise

    with resp:
        status = resp.getcode() or 200
        etag = resp.headers.get("ETag") or resp.headers.get("Last-Modified")

        if existing > 0 and status == 200:
            # Server ignored the Range header: restart from byte 0.
            existing = 0
            part.write_bytes(b"")
            meta = {}
        elif existing > 0 and status == 206:
            content_range = resp.headers.get("Content-Range", "")
            try:
                start = int(content_range.split("=")[1].split("-")[0])
            except Exception:
                start = existing
            if start != existing:
                part.unlink(missing_ok=True)
                part_meta_path.unlink(missing_ok=True)
                raise _RestartDownload(f"range start {start} != local offset {existing}")

        if existing > 0 and meta.get("etag") and etag and meta["etag"] != etag:
            # Resource changed upstream since the partial download.
            part.unlink(missing_ok=True)
            part_meta_path.unlink(missing_ok=True)
            raise _RestartDownload("upstream resource changed (ETag mismatch)")

        total = None
        content_range = resp.headers.get("Content-Range", "")
        if status == 206 and "/" in content_range:
            tail = content_range.rsplit("/", 1)[1].strip()
            if tail.isdigit():
                total = int(tail)
        if total is None:
            length = resp.headers.get("Content-Length")
            if length and length.isdigit():
                total = int(length) + existing

        _save_json(part_meta_path, {"url": url, "etag": etag, "total": total})

        written = existing
        with open(part, "ab" if existing > 0 else "wb") as f:
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                f.flush()
                written += len(chunk)
                if progress is not None:
                    try:
                        progress(written, total)
                    except Exception:
                        pass
                if interrupt_after is not None and written >= interrupt_after:
                    raise ConnectionError("simulated interrupt (test hook)")

    if total is not None and written < total:
        raise ConnectionError(f"incomplete download: {written}/{total} bytes")

    return _finalize(url, dest, part, etag)


def download_resumable(
    url: str,
    dest,
    *,
    expected_sha256: Optional[str] = None,
    max_retries: int = 3,
    backoff_base: float = 1.0,
    chunk_size: int = 256 * 1024,
    progress: Optional[Callable[[int, Optional[int]], None]] = None,
    timeout: float = 60,
    _interrupt_after: Optional[int] = None,
) -> Path:
    """Download ``url`` to ``dest``, resuming from any partial ``.part`` file.

    Retries transient failures with exponential backoff; each retry sends
    a Range request for the bytes still missing. Deterministic HTTP
    errors (404/403/...) fail immediately. On success the file is moved
    into place atomically and a JSON sidecar records url/etag/sha256 so
    later calls can reuse it without network traffic.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    if _already_complete(url, dest):
        if expected_sha256 is None or _sha256_file(dest) == expected_sha256:
            return dest
        dest.unlink(missing_ok=True)
        _final_meta_path(dest).unlink(missing_ok=True)

    last_exc: Optional[BaseException] = None
    for attempt in range(max_retries + 1):
        try:
            result = _download_once(
                url, dest,
                chunk_size=chunk_size, progress=progress,
                interrupt_after=_interrupt_after, timeout=timeout,
            )
            if expected_sha256 is not None and _sha256_file(result) != expected_sha256:
                dest.unlink(missing_ok=True)
                _final_meta_path(dest).unlink(missing_ok=True)
                raise ValueError(f"sha256 mismatch for download from {url}")
            return result
        except _RestartDownload as exc:
            last_exc = exc
            continue
        except urllib.error.HTTPError as exc:
            if exc.code in _DETERMINISTIC_HTTP_CODES:
                raise RuntimeError(f"download failed for {url}: HTTP {exc.code}") from exc
            last_exc = exc
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, OSError) as exc:
            last_exc = exc
            if _interrupt_after is not None:
                # Test hook: surface the simulated interruption immediately.
                raise
        if attempt < max_retries:
            time.sleep(backoff_base * (2 ** attempt))

    raise RuntimeError(f"download failed for {url} after {max_retries + 1} attempt(s): {last_exc}")
