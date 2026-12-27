"""
Production-fix regression tests for GPDS pip routing.

Covers:
- Local path installs (absolute Windows paths, wheel files) must delegate
  to native pip, consistently in every path form.
- `gpds install` without --python must bind the current interpreter so the
  package is importable immediately (store-only installs are not usable).
- Console scripts of store-installed packages must be exposed in the
  target environment's scripts directory (integrated venvs).
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_GPDS = REPO_ROOT / "gpds"


def _run(cmd, cwd=None, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)


def _delegate_result(arg: str, cwd: Path) -> bool:
    """Ask the repo-source pip_hook whether a pip arg delegates to native pip."""
    code = (
        "import sys; from gpds.pip_hook import _should_delegate_to_native_pip;"
        f"print(_should_delegate_to_native_pip(None, [{arg!r}]))"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["GPDS_DISABLE"] = "1"
    env.pop("GPDS_HOME", None)
    r = _run([sys.executable, "-c", code], cwd=str(cwd), env=env)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip() == "True"


@pytest.fixture(scope="module")
def iso_home(tmp_path_factory):
    """Isolated GPDS_HOME using a fresh deployed-layout copy of the repo code."""
    home = tmp_path_factory.mktemp("GPDS_ISO_HOME")
    (home / "gpds").mkdir(parents=True, exist_ok=True)
    for p in REPO_GPDS.glob("*.py"):
        shutil.copy2(p, home / "gpds" / p.name)
    shutil.copy2(REPO_GPDS / "sitecustomize.py", home / "sitecustomize.py")
    return home


def _iso_env(home: Path):
    env = dict(os.environ)
    env["GPDS_HOME"] = str(home)
    env["PYTHONPATH"] = str(home)
    for k in ("GPDS_DISABLE", "GPDS_BYPASS_HOOK", "GPDS_FORCE_HOOK", "GPDS_ALLOW_SYSTEM_FALLBACK"):
        env.pop(k, None)
    return env


def test_delegate_absolute_windows_dir(tmp_path):
    pkg_dir = tmp_path / "local_pkg"
    pkg_dir.mkdir()
    assert _delegate_result(str(pkg_dir), tmp_path) is True


def test_no_delegate_wheel_file(tmp_path):
    # Prebuilt wheels are immutable artifacts: GPDS routes them into the
    # Global Store (store.install records wheel_sha256) in every path form.
    wheel = tmp_path / "some_pkg-1.0-py3-none-any.whl"
    wheel.write_bytes(b"")
    assert _delegate_result(str(wheel), tmp_path) is False
    assert _delegate_result(r".\some_pkg-1.0-py3-none-any.whl", tmp_path) is False


def test_delegate_absolute_source_archive(tmp_path):
    archive = tmp_path / "some_pkg-1.0.tar.gz"
    archive.write_bytes(b"")
    assert _delegate_result(str(archive), tmp_path) is True


def test_no_delegate_bare_name(tmp_path):
    # A bare distribution name is never a local path, even if a same-named
    # directory happens to exist in the cwd (pip treats it as an index name).
    (tmp_path / "requests").mkdir()
    assert _delegate_result("requests", tmp_path) is False
    assert _delegate_result("pyfiglet==1.0.4", tmp_path) is False


def test_user_scripts_dir_fallback_available():
    # On systems where the interpreter's Scripts dir is not user-writable
    # (e.g. C:\Python314\Scripts), console shims must have a user fallback.
    code = (
        "from gpds import store; p = store.user_scripts_dir();"
        "print(p)"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["GPDS_DISABLE"] = "1"
    r = _run([sys.executable, "-c", code], env=env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() and r.stdout.strip() != "None"


def test_script_shim_overwrites_readonly(tmp_path):
    # Store files are read-only blobs; copying a shim twice must not fail
    # with Permission denied on the existing read-only destination.
    store_pkg = tmp_path / "pkg" / "bin"
    store_pkg.mkdir(parents=True)
    tool = store_pkg / "tool.exe"
    tool.write_bytes(b"MZ fake v1")
    tool.chmod(0o444)
    target = tmp_path / "Scripts"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["GPDS_DISABLE"] = "1"
    code = (
        "from gpds.store import install_script_shims;"
        f"install_script_shims({str(tmp_path / 'pkg')!r}, {str(target)!r})"
    )
    r = _run([sys.executable, "-c", code], env=env)
    assert r.returncode == 0, r.stderr
    # Package updated in store: shim in target must be refreshed in place,
    # not silently diverted to the user fallback directory.
    tool.chmod(0o644)
    tool.write_bytes(b"MZ fake v2")
    tool.chmod(0o444)
    r = _run([sys.executable, "-c", code], env=env)
    assert r.returncode == 0, r.stderr
    assert (target / "tool.exe").read_bytes() == b"MZ fake v2"


def test_cli_install_binds_current_env(iso_home, tmp_path):
    env = _iso_env(iso_home)
    neutral = tmp_path / "neutral"
    neutral.mkdir(exist_ok=True)

    r = _run([sys.executable, "-m", "gpds.cli", "install", "pyfiglet==1.0.4"], cwd=str(neutral), env=env)
    assert r.returncode == 0, (r.stdout, r.stderr)

    probe = "import pyfiglet; print(pyfiglet.__file__)"
    r2 = _run([sys.executable, "-c", probe], cwd=str(neutral), env=env)
    assert r2.returncode == 0, (r2.stdout, r2.stderr)
    assert str(iso_home / "store") in r2.stdout, r2.stdout

    # `gpds update` without --python must re-bind the current env as well.
    r3 = _run([sys.executable, "-m", "gpds.cli", "update", "pyfiglet==0.8.post1"], cwd=str(neutral), env=env)
    assert r3.returncode == 0, (r3.stdout, r3.stderr)
    probe2 = "import importlib.metadata as m; print(m.version('pyfiglet'))"
    r4 = _run([sys.executable, "-c", probe2], cwd=str(neutral), env=env)
    assert r4.returncode == 0 and r4.stdout.strip() == "0.8.post1", (r4.stdout, r4.stderr)


def test_console_script_shim_in_integrated_venv(iso_home, tmp_path):
    env = _iso_env(iso_home)
    venv = tmp_path / "venv"

    clean_env = dict(os.environ)
    clean_env["GPDS_DISABLE"] = "1"
    clean_env.pop("PYTHONPATH", None)
    clean_env.pop("GPDS_HOME", None)
    r = _run([sys.executable, "-m", "venv", str(venv)], env=clean_env)
    assert r.returncode == 0, r.stderr

    r = _run([sys.executable, "-m", "gpds.cli", "integrate", str(venv)], env=env)
    assert r.returncode == 0, (r.stdout, r.stderr)

    venv_py = str(venv / "Scripts" / "python.exe") if os.name == "nt" else str(venv / "bin" / "python")
    r = _run([venv_py, "-m", "pip", "install", "qrcode==8.2"], env=env)
    assert r.returncode == 0, (r.stdout, r.stderr)

    scripts_dir = venv / "Scripts" if os.name == "nt" else venv / "bin"
    qr = scripts_dir / ("qr.exe" if os.name == "nt" else "qr")
    assert qr.exists(), f"console script shim missing: {qr} (dir: {list(scripts_dir.iterdir())[:10]})"

    r2 = _run([str(qr), "--help"], env=env)
    assert r2.returncode == 0 and "Usage" in (r2.stdout + r2.stderr)


def test_remove_shims_clears_user_fallback_dir(tmp_path):
    # Shims installed into the user fallback dir must also be removed on
    # uninstall, not only those in the primary scripts dir.
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["GPDS_DISABLE"] = "1"
    r = _run([sys.executable, "-c", "from gpds.store import user_scripts_dir; print(user_scripts_dir())"], env=env)
    assert r.returncode == 0, r.stderr
    user_dir = Path(r.stdout.strip())
    probe_name = "gpds_test_shim_probe.exe"
    user_file = user_dir / probe_name
    primary_dir = tmp_path / "Scripts"
    primary_dir.mkdir(parents=True)
    primary_file = primary_dir / probe_name
    store_pkg = tmp_path / "pkg"
    (store_pkg / "bin").mkdir(parents=True)
    (store_pkg / "bin" / probe_name).write_bytes(b"MZ")
    user_file.write_bytes(b"MZ")
    primary_file.write_bytes(b"MZ")
    # Real shims inherit the read-only attribute from store blobs; removal
    # must clear it instead of silently leaving the file behind.
    user_file.chmod(0o444)
    primary_file.chmod(0o444)
    try:
        code = (
            "from gpds.store import remove_script_shims;"
            f"remove_script_shims({str(store_pkg)!r}, {str(primary_dir)!r})"
        )
        r = _run([sys.executable, "-c", code], env=env)
        assert r.returncode == 0, r.stderr
        assert not primary_file.exists()
        assert not user_file.exists(), "fallback shim orphaned in user scripts dir"
    finally:
        try:
            user_file.chmod(0o644)
        except OSError:
            pass
        user_file.unlink(missing_ok=True)


def _make_minimal_wheel(dest_dir: Path, name: str, version: str) -> Path:
    import base64
    import hashlib
    import zipfile

    dist_name = name.replace("-", "_")
    whl_path = dest_dir / f"{dist_name}-{version}-py3-none-any.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    files = {
        f"{dist_name}/__init__.py": f"__version__ = {version!r}\n".encode("utf-8"),
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode("utf-8"),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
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


def test_cli_uninstall_force_from_project_clears_self_lease(iso_home, tmp_path):
    # Running `gpds uninstall --force` inside a project that requires the
    # package makes this very process lease it during activate(); the
    # removal must still proceed instead of refusing on its own lease.
    env = _iso_env(iso_home)
    wheel = _make_minimal_wheel(tmp_path, "gpdsforcepkg", "1.0.0")
    r = _run([sys.executable, "-m", "gpds.cli", "install", str(wheel)], env=env)
    assert r.returncode == 0, (r.stdout, r.stderr)

    proj = tmp_path / "force_proj"
    proj.mkdir()
    (proj / "requirements.txt").write_text("gpdsforcepkg==1.0.0\n", encoding="utf-8")
    r = _run(
        [sys.executable, "-m", "gpds.cli", "uninstall", "gpdsforcepkg==1.0.0", "--force"],
        cwd=str(proj),
        env=env,
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "Removed gpdsforcepkg" in (r.stdout + r.stderr)
    assert not (iso_home / "store" / "gpdsforcepkg").exists()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
