"""
Tests for zero-init global pip routing, transitive store-hit reuse,
and reusing global GPDS packages inside venvs (`gpds venv` / `integrate --from-global`).
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_GPDS = REPO_ROOT / "gpds"


def _make_wheel(dest_dir: Path, name: str, version: str, requires=None, py_req=None, tag="py3-none-any") -> Path:
    dist_name = name.replace("-", "_")
    whl = dest_dir / f"{dist_name}-{version}-{tag}.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    if py_req:
        meta_lines.append(f"Requires-Python: {py_req}")
    for req in (requires or []):
        meta_lines.append(f"Requires-Dist: {req}")
    files = {
        f"{dist_name}/__init__.py": f"__version__ = {version!r}\n".encode("utf-8"),
        f"{dist_info}/METADATA": ("\n".join(meta_lines) + "\n").encode("utf-8"),
        f"{dist_info}/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n".encode("utf-8"),
    }
    rec = [
        f"{rel},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode('ascii')},{len(data)}"
        for rel, data in files.items()
    ]
    rec.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(rec) + "\n").encode("utf-8")
    with zipfile.ZipFile(whl, "w") as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)
    return whl


def _fresh_home(tmp_path: Path) -> Path:
    home = tmp_path / "gpds_home"
    (home / "gpds").mkdir(parents=True, exist_ok=True)
    for p in REPO_GPDS.glob("*.py"):
        shutil.copy2(p, home / "gpds" / p.name)
    shutil.copy2(REPO_GPDS / "sitecustomize.py", home / "sitecustomize.py")
    return home


def _env(home: Path, with_pythonpath: bool = True):
    env = dict(os.environ)
    env["GPDS_HOME"] = str(home)
    env["GPDS_NO_GLOBAL_ENV"] = "1"
    if with_pythonpath:
        env["PYTHONPATH"] = str(home)
    else:
        env.pop("PYTHONPATH", None)
    for k in ("GPDS_DISABLE", "GPDS_BYPASS_HOOK", "GPDS_FORCE_HOOK", "GPDS_GLOBAL_PIP"):
        env.pop(k, None)
    return env


def test_zero_init_global_pip_routing_and_self_upgrade_guard(tmp_path):
    home = _fresh_home(tmp_path)
    (home / "config.json").write_text(json.dumps({"global_pip": True}), encoding="utf-8")
    empty_dir = tmp_path / "empty_no_manifest"
    empty_dir.mkdir()
    whl = _make_wheel(tmp_path, "gpdsglobaldemo", "1.0.0")

    r = subprocess.run(
        [sys.executable, "-m", "pip", "install", str(whl)],
        cwd=str(empty_dir), env=_env(home), capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert (home / "store" / "gpdsglobaldemo" / "1.0.0").is_dir()

    r2 = subprocess.run(
        [sys.executable, "-c", "import gpdsglobaldemo; print(gpdsglobaldemo.__file__)"],
        cwd=str(empty_dir), env=_env(home), capture_output=True, text=True, timeout=60,
    )
    assert r2.returncode == 0, (r2.stdout, r2.stderr)
    assert str(home / "store") in r2.stdout, r2.stdout

    # Pip self-upgrade must be left to native pip
    check_code = (
        "from gpds.pip_hook import _is_pip_self_upgrade; "
        "assert _is_pip_self_upgrade(['--upgrade', 'pip']) is True; "
        "assert _is_pip_self_upgrade(['pip==24.0']) is True; "
        "assert _is_pip_self_upgrade(['requests']) is False"
    )
    r3 = subprocess.run([sys.executable, "-c", check_code], env=_env(home), capture_output=True, text=True, timeout=30)
    assert r3.returncode == 0, (r3.stdout, r3.stderr)


def test_transitive_store_hit_skips_subprocess(tmp_path):
    home = _fresh_home(tmp_path)
    child = _make_wheel(tmp_path, "gpdshit-child", "2.0.0")
    parent = _make_wheel(tmp_path, "gpdshit-parent", "1.0.0", requires=["gpdshit-child==2.0.0"])

    # Populate store with both wheels
    for whl in (child, parent):
        r = subprocess.run(
            [sys.executable, "-m", "gpds.cli", "install", "--no-deps", str(whl)],
            env=_env(home), capture_output=True, text=True, timeout=120,
        )
        assert r.returncode == 0, (r.stdout, r.stderr)

    # Normal pinned install (no --offline, no --no-deps) must hit store with zero run_cmd calls
    code = (
        "from gpds import store; "
        "store.run_cmd = lambda *a, **kw: (_ for _ in ()).throw(AssertionError('run_cmd should not be called')); "
        "rec = store.install(['gpdshit-parent==1.0.0']); "
        "names = sorted(x['name'] for x in rec['installed_all']); "
        "assert names == ['gpdshit-child', 'gpdshit-parent'], names"
    )
    r2 = subprocess.run([sys.executable, "-c", code], env=_env(home), capture_output=True, text=True, timeout=60)
    assert r2.returncode == 0, (r2.stdout, r2.stderr)


def test_gpds_venv_reuses_global_packages_without_pythonpath(tmp_path):
    home = _fresh_home(tmp_path)
    whl = _make_wheel(tmp_path, "gpdsvenvshare", "3.1.0")
    incompat = _make_wheel(tmp_path, "gpdsoldabi", "1.0.0", tag="cp27-cp27m-win_amd64")

    # Install compatible package into base interpreter's GPDS bindings
    r = subprocess.run(
        [sys.executable, "-m", "gpds.cli", "install", str(whl)],
        env=_env(home), capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == 0, (r.stdout, r.stderr)

    # Record an incompatible ABI package in base env bindings to confirm filtering works
    seed_code = (
        "from pathlib import Path; import zipfile; "
        "from gpds import db, paths; "
        f"sp = paths.store_root() / 'gpdsoldabi' / '1.0.0' / 'cp27'; sp.mkdir(parents=True, exist_ok=True); "
        f"zf = zipfile.ZipFile({str(incompat)!r}); zf.extractall(sp); zf.close(); "
        "import sys; eid = db.resolve_env_id(sys.executable); "
        "db.bind_env_packages_batch(eid, [{'name': 'gpdsoldabi', 'version': '1.0.0', 'build': 'cp27', 'store_path': str(sp)}])"
    )
    rs = subprocess.run([sys.executable, "-c", seed_code], env=_env(home), capture_output=True, text=True, timeout=30)
    assert rs.returncode == 0, (rs.stdout, rs.stderr)

    venv_dir = tmp_path / "myvenv"
    rv = subprocess.run(
        [sys.executable, "-m", "gpds.cli", "venv", str(venv_dir), "--from-global"],
        env=_env(home), capture_output=True, text=True, timeout=180,
    )
    assert rv.returncode == 0, (rv.stdout, rv.stderr)
    assert "Skipped" not in rv.stdout or "gpdsoldabi" in rv.stdout
    assert "gpdsoldabi" in rv.stdout, rv.stdout

    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    # Import strictly via gpds.pth — NO PYTHONPATH!
    ri = subprocess.run(
        [str(venv_py), "-c", "import gpdsvenvshare; print(gpdsvenvshare.__file__)"],
        cwd=str(tmp_path), env=_env(home, with_pythonpath=False), capture_output=True, text=True, timeout=60,
    )
    assert ri.returncode == 0, (ri.stdout, ri.stderr)
    assert str(home / "store") in ri.stdout, ri.stdout
    assert not (venv_dir / "Lib" / "site-packages" / "gpdsvenvshare").exists()
