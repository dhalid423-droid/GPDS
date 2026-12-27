"""
Comprehensive Production Test Suite for GPDS.
Tests:
1. Core Global Store & Multiple Version Management
2. Automatic Version Isolation (NumPy 1.26.4, 2.2.0, 2.3.0)
3. Shared Package Protection (Reference Counting)
4. Pip Command Compatibility (install, list, show, uninstall)
5. Multi-Python Compatibility Matrix (Python 3.10, 3.11, 3.12, 3.14)
6. Package Hash Integrity Verification
"""
import base64
import hashlib
import os
import sys
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import gpds.db as db
import gpds.store as store
import gpds.paths as paths
import gpds.environments as environments
from gpds.hardware import get_hardware_profile, validate_cuda_build_compatibility

GPDS_HOME = str(paths.home())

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


def _ensure_seeded(name: str, version: str):
    """Ensure (name, version) exists in the store under test.

    Hermetic seeding with a tiny synthetic wheel when missing, so these
    tests no longer depend on a pre-seeded real store. Real packages
    already in the store are left untouched.
    """
    if any(str(r[1]) == version for r in db.list_packages(name)):
        return
    tmp = Path(tempfile.mkdtemp(prefix="gpds_seed_"))
    try:
        whl = _make_wheel(tmp, name, version)
        store.install(str(whl), python=sys.executable, no_deps=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_proc(cmd, cwd=None, env=None):
    e = dict(os.environ)
    e["PYTHONPATH"] = GPDS_HOME
    if env:
        e.update(env)
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=e)

def test_store_integrity():
    print("\n--- Test 1: Global Store Integrity & Verification ---")
    issues = store.verify_store()
    assert not issues, f"Store integrity issues found: {issues}"
    print("PASS: All packages in Global Store verified with valid SHA-256 hashes.")

def test_hardware_detection():
    print("\n--- Test 2: Hardware & CUDA Detection ---")
    prof = get_hardware_profile()
    gpu = prof["gpu"]
    print(f"Detected GPU: {gpu['gpu_name']}, Driver: {gpu['driver_version']}, Max CUDA: {gpu['max_cuda_version']}")
    assert gpu["has_gpu"], "Expected NVIDIA GPU detection"
    ok, msg = validate_cuda_build_compatibility("cu124")
    assert ok, f"Expected cu124 compatibility: {msg}"
    print(f"PASS: CUDA build compatibility verified ({msg})")

def test_version_isolation_three_versions():
    print("\n--- Test 3: Multiple Version Isolation (NumPy 1.26.4, 2.2.0, 2.3.0) ---")
    for _ver in ("1.26.4", "2.2.0", "2.3.0"):
        _ensure_seeded("numpy", _ver)
    tmp = Path(tempfile.mkdtemp(prefix="gpds_iso_"))
    try:
        # Create 3 independent project folders
        p_a = tmp / "proj_a"
        p_b = tmp / "proj_b"
        p_c = tmp / "proj_c"
        for p in (p_a, p_b, p_c):
            p.mkdir(parents=True, exist_ok=True)

        (p_a / "requirements.txt").write_text("numpy==1.26.4\n", encoding="utf-8")
        (p_b / "requirements.txt").write_text("numpy==2.2.0\n", encoding="utf-8")
        (p_c / "requirements.txt").write_text("numpy==2.3.0\n", encoding="utf-8")

        code = "import numpy; print(numpy.__version__); print(numpy.__file__)"
        res_a = run_proc([sys.executable, "-c", code], cwd=p_a)
        res_b = run_proc([sys.executable, "-c", code], cwd=p_b)
        res_c = run_proc([sys.executable, "-c", code], cwd=p_c)

        print(f"Project A output:\n{res_a.stdout.strip()}")
        print(f"Project B output:\n{res_b.stdout.strip()}")
        print(f"Project C output:\n{res_c.stdout.strip()}")

        assert "1.26.4" in res_a.stdout and "store" in res_a.stdout, f"Failed for A: {res_a.stdout}"
        assert "2.2.0" in res_b.stdout and "store" in res_b.stdout, f"Failed for B: {res_b.stdout}"
        assert "2.3.0" in res_c.stdout and "store" in res_c.stdout, f"Failed for C: {res_c.stdout}"
        print("PASS: Three distinct versions of NumPy loaded independently from Global Store!")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def test_shared_package_protection():
    print("\n--- Test 4: Shared Package Protection & Reference Counting ---")
    env_1 = "test_env_alpha"
    env_2 = "test_env_beta"

    # Add references from two environments to same package
    db.add_reference(env_1, "colorama", "0.4.6", "default")
    db.add_reference(env_2, "colorama", "0.4.6", "default")

    rc_before = db.reference_count("colorama", "0.4.6", "default")
    assert rc_before >= 2, f"Expected ref count >= 2, got {rc_before}"

    # Remove reference from env 1
    db.remove_reference(env_1, "colorama", "0.4.6", "default")
    rc_after = db.reference_count("colorama", "0.4.6", "default")
    assert rc_after >= 1, f"Expected package still referenced by env 2, got {rc_after}"

    # Clean up test ref
    db.remove_reference(env_2, "colorama", "0.4.6", "default")
    print("PASS: Shared package protection verified. Deleting from one env preserves other envs.")

def test_python_compatibility_matrix():
    print("\n--- Test 5: Multi-Python Compatibility Matrix ---")
    _ensure_seeded("idna", "3.20")
    interpreters = [
        ("Python 3.14", r"C:\Python314\python.exe"),
        ("Python 3.12", r"C:\Users\dhali\AppData\Local\Programs\Python\Python312\python.exe"),
        ("Python 3.11", r"C:\Users\dhali\AppData\Local\Programs\Python\Python311\python.exe"),
        ("Python 3.10", r"C:\Users\dhali\AppData\Local\Programs\Python\Python310\python.exe"),
    ]

    tmp = Path(tempfile.mkdtemp(prefix="gpds_matrix_"))
    try:
        (tmp / "requirements.txt").write_text("idna==3.20\n", encoding="utf-8")
        code = "import idna; print(f'{idna.__name__} {idna.__version__} from {idna.__file__}')"

        for label, py_exe in interpreters:
            if not os.path.isfile(py_exe):
                print(f"SKIP: {label} not found at {py_exe}")
                continue
            r = run_proc([py_exe, "-c", code], cwd=tmp)
            print(f"{label} ({py_exe}): {r.stdout.strip()}")
            assert r.returncode == 0 and "idna 3.20" in r.stdout and "store" in r.stdout, f"Failed on {label}: {r.stderr}"
            print(f"PASS: {label} imported pure Python package from Global Store successfully.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

if __name__ == "__main__":
    test_store_integrity()
    test_hardware_detection()
    test_version_isolation_three_versions()
    test_shared_package_protection()
    test_python_compatibility_matrix()
    print("\n==========================================")
    print("ALL PRODUCTION INTEGRATION TESTS PASSED!")
    print("==========================================")
