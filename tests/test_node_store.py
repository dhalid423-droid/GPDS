"""
GPDS Node store tests.

Covers:
- `gpds node install` from an existing package-lock.json: tarballs are
  downloaded once into the GPDS node store and project node_modules is
  materialized from the store (junctions for flat layouts).
- A second project reuses the same store entries without re-downloading.
- Nested (conflicting) dependency layouts fall back to hardlink
  materialization so nested node_modules resolve correctly.
- Package bin entries get .bin shims.
- Integrity mismatches are rejected.
"""
import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_GPDS = REPO_ROOT / "gpds"


def _make_tarball(dest_dir: Path, name: str, version: str, files: dict, bin_map=None) -> Path:
    dist_name = name.replace("/", "_").replace("@", "")
    whl = dest_dir / f"{dist_name}-{version}.tgz"
    pkg_json = {"name": name, "version": version, "main": "index.js"}
    if bin_map:
        pkg_json["bin"] = bin_map
    entries = {"package/package.json": json.dumps(pkg_json).encode("utf-8")}
    for rel, content in files.items():
        entries[f"package/{rel}"] = content.encode("utf-8") if isinstance(content, str) else content
    with tarfile.open(whl, "w:gz") as tf:
        for rel, data in entries.items():
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return whl


def _integrity(path: Path) -> str:
    digest = hashlib.sha512(path.read_bytes()).digest()
    return "sha512-" + base64.b64encode(digest).decode("ascii")


class _TarballHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        srv = self.server
        srv.requests.append(self.path)
        data = srv.files.get(Path(self.path).name)
        if data is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def iso_home(tmp_path_factory):
    home = tmp_path_factory.mktemp("GPDS_NODE_HOME")
    (home / "gpds").mkdir(parents=True, exist_ok=True)
    for p in REPO_GPDS.glob("*.py"):
        shutil.copy2(p, home / "gpds" / p.name)
    shutil.copy2(REPO_GPDS / "sitecustomize.py", home / "sitecustomize.py")
    return home


@pytest.fixture(scope="module")
def registry(tmp_path_factory):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TarballHandler)
    srv.files = {}
    srv.requests = []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def _serve(reg, whl: Path) -> str:
    reg.files[whl.name] = whl.read_bytes()
    return f"http://127.0.0.1:{reg.server_address[1]}/{whl.name}"


def _env(home: Path):
    env = dict(os.environ)
    env["GPDS_HOME"] = str(home)
    env["PYTHONPATH"] = str(home)
    for k in ("GPDS_DISABLE", "GPDS_BYPASS_HOOK", "GPDS_NO_RESUME"):
        env.pop(k, None)
    return env


def _run_gpds_node(home: Path, cwd: Path):
    return subprocess.run(
        [sys.executable, "-m", "gpds.cli", "node", "install"],
        cwd=str(cwd), env=_env(home), capture_output=True, text=True, timeout=300,
    )


def _write_lock(project: Path, packages: dict):
    lock = {
        "name": "demo",
        "version": "1.0.0",
        "lockfileVersion": 3,
        "requires": True,
        "packages": {"": {"name": "demo", "version": "1.0.0"}, **packages},
    }
    (project / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    (project / "package.json").write_text(
        json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8")


def _node_require(cwd: Path, expr: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    return subprocess.run(
        [node, "-e", expr], cwd=str(cwd), capture_output=True, text=True, timeout=60)


def test_flat_materialize_and_store_reuse(iso_home, registry, tmp_path):
    wheels = tmp_path / "tarballs"; wheels.mkdir(exist_ok=True)
    foo = _make_tarball(wheels, "foo", "1.0.0", {"index.js": "module.exports = () => 'foo-1';\n"})
    bar = _make_tarball(wheels, "bar", "2.0.0", {"index.js": "module.exports = () => 'bar-2';\n"})
    pkgs = {
        "node_modules/foo": {"version": "1.0.0", "resolved": _serve(registry, foo), "integrity": _integrity(foo)},
        "node_modules/bar": {"version": "2.0.0", "resolved": _serve(registry, bar), "integrity": _integrity(bar)},
    }

    proj1 = tmp_path / "proj1"; proj1.mkdir()
    _write_lock(proj1, pkgs)
    r = _run_gpds_node(iso_home, proj1)
    assert r.returncode == 0, (r.stdout, r.stderr)

    # Store entries exist in GPDS node store
    assert (iso_home / "store" / "node" / "foo" / "1.0.0" / "package.json").exists()
    assert (iso_home / "store" / "node" / "bar" / "2.0.0" / "index.js").exists()

    # node_modules materialized and resolvable by node itself
    assert (proj1 / "node_modules" / "foo" / "index.js").exists()
    out = _node_require(proj1, "console.log(require('foo')() + '/' + require('bar')())")
    assert out.returncode == 0 and out.stdout.strip() == "foo-1/bar-2", (out.stdout, out.stderr)

    foo_gets = registry.requests.count(f"/{foo.name}")
    assert foo_gets == 1

    # Second project reuses the store: no re-download of the same tarball.
    proj2 = tmp_path / "proj2"; proj2.mkdir()
    _write_lock(proj2, pkgs)
    r2 = _run_gpds_node(iso_home, proj2)
    assert r2.returncode == 0, (r2.stdout, r2.stderr)
    assert registry.requests.count(f"/{foo.name}") == foo_gets
    out2 = _node_require(proj2, "console.log(require('foo')())")
    assert out2.returncode == 0 and out2.stdout.strip() == "foo-1"


def test_nested_conflict_hardlink_fallback(iso_home, registry, tmp_path):
    wheels = tmp_path / "tarballs2"; wheels.mkdir(exist_ok=True)
    bar1 = _make_tarball(wheels, "bar", "1.0.0", {"index.js": "module.exports = 'bar-1';\n"})
    bar2 = _make_tarball(wheels, "bar", "2.0.0", {"index.js": "module.exports = 'bar-2';\n"})
    foo = _make_tarball(wheels, "foo", "1.0.0", {"index.js": "module.exports = require('bar');\n"})
    pkgs = {
        "node_modules/foo": {"version": "1.0.0", "resolved": _serve(registry, foo), "integrity": _integrity(foo)},
        "node_modules/foo/node_modules/bar": {"version": "1.0.0", "resolved": _serve(registry, bar1), "integrity": _integrity(bar1)},
        "node_modules/bar": {"version": "2.0.0", "resolved": _serve(registry, bar2), "integrity": _integrity(bar2)},
    }
    proj = tmp_path / "proj_nested"; proj.mkdir()
    _write_lock(proj, pkgs)
    r = _run_gpds_node(iso_home, proj)
    assert r.returncode == 0, (r.stdout, r.stderr)

    assert (proj / "node_modules" / "bar" / "index.js").read_text().strip() == "module.exports = 'bar-2';"
    assert (proj / "node_modules" / "foo" / "node_modules" / "bar" / "index.js").exists()
    out = _node_require(proj, "console.log(require('foo'))")
    assert out.returncode == 0 and out.stdout.strip() == "bar-1", (out.stdout, out.stderr)
    out2 = _node_require(proj, "console.log(require('bar'))")
    assert out2.returncode == 0 and out2.stdout.strip() == "bar-2", (out2.stdout, out2.stderr)


def test_bin_shim_created(iso_home, registry, tmp_path):
    wheels = tmp_path / "tarballs3"; wheels.mkdir(exist_ok=True)
    cli_pkg = _make_tarball(
        wheels, "cli-pkg", "1.2.3",
        {"index.js": "module.exports = 1;\n", "bin/cli.js": "#!/usr/bin/env node\nconsole.log('cli-hello');\n"},
        bin_map={"cli-pkg": "bin/cli.js"},
    )
    pkgs = {
        "node_modules/cli-pkg": {"version": "1.2.3", "resolved": _serve(registry, cli_pkg), "integrity": _integrity(cli_pkg)},
    }
    proj = tmp_path / "proj_bin"; proj.mkdir()
    _write_lock(proj, pkgs)
    r = _run_gpds_node(iso_home, proj)
    assert r.returncode == 0, (r.stdout, r.stderr)

    bin_dir = proj / "node_modules" / ".bin"
    if os.name == "nt":
        shim = bin_dir / "cli-pkg.cmd"
        assert shim.exists(), list(bin_dir.iterdir()) if bin_dir.exists() else "no .bin dir"
        node = shutil.which("node")
        if node:
            out = subprocess.run(["cmd", "/c", str(shim)], cwd=str(proj), capture_output=True, text=True, timeout=60)
            assert "cli-hello" in out.stdout, (out.stdout, out.stderr)
    else:
        assert (bin_dir / "cli-pkg").exists()


def test_npm_prefix_isolation(iso_home, tmp_path):
    """npm must operate on the child project, never an ancestor package.json."""
    if not shutil.which("npm"):
        pytest.skip("npm not available")
    parent = tmp_path / "parent"; parent.mkdir()
    (parent / "package.json").write_text(
        json.dumps({"name": "parent", "version": "1.0.0", "dependencies": {"n8n": "*"}}), encoding="utf-8")
    proj = parent / "child"; proj.mkdir()

    r = subprocess.run(
        [sys.executable, "-m", "gpds.cli", "node", "install", "is-odd@3.0.1"],
        cwd=str(proj), env=_env(iso_home), capture_output=True, text=True, timeout=300,
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert (proj / "package-lock.json").is_file()
    assert (proj / "node_modules" / "is-odd" / "index.js").exists()
    parent_pkg = json.loads((parent / "package.json").read_text(encoding="utf-8"))
    assert "is-odd" not in (parent_pkg.get("dependencies") or {}), "npm polluted the parent project"


def test_integrity_mismatch_rejected(iso_home, registry, tmp_path):
    wheels = tmp_path / "tarballs4"; wheels.mkdir(exist_ok=True)
    foo = _make_tarball(wheels, "foo", "9.9.9", {"index.js": "x\n"})
    pkgs = {
        "node_modules/foo": {"version": "9.9.9", "resolved": _serve(registry, foo), "integrity": "sha512-DEADBEEFwrong"},
    }
    proj = tmp_path / "proj_bad"; proj.mkdir()
    _write_lock(proj, pkgs)
    r = _run_gpds_node(iso_home, proj)
    assert r.returncode != 0, (r.stdout, r.stderr)
    assert not (iso_home / "store" / "node" / "foo" / "9.9.9" / "package.json").exists()


def _fresh_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "gpds").mkdir(parents=True, exist_ok=True)
    for p in REPO_GPDS.glob("*.py"):
        shutil.copy2(p, home / "gpds" / p.name)
    shutil.copy2(REPO_GPDS / "sitecustomize.py", home / "sitecustomize.py")
    return home


def _run_cli(home: Path, cwd: Path, *args: str):
    env = _env(home)
    env["GPDS_NO_GLOBAL_ENV"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "gpds.cli", *args],
        cwd=str(cwd), env=env, capture_output=True, text=True, timeout=300,
    )


def test_node_refs_protection_prune_verify_and_storage(registry, tmp_path):
    home = _fresh_home(tmp_path)
    wheels = tmp_path / "tarballs_mgr"; wheels.mkdir()
    shared = _make_tarball(wheels, "shared-pkg", "1.0.0", {"index.js": "module.exports = 's';\n"})
    only_one = _make_tarball(wheels, "solo-pkg", "2.0.0", {"index.js": "module.exports = 'o';\n"})

    p1 = tmp_path / "p1"; p1.mkdir()
    _write_lock(p1, {
        "node_modules/shared-pkg": {"version": "1.0.0", "resolved": _serve(registry, shared), "integrity": _integrity(shared)},
        "node_modules/solo-pkg": {"version": "2.0.0", "resolved": _serve(registry, only_one), "integrity": _integrity(only_one)},
    })
    p2 = tmp_path / "p2"; p2.mkdir()
    _write_lock(p2, {
        "node_modules/shared-pkg": {"version": "1.0.0", "resolved": _serve(registry, shared), "integrity": _integrity(shared)},
    })

    assert _run_cli(home, p1, "node", "install").returncode == 0
    assert _run_cli(home, p2, "node", "install").returncode == 0

    r_list = _run_cli(home, p1, "node", "list")
    assert r_list.returncode == 0, r_list.stderr
    assert "shared-pkg@1.0.0 refs=2" in r_list.stdout, r_list.stdout
    assert "solo-pkg@2.0.0 refs=1" in r_list.stdout, r_list.stdout

    # Reference protection blocks uninstalling referenced packages
    r_refuse = _run_cli(home, p1, "node", "uninstall", "shared-pkg@1.0.0")
    assert r_refuse.returncode != 0
    assert "referenced by 2 project(s)" in r_refuse.stderr, r_refuse.stderr

    # Storage & unified check/verify include Node store
    r_store = _run_cli(home, p1, "storage")
    assert r_store.returncode == 0 and "Node Store:" in r_store.stdout, r_store.stdout
    assert _run_cli(home, p1, "node", "storage").returncode == 0
    assert _run_cli(home, p1, "check").returncode == 0
    r_ver = _run_cli(home, p1, "verify", "--full")
    assert r_ver.returncode == 0 and "Node: 2 verified" in r_ver.stdout, (r_ver.stdout, r_ver.stderr)

    # Re-installing p1 without solo-pkg drops p1's reference to solo-pkg
    _write_lock(p1, {
        "node_modules/shared-pkg": {"version": "1.0.0", "resolved": _serve(registry, shared), "integrity": _integrity(shared)},
    })
    assert _run_cli(home, p1, "node", "install").returncode == 0
    # Store entry for shared-pkg must still be intact after managed junction cleanup
    assert (home / "store" / "node" / "shared-pkg" / "1.0.0" / "index.js").is_file()

    r_dry = _run_cli(home, p1, "node", "prune", "--dry-run")
    assert r_dry.returncode == 0 and "Would remove: solo-pkg@2.0.0" in r_dry.stdout, r_dry.stdout
    assert (home / "store" / "node" / "solo-pkg" / "2.0.0").is_dir()

    r_prune = _run_cli(home, p1, "prune", "--node-only")
    assert r_prune.returncode == 0 and "solo-pkg@2.0.0" in r_prune.stdout, r_prune.stdout
    assert not (home / "store" / "node" / "solo-pkg" / "2.0.0").exists()
    assert (home / "store" / "node" / "shared-pkg" / "1.0.0" / "index.js").is_file()

    # Tampering is detected by `gpds node verify --full`
    tamper = home / "store" / "node" / "shared-pkg" / "1.0.0" / "index.js"
    tamper.write_text("tampered\n", encoding="utf-8")
    r_bad = _run_cli(home, p1, "node", "verify", "--full")
    assert r_bad.returncode != 0 and "hash mismatch" in r_bad.stdout, (r_bad.stdout, r_bad.stderr)


def test_scoped_package_and_optional_os_filter(registry, tmp_path):
    home = _fresh_home(tmp_path)
    wheels = tmp_path / "tarballs_scoped"; wheels.mkdir()
    scoped = _make_tarball(wheels, "@demo/hello", "1.2.0", {"index.js": "module.exports = 'scoped-ok';\n"})
    other_os = "win32" if sys.platform != "win32" else "darwin"
    proj = tmp_path / "proj_scoped"; proj.mkdir()
    _write_lock(proj, {
        "node_modules/@demo/hello": {"version": "1.2.0", "resolved": _serve(registry, scoped), "integrity": _integrity(scoped)},
        "node_modules/platform-skip": {"version": "9.0.0", "optional": True, "os": [other_os], "resolved": "http://127.0.0.1:1/never.tgz"},
    })
    r = _run_cli(home, proj, "node", "install")
    assert r.returncode == 0, (r.stdout, r.stderr)
    out = _node_require(proj, "console.log(require('@demo/hello'))")
    assert out.returncode == 0 and out.stdout.strip() == "scoped-ok", (out.stdout, out.stderr)
    assert not (proj / "node_modules" / "platform-skip").exists()


def test_node_npm_shim_router_and_install_repo(registry, tmp_path):
    home = _fresh_home(tmp_path)
    wheels = tmp_path / "tarballs_shim"; wheels.mkdir()
    pkg = _make_tarball(wheels, "shim-pkg", "1.0.0", {"index.js": "module.exports = 'via-shim';\n"})
    proj = tmp_path / "repo"; proj.mkdir()
    _write_lock(proj, {
        "node_modules/shim-pkg": {"version": "1.0.0", "resolved": _serve(registry, pkg), "integrity": _integrity(pkg)},
    })

    # `gpds node npm install` routes lockfile install through GPDS store
    r = _run_cli(home, proj, "node", "npm", "install")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert (home / "store" / "node" / "shim-pkg" / "1.0.0" / "package.json").is_file()
    out = _node_require(proj, "console.log(require('shim-pkg'))")
    assert out.returncode == 0 and out.stdout.strip() == "via-shim"

    # `gpds node npm -v` delegates cleanly to real npm when available
    if shutil.which("npm"):
        rv = _run_cli(home, proj, "node", "npm", "-v")
        assert rv.returncode == 0 and rv.stdout.strip(), (rv.stdout, rv.stderr)

    # `gpds install-repo` detects both Node and Python (here empty requirements.txt)
    (proj / "requirements.txt").write_text("# no py deps\n", encoding="utf-8")
    r_repo = _run_cli(home, proj, "install-repo")
    assert r_repo.returncode == 0, (r_repo.stdout, r_repo.stderr)
    assert "GPDS Node Install" in r_repo.stdout and "GPDS node:" in r_repo.stdout


def test_ps_profile_hook_idempotent_and_preserves_content(tmp_path):
    prof = tmp_path / "Microsoft.PowerShell_profile.ps1"
    existing = "# existing user config\n$env:MY_CUSTOM_VAR = 'keep-me'\n"
    prof.write_text(existing, encoding="utf-8")

    code = (
        "from pathlib import Path; "
        "from gpds import cli; "
        f"prof = Path({str(prof)!r}); "
        "cli._install_ps_profile_hook([prof]); "
        "a1 = prof.read_text(encoding='utf-8'); "
        "assert \"$env:MY_CUSTOM_VAR = 'keep-me'\" in a1; "
        "assert a1.count(cli._PS_HOOK_START) == 1; "
        "cli._install_ps_profile_hook([prof]); "
        "assert prof.read_text(encoding='utf-8') == a1; "
        "cli._remove_ps_profile_hook([prof]); "
        "a2 = prof.read_text(encoding='utf-8'); "
        "assert \"$env:MY_CUSTOM_VAR = 'keep-me'\" in a2; "
        "assert cli._PS_HOOK_START not in a2"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["GPDS_BYPASS_HOOK"] = "1"
    env["GPDS_DISABLE"] = "1"
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, (r.stdout, r.stderr)
