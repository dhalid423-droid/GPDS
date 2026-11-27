import os, sys, subprocess, shutil, tempfile
from pathlib import Path

GPDS_HOME = os.environ.get("GPDS_HOME", os.path.join(os.environ.get("LOCALAPPDATA"), "GPDS"))
PYTHONPATH = GPDS_HOME
BASE_PY = sys.executable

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
    r = run([str(venv/"Scripts"/"python.exe"), "-c", "import sys; print([p for p in sys.path if 'GPDS' in p])"])
    print(r.stdout)
    assert "GPDS" in r.stdout, "GPDS not on venv sys.path"
    print("PASS: venv integration")

def test_version_isolation():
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