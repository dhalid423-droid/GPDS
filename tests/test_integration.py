import base64, hashlib, os, sys, subprocess, shutil, tempfile, zipfile
from pathlib import Path

GPDS_HOME = os.environ.get("GPDS_HOME", os.path.join(os.environ.get("LOCALAPPDATA"), "GPDS"))
PYTHONPATH = GPDS_HOME
BASE_PY = sys.executable

def _make_wheel(dest_dir, name, version):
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


def _ensure_seeded(name, version):
    """Hermetic seeding: install a tiny synthetic wheel when the requested
    (name, version) is not already in the store under test. Existing real
    packages are left untouched (checked via `gpds list`)."""
    r = run([sys.executable, "-m", "gpds.cli", "list", name])
    if version in r.stdout:
        return
    tmp = Path(tempfile.mkdtemp(prefix="gpds_seed_"))
    try:
        whl = _make_wheel(tmp, name, version)
        r = run([sys.executable, "-m", "gpds.cli", "install", str(whl)])
        assert r.returncode == 0, (r.stdout, r.stderr)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run(cmd, cwd=None, env=None):
    e = dict(os.environ)
    e["PYTHONPATH"] = PYTHONPATH
    if env: e.update(env)
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=e)

def test_pip_integration():
    d = Path(tempfile.mkdtemp())
    (d/"requirements.txt").write_text("idna\n")
    r = run([BASE_PY, "-m", "pip", "install", "idna"], cwd=d)
    print("PIP STDOUT:", r.stdout[-200:])
    print("PIP STDERR:", r.stderr[-200:])
    # store should contain idna
    store = Path(GPDS_HOME)/"store"/"idna"
    assert store.exists(), "idna not in store"
    print("PASS: pip integration (idna in store)")

def test_venv_integration():
    d = Path(tempfile.mkdtemp())
    venv = d/"venv"
    run([BASE_PY, "-m", "venv", str(venv)])
    r = run([str(venv/"Scripts"/"python.exe"), "-c", "import sys; print([p for p in sys.path if 'gpds' in p.lower()])"])
    print(r.stdout)
    assert "gpds" in r.stdout.lower(), "GPDS not on venv sys.path"
    print("PASS: venv integration")

def test_version_isolation():
    _ensure_seeded("numpy", "1.26.4")
    _ensure_seeded("numpy", "2.2.0")
    base = Path(tempfile.mkdtemp())
    # venv A
    venv_a = base/"venv_a"; venv_b = base/"venv_b"
    run([BASE_PY, "-m", "venv", str(venv_a)])
    run([BASE_PY, "-m", "venv", str(venv_b)])
    proj_a = base/"proj_a"; proj_b = base/"proj_b"
    proj_a.mkdir(); proj_b.mkdir()
    (proj_a/"requirements.txt").write_text("numpy==1.26.4\n")
    (proj_b/"requirements.txt").write_text("numpy==2.2.0\n")
    r_a = run([str(venv_a/"Scripts"/"python.exe"), "-c", "import numpy; print(numpy.__version__); print(numpy.__file__)"], cwd=proj_a)
    r_b = run([str(venv_b/"Scripts"/"python.exe"), "-c", "import numpy; print(numpy.__version__); print(numpy.__file__)"], cwd=proj_b)
    print("A:", r_a.stdout.strip())
    print("B:", r_b.stdout.strip())
    assert "1.26.4" in r_a.stdout and "store" in r_a.stdout and "numpy" in r_a.stdout
    assert "2.2.0" in r_b.stdout and "store" in r_b.stdout and "numpy" in r_b.stdout
    print("PASS: version isolation")

if __name__ == "__main__":
    test_pip_integration()
    test_venv_integration()
    test_version_isolation()
    print("ALL TESTS PASSED")