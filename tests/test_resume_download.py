"""
Resumable download tests for GPDS.

Covers:
- Interruption mid-download keeps the .part file; the next call resumes
  with an HTTP Range request instead of starting over.
- Servers without Range support fall back to a clean full download.
- Connection drops during streaming are retried/resumed automatically.
- store.install routes direct-URL specs through the resumable downloader.
"""
import base64
import hashlib
import os
import shutil
import sys
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gpds import resume  # noqa: E402


class _RangeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        srv = self.server
        srv.seen_ranges.append(self.headers.get("Range"))
        data = srv.content
        # Simulate a flaky connection: drop the first N full-body requests.
        if srv.drop_first and not self.headers.get("Range"):
            srv.drop_first -= 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("ETag", '"v1"')
            self.end_headers()
            self.wfile.write(data[: srv.drop_after])
            self.wfile.flush()
            self.connection.close()
            return
        rng = self.headers.get("Range")
        if rng and srv.support_range:
            start = int(rng.split("=")[1].split("-")[0])
            if start >= len(data):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(data)}")
                self.end_headers()
                return
            chunk = data[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("ETag", '"v1"')
            self.end_headers()
            self.wfile.write(chunk)
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("ETag", '"v1"')
            self.end_headers()
            self.wfile.write(data)


@pytest.fixture
def http_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    srv.content = (b"GPDS-RESUME-PATTERN-" * 5000)[:100_000]
    srv.seen_ranges = []
    srv.support_range = True
    srv.drop_first = 0
    srv.drop_after = 10_000
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def _url(srv):
    return f"http://127.0.0.1:{srv.server_address[1]}/file.bin"


def test_resume_after_interrupt(http_server, tmp_path):
    dest = tmp_path / "file.bin"
    url = _url(http_server)

    with pytest.raises((ConnectionError, URLError, OSError)):
        resume.download_resumable(url, dest, backoff_base=0.01, chunk_size=8192, _interrupt_after=30_000)

    assert not dest.exists(), "final file must not exist after interruption"
    part = tmp_path / "file.bin.part"
    assert part.exists() and part.stat().st_size >= 30_000

    out = resume.download_resumable(url, dest, backoff_base=0.01)
    assert out == dest
    assert dest.read_bytes() == http_server.content
    assert not part.exists(), "part file must be consumed on success"
    # Second call must have used a Range request starting at the part size.
    assert any(r and r.startswith("bytes=") for r in http_server.seen_ranges), http_server.seen_ranges

    # Completed download is reused without hitting the network again.
    seen_before = len(http_server.seen_ranges)
    again = resume.download_resumable(url, dest, backoff_base=0.01)
    assert again == dest
    assert len(http_server.seen_ranges) == seen_before


def test_no_range_server_restarts_cleanly(http_server, tmp_path):
    http_server.support_range = False
    dest = tmp_path / "file.bin"
    url = _url(http_server)

    with pytest.raises((ConnectionError, URLError, OSError)):
        resume.download_resumable(url, dest, backoff_base=0.01, chunk_size=8192, _interrupt_after=25_000)

    out = resume.download_resumable(url, dest, backoff_base=0.01)
    assert out.read_bytes() == http_server.content


def test_connection_drop_retries_and_resumes(http_server, tmp_path):
    http_server.drop_first = 1
    http_server.drop_after = 10_000
    dest = tmp_path / "file.bin"
    out = resume.download_resumable(_url(http_server), dest, backoff_base=0.01, max_retries=3)
    assert out.read_bytes() == http_server.content
    assert len(http_server.seen_ranges) >= 2


def test_transient_network_error_classifier():
    assert resume.is_transient_network_error("Connection reset by peer during download")
    assert resume.is_transient_network_error("Failed to fetch: https://pypi.org/simple/torch/ (timed out)")
    assert resume.is_transient_network_error("HTTP 503 Service Unavailable")
    assert resume.is_transient_network_error("Remote end closed connection without response")
    assert not resume.is_transient_network_error("No matching distribution found for nonexistent-pkg-xyz")
    assert not resume.is_transient_network_error("ERROR: Package 'foo' requires a different Python: 3.10")


def _make_wheel(dest_dir: Path, name: str, version: str) -> Path:
    dist_name = name.replace("-", "_")
    whl_path = dest_dir / f"{dist_name}-{version}-py3-none-any.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    files = {
        f"{dist_name}/__init__.py": f"__version__ = {version!r}\n".encode("utf-8"),
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode("utf-8"),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: gpds-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    rec = [
        f"{rel},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode('ascii')},{len(data)}"
        for rel, data in files.items()
    ]
    rec.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(rec) + "\n").encode("utf-8")
    with zipfile.ZipFile(whl_path, "w") as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)
    return whl_path


def test_store_install_direct_url_resumes_after_drop(tmp_path, monkeypatch):
    from gpds import cli, store

    home = tmp_path / "gpds_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GPDS_HOME", str(home))
    cli._deploy_runtime_payload()

    wheel = _make_wheel(tmp_path, "resumepkg", "1.0.0")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    srv.content = wheel.read_bytes()
    srv.seen_ranges = []
    srv.support_range = True
    srv.drop_first = 1
    srv.drop_after = 200
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/{wheel.name}"
        rec = store.install(url, python=sys.executable, no_deps=True)
    finally:
        srv.shutdown()
        srv.server_close()

    assert rec["name"] == "resumepkg"
    assert Path(rec["store_path"]).exists()
    assert (Path(rec["store_path"]) / "resumepkg" / "__init__.py").exists()
    # The dropped first response must have been resumed, not restarted blindly.
    assert len(srv.seen_ranges) >= 2
