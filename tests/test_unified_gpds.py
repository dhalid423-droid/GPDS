"""
Unified GPDS Acceptance & Concurrency Test Suite (Tests 1-10 + Shims & Deduplication).
Runs against isolated disposable GPDS_HOME directories using synthetic wheels.
"""
import base64
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
# NOTE: do not purge/reimport gpds here (see test_reliability_031.py):
# all test modules must share one gpds module identity per process.

from gpds import bootstrap, cli, db, hardware, paths, project, resolver, store


def _make_wheel(
    dest_dir: Path,
    name: str,
    version: str,
    requires_dist=None,
    extra_files=None,
    tag: str = "py3-none-any",
) -> Path:
    dist_name = name.replace("-", "_")
    whl_path = dest_dir / f"{dist_name}-{version}-{tag}.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    for r in (requires_dist or []):
        meta_lines.append(f"Requires-Dist: {r}")

    wheel_lines = [
        "Wheel-Version: 1.0",
        "Generator: gpds-unified-test",
        "Root-Is-Purelib: true",
        f"Tag: {tag}",
    ]
    files = {
        f"{dist_name}/__init__.py": f"__version__ = {version!r}\n".encode("utf-8"),
        f"{dist_info}/METADATA": ("\n".join(meta_lines) + "\n").encode("utf-8"),
        f"{dist_info}/WHEEL": ("\n".join(wheel_lines) + "\n").encode("utf-8"),
    }
    for rel, content in (extra_files or {}).items():
        files[rel] = content.encode("utf-8") if isinstance(content, str) else content

    rec_lines = []
    for rel, data in files.items():
        digest_b64 = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        rec_lines.append(f"{rel},sha256={digest_b64},{len(data)}")
    rec_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(rec_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(whl_path, "w") as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)
    return whl_path


class TestUnifiedGPDS(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gpds_uni_"))
        self.gpds_home = self.tmp / "gpds_home"
        self.gpds_home.mkdir(parents=True, exist_ok=True)
        self.orig_home = os.environ.get("GPDS_HOME")
        os.environ["GPDS_HOME"] = str(self.gpds_home)
        cli._deploy_runtime_payload()
        db.connect().close()

    def tearDown(self):
        if self.orig_home is None:
            os.environ.pop("GPDS_HOME", None)
        else:
            os.environ["GPDS_HOME"] = self.orig_home
        store._rmtree_safe(self.tmp)

    def _run_py_in_project(self, proj_dir: Path, code: str):
        env = dict(os.environ)
        env["GPDS_HOME"] = str(self.gpds_home)
        env["PYTHONPATH"] = str(self.gpds_home)
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=proj_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_01_shared_installation_across_three_projects(self):
        wheels = self.tmp / "w1"
        wheels.mkdir()
        # Include a shared >512B payload file to exercise content-addressed blob storage
        payload = "SHARED_DATA_" * 100
        whl = _make_wheel(wheels, "numpy", "1.26.4", extra_files={"numpy/shared.dat": payload})

        projs = []
        for idx in range(3):
            p = self.tmp / f"proj_{idx}"
            p.mkdir()
            project.init_project(p, name=f"proj_{idx}")
            projs.append(p)
            orig = os.getcwd()
            try:
                os.chdir(p)
                rc = cli.main(["pip", "install", "--no-deps", str(whl)])
                self.assertEqual(rc, 0)
            finally:
                os.chdir(orig)

        # Stored once in store/numpy/1.26.4/... and referenced by all 3 projects
        pkg_rows = db.list_packages("numpy")
        self.assertEqual(len(pkg_rows), 1)
        self.assertGreaterEqual(db.reference_count("numpy", "1.26.4", pkg_rows[0][2]), 3)

        analytics = db.get_storage_analytics()
        self.assertEqual(analytics["project_count"], 3)
        self.assertGreater(analytics["shared_package_bytes"], 0)
        self.assertGreater(analytics["duplicate_avoided_bytes"], 0)

        # Uninstalling from Project 0 preserves Project 1 & 2
        orig = os.getcwd()
        try:
            os.chdir(projs[0])
            self.assertEqual(cli.main(["pip", "uninstall", "numpy"]), 0)
        finally:
            os.chdir(orig)
        self.assertTrue(Path(pkg_rows[0][3]).exists())
        self.assertEqual(db.reference_count("numpy", "1.26.4", pkg_rows[0][2]), 2)

    def test_02_different_versions_preserved_independently(self):
        wheels = self.tmp / "w2"
        wheels.mkdir()
        shared_blob_data = "B" * 2048
        versions = ("1.26.4", "2.2.0", "2.3.0")
        for i, ver in enumerate(versions):
            whl = _make_wheel(wheels, "numpy", ver, extra_files={"numpy/common.bin": shared_blob_data})
            proj = self.tmp / f"p_{ver}"
            proj.mkdir()
            project.init_project(proj)
            orig = os.getcwd()
            try:
                os.chdir(proj)
                self.assertEqual(cli.main(["pip", "install", "--no-deps", str(whl)]), 0)
            finally:
                os.chdir(orig)

        # All 3 versions exist simultaneously and blob deduplication saved >= 2 * 2048 bytes
        self.assertEqual(len(db.list_packages("numpy")), 3)
        analytics = db.get_storage_analytics()
        self.assertGreaterEqual(analytics["dedup_saved_bytes"], 4096)

        for ver in versions:
            proj = self.tmp / f"p_{ver}"
            r = self._run_py_in_project(proj, "import numpy; print(numpy.__version__)")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), ver)

    def test_03_ten_concurrent_processes_different_versions(self):
        wheels = self.tmp / "w3"
        wheels.mkdir()
        versions = [f"1.{i}.0" for i in range(10)]
        projs = []
        for ver in versions:
            whl = _make_wheel(wheels, "mylib", ver)
            store.install(str(whl), python=sys.executable, no_deps=True)
            p = self.tmp / f"conc_diff_{ver}"
            p.mkdir()
            (p / "gpds.toml").write_text(f'[project]\nname = "p_{ver}"\n\n[dependencies]\nmylib = "=={ver}"\n', encoding="utf-8")
            projs.append((p, ver))

        procs = []
        env_base = dict(os.environ)
        env_base["GPDS_HOME"] = str(self.gpds_home)
        env_base["PYTHONPATH"] = str(self.gpds_home)
        for p, ver in projs:
            code = (
                "import sys, time, mylib; "
                "time.sleep(0.15); "
                "print(f'{mylib.__version__}|{mylib.__file__}|{sys.pycache_prefix}')"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=p,
                env=env_base,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append((proc, ver, p))

        for proc, ver, _p in procs:
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, err)
            got_ver, got_file, pycache = out.strip().split("|", 2)
            self.assertEqual(got_ver, ver)
            self.assertIn(ver, got_file)
            self.assertIn("runtimes", pycache)

    def test_04_ten_concurrent_processes_same_version_no_duplication(self):
        wheels = self.tmp / "w4"
        wheels.mkdir()
        whl = _make_wheel(wheels, "sharedmod", "3.1.4")
        store.install(str(whl), python=sys.executable, no_deps=True)

        projs = []
        for i in range(10):
            p = self.tmp / f"conc_same_{i}"
            p.mkdir()
            (p / "requirements.txt").write_text("sharedmod==3.1.4\n", encoding="utf-8")
            projs.append(p)

        env_base = dict(os.environ)
        env_base["GPDS_HOME"] = str(self.gpds_home)
        env_base["PYTHONPATH"] = str(self.gpds_home)
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", "import sharedmod, time; time.sleep(0.1); print(sharedmod.__version__)"],
                cwd=p,
                env=env_base,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for p in projs
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, err)
            self.assertEqual(out.strip(), "3.1.4")
        self.assertEqual(len(db.list_packages("sharedmod")), 1)

    def test_05_failure_isolation_crash_does_not_affect_siblings(self):
        wheels = self.tmp / "w5"
        wheels.mkdir()
        store.install(str(_make_wheel(wheels, "fpkg", "1.0.0")), python=sys.executable, no_deps=True)
        store.install(str(_make_wheel(wheels, "fpkg", "2.0.0")), python=sys.executable, no_deps=True)

        p_a = self.tmp / "fail_a"
        p_b = self.tmp / "ok_b"
        p_a.mkdir(); p_b.mkdir()
        (p_a / "requirements.txt").write_text("fpkg==1.0.0\n", encoding="utf-8")
        (p_b / "requirements.txt").write_text("fpkg==2.0.0\n", encoding="utf-8")

        env = dict(os.environ)
        env["GPDS_HOME"] = str(self.gpds_home)
        env["PYTHONPATH"] = str(self.gpds_home)

        proc_a = subprocess.Popen([sys.executable, "-c", "import fpkg, time; time.sleep(5)"], cwd=p_a, env=env)
        proc_b = subprocess.Popen(
            [sys.executable, "-c", "import fpkg, time; time.sleep(0.6); print(fpkg.__version__)"],
            cwd=p_b,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.2)
        proc_a.kill()
        proc_a.wait()

        out_b, err_b = proc_b.communicate(timeout=15)
        self.assertEqual(proc_b.returncode, 0, err_b)
        self.assertEqual(out_b.strip(), "2.0.0")
        # Dead PID lease from killed proc_a is automatically reaped
        db.reap_dead_leases()
        self.assertEqual(len([l for l in db.list_active_leases() if l[1] == proc_a.pid]), 0)

    def test_06_07_concurrent_uninstall_and_gc_protect_active_process_leases(self):
        wheels = self.tmp / "w67"
        wheels.mkdir()
        whl = _make_wheel(wheels, "leasedpkg", "1.0.0")
        rec = store.install(str(whl), python=sys.executable, no_deps=True)
        store_dir = Path(rec["store_path"])

        proj = self.tmp / "leased_proj"
        proj.mkdir()
        (proj / "requirements.txt").write_text("leasedpkg==1.0.0\n", encoding="utf-8")

        env = dict(os.environ)
        env["GPDS_HOME"] = str(self.gpds_home)
        env["PYTHONPATH"] = str(self.gpds_home)

        ready_file = self.tmp / "ready.flag"
        stop_file = self.tmp / "stop.flag"
        # Child reports its OWN os.getpid(): when launched via a venv
        # python.exe stub, Popen.pid is the launcher stub's pid, while
        # GPDS leases are recorded under the real interpreter pid.
        code = (
            "import leasedpkg, time, pathlib, os\n"
            f"pathlib.Path({str(ready_file)!r}).write_text(str(os.getpid()))\n"
            f"while not pathlib.Path({str(stop_file)!r}).exists():\n"
            "    time.sleep(0.05)\n"
            "print(leasedpkg.__version__)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=proj, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready_file.exists(), "Child process did not start in time")

            # Active lease must exist for the child's real interpreter PID
            child_pid = int(ready_file.read_text().strip())
            leases = db.list_active_leases()
            self.assertTrue(any(l[1] == child_pid and l[3] == "leasedpkg" for l in leases))

            # Uninstall and GC MUST refuse/protect while child process holds active lease!
            self.assertEqual(cli.main(["uninstall", "leasedpkg==1.0.0"]), 1)
            pruned = store.prune_unreferenced(dry_run=False)
            self.assertEqual(pruned, [])
            self.assertTrue(store_dir.exists())
        finally:
            stop_file.write_text("1")
            out, err = proc.communicate(timeout=15)

        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(out.strip(), "1.0.0")

        # Once process exits, GC reclaims it safely
        pruned_after = store.prune_unreferenced(dry_run=False)
        self.assertEqual(len(pruned_after), 1)
        self.assertFalse(store_dir.exists())

    def test_08_native_extension_build_isolation(self):
        wheels = self.tmp / "w8"
        wheels.mkdir()
        cur_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
        tag = f"{cur_abi}-{cur_abi}-win_amd64" if os.name == "nt" else f"{cur_abi}-{cur_abi}-linux_x86_64"
        whl = _make_wheel(wheels, "natmod", "1.0.0", extra_files={"natmod/_ext.pyd": b"FAKE_PE"}, tag=tag)
        rec = store.install(str(whl), python=sys.executable, no_deps=True)
        self.assertIn(cur_abi, rec["build"])
        self.assertTrue(Path(rec["store_path"]).exists())

    def test_09_cuda_builds_treated_as_distinct_variants(self):
        wheels = self.tmp / "w9"
        wheels.mkdir()
        cur_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
        tag = f"{cur_abi}-{cur_abi}-win_amd64" if os.name == "nt" else f"{cur_abi}-{cur_abi}-linux_x86_64"
        w_cu124 = _make_wheel(wheels, "torch", "2.5.1+cu124", tag=tag)
        w_cpu = _make_wheel(wheels, "torch", "2.5.1+cpu", tag=tag)

        with mock.patch.object(hardware, "get_nvidia_gpu_info", return_value={"has_gpu": True, "max_cuda_version": "13.4", "gpu_name": "RTX 4050", "driver_version": "617.42"}):
            r1 = store.install(str(w_cu124), python=sys.executable, no_deps=True)
            r2 = store.install(str(w_cpu), python=sys.executable, no_deps=True)
            self.assertNotEqual(r1["store_path"], r2["store_path"])
            self.assertIn("cu124", r1["build"])
            self.assertIn("cpu", r2["build"])

    def test_10_crash_recovery_interrupted_install_and_gpds_run(self):
        # Create leftover .tmp_* and .trash_* directories + dead process lease
        stale_tmp = self.gpds_home / "store" / "broken" / "1.0.0" / ".tmp_crash"
        stale_tmp.mkdir(parents=True)
        (stale_tmp / "partial.py").write_text("x=1", encoding="utf-8")
        stale_cache = self.gpds_home / "cache" / "install_dead"
        stale_cache.mkdir(parents=True)
        old_ts = time.time() - 120.0
        os.utime(stale_tmp, (old_ts, old_ts))
        os.utime(stale_cache, (old_ts, old_ts))
        db.acquire_leases(999999, "dead-proj", [{"name": "broken", "version": "1.0.0", "build": "default"}])

        cleaned = store.cleanup_incomplete()
        self.assertGreaterEqual(cleaned, 2)
        self.assertEqual(db.reap_dead_leases(), 1)

        # Test gpds run end-to-end with gpds.toml -> generates gpds.lock and runs script
        wheels = self.tmp / "w10"
        wheels.mkdir()
        store.install(str(_make_wheel(wheels, "runpkg", "4.2.0")), python=sys.executable, no_deps=True)

        proj = self.tmp / "run_proj"
        proj.mkdir()
        (proj / "gpds.toml").write_text('[project]\nname = "run_proj"\n\n[dependencies]\nrunpkg = "==4.2.0"\n', encoding="utf-8")
        (proj / "main.py").write_text("import runpkg; print('RUN_OK', runpkg.__version__)\n", encoding="utf-8")

        orig = os.getcwd()
        try:
            os.chdir(proj)
            rc = cli.main(["run", "--", sys.executable, "main.py"])
            self.assertEqual(rc, 0)
            self.assertTrue((proj / "gpds.lock").is_file())
            self.assertEqual(cli.main(["storage"]), 0)
            self.assertEqual(cli.main(["leases"]), 0)
        finally:
            os.chdir(orig)

    def test_11_windows_shims_deployed_and_outside_project_native_pip_preserved(self):
        shims_dir = cli._deploy_shims()
        if os.name == "nt":
            self.assertTrue((shims_dir / "pip.cmd").is_file())
            self.assertTrue((shims_dir / "pip3.cmd").is_file())
            self.assertTrue((shims_dir / "gpds-python.cmd").is_file())
        # Outside a managed project and without integrated venv, _active_project_root is None
        from gpds import pip_hook
        empty_dir = self.tmp / "unmanaged_dir"
        empty_dir.mkdir()
        orig = os.getcwd()
        try:
            os.chdir(empty_dir)
            self.assertIsNone(pip_hook._active_project_root())
        finally:
            os.chdir(orig)


if __name__ == "__main__":
    unittest.main(verbosity=2)
