"""
Pip Workflow Tests for GPDS.
Tests:
- pip install
- pip list
- pip show
- pip uninstall
"""
import os
import sys
import tempfile
import subprocess
import shutil
from pathlib import Path

import gpds.paths as paths
import gpds.db as db

GPDS_HOME = str(paths.home())

def run_pip(args, cwd=None):
    e = dict(os.environ)
    e["PYTHONPATH"] = GPDS_HOME
    cmd = [sys.executable, "-m", "pip"] + args
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=e)

def test_pip_lifecycle():
    print("\n--- Test: Pip Commands Lifecycle (install, list, show, uninstall) ---")
    tmp = Path(tempfile.mkdtemp(prefix="gpds_pip_test_"))
    try:
        # GPDS-managed project (requirements.txt present before install):
        # pip routes into the Global Store. pyfiglet is used because it is
        # not a dependency of the test venv (colorama already-satisfied
        # made the old version of this test environment-dependent).
        (tmp / "requirements.txt").write_text("pyfiglet==1.0.4\n", encoding="utf-8")

        # 1. pip install pyfiglet==1.0.4 -> GPDS store
        r_inst = run_pip(["install", "pyfiglet==1.0.4"], cwd=tmp)
        print("pip install output:\n", r_inst.stdout.strip())
        assert r_inst.returncode == 0, f"pip install failed: {r_inst.stdout} {r_inst.stderr}"
        assert "GPDS: Successfully installed pyfiglet" in r_inst.stdout, "Expected GPDS store install"
        assert "store" in r_inst.stdout.lower(), "Expected store path in pip install output"

        # 2. pip show pyfiglet -> Location inside the store
        r_show = run_pip(["show", "pyfiglet"], cwd=tmp)
        print("pip show output:\n", r_show.stdout.strip())
        assert r_show.returncode == 0, f"pip show failed: {r_show.stderr}"
        assert "Name: pyfiglet" in r_show.stdout, "Expected Name: pyfiglet in pip show"
        assert "store" in r_show.stdout.lower(), "Expected store Location in pip show"

        # 3. pip list
        r_list = run_pip(["list"], cwd=tmp)
        print("pip list contains pyfiglet:", "pyfiglet" in r_list.stdout.lower())
        assert "pyfiglet" in r_list.stdout.lower(), "Expected pyfiglet in pip list"

        # 4. pip uninstall pyfiglet -> project unbind
        r_un = run_pip(["uninstall", "-y", "pyfiglet"], cwd=tmp)
        print("pip uninstall output:\n", r_un.stdout.strip())
        assert r_un.returncode == 0, f"pip uninstall failed: {r_un.stdout} {r_un.stderr}"
        assert "Successfully uninstalled" in r_un.stdout or "Unbound" in r_un.stdout

        print("PASS: Pip lifecycle test completed successfully.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

if __name__ == "__main__":
    test_pip_lifecycle()
