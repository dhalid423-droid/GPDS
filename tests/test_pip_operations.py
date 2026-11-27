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
        # 1. pip install colorama==0.4.6
        r_inst = run_pip(["install", "colorama==0.4.6"], cwd=tmp)
        print("pip install output:\n", r_inst.stdout.strip())
        assert r_inst.returncode == 0, f"pip install failed: {r_inst.stderr}"
        assert "Successfully installed" in r_inst.stdout, "Expected successful install message"

        # 2. pip show colorama
        (tmp / "requirements.txt").write_text("colorama==0.4.6\n", encoding="utf-8")
        r_show = run_pip(["show", "colorama"], cwd=tmp)
        print("pip show output:\n", r_show.stdout.strip())
        assert r_show.returncode == 0, f"pip show failed: {r_show.stderr}"
        assert "Name: colorama" in r_show.stdout, "Expected Name: colorama in pip show"

        # 3. pip list
        r_list = run_pip(["list"], cwd=tmp)
        print("pip list contains colorama:", "colorama" in r_list.stdout.lower())
        assert "colorama" in r_list.stdout.lower(), "Expected colorama in pip list"

        # 4. pip uninstall colorama
        r_un = run_pip(["uninstall", "-y", "colorama"], cwd=tmp)
        print("pip uninstall output:\n", r_un.stdout.strip())
        assert r_un.returncode == 0, f"pip uninstall failed: {r_un.stderr}"
        assert "Successfully uninstalled" in r_un.stdout or "Unbound" in r_un.stdout

        print("PASS: Pip lifecycle test completed successfully.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

if __name__ == "__main__":
    test_pip_lifecycle()
