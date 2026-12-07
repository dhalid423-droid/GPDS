"""
GPDS 0.3.0 Reliability & Concurrency Stress Test Suite.
Tests:
- BUG 1: PID reuse protection (process_start_time), atomic lease vs GC coordination
- BUG 2: Active install transaction protection during cleanup_incomplete()
- BUG 3: Shared blob immutability (0o444) across uninstalls & blob corruption detection
- BUG 4: Primary --index-url preservation & multi-spec pip forwarding
- BUG 5: Strict missing-dependency isolation blocking silent system fallback (+ opt-in)
- PHASE 7: Synchronized 10+ process concurrent execution + GC + crash isolation
"""
import base64
import hashlib
import os
import sqlite3
import stat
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
for _k in list(sys.modules):
    if _k == "gpds" or _k.startswith("gpds."):
        del sys.modules[_k]

from gpds import bootstrap, cli, db, pip_hook, project, store


def _make_wheel(dest_dir: Path, name: str, version: str, requires_dist=None, extra_files=None, tag="py3-none-any") -> Path:
    dist_name = name.replace("-", "_")
    whl_path = dest_dir / f"{dist_name}-{version}-{tag}.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    meta_lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    for r in (requires_dist or []):
        meta_lines.append(f"Requires-Dist: {r}")
    wheel_lines = ["Wheel-Version: 1.0", "Generator: gpds-030-test", "Root-Is-Purelib: true", f"Tag: {tag}"]
    files = {
        f"{dist_name}/__init__.py": f"__version__ = {version!r}\n".encode("utf-8"),
        f"{dist_info}/METADATA": ("\n".join(meta_lines) + "\n").encode("utf-8"),
        f"{dist_info}/WHEEL": ("\n".join(wheel_lines) + "\n").encode("utf-8"),
    }
    for rel, content in (extra_files or {}).items():
        files[rel] = content.encode("utf-8") if isinstance(content, str) else content
    rec_lines = [
        f"{rel},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode('ascii')},{len(data)}"
        for rel, data in files.items()
    ]
    rec_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(rec_lines) + "\n").encode("utf-8")
    with zipfile.ZipFile(whl_path, "w") as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)
    return whl_path


class TestGPDS030Reliability(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gpds_030_"))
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

    def test_bug1_pid_reuse_and_atomic_gc_lease_coordination(self):
        # Insert a lease for CURRENT PID (which is alive!) but with a mismatched process_start_time
        # Simulates Windows reusing a PID after the original lease owner crashed
        conn = db.connect()
        with conn:
            conn.execute(
                """INSERT INTO process_leases
                   (lease_id, pid, process_start_time, project_id, package, version, build, started_at, heartbeat_at)
                   VALUES ('stale-reused', ?, 123456789, 'proj', 'reusedpkg', '1.0.0', 'default', 1.0, 1.0)""",
                (os.getpid(),),
            )
        conn.close()
        actual_st = db.get_process_start_time(os.getpid())
        if actual_st:
            reaped = db.reap_dead_leases()
            self.assertEqual(reaped, 1)
            self.assertFalse(db.has_active_lease("reusedpkg", "1.0.0", "default"))

        # Test atomic BEGIN IMMEDIATE delete vs lease acquisition
        wheels = self.tmp / "w_gc"
        wheels.mkdir()
        store.install(str(_make_wheel(wheels, "gcpkg", "1.0.0")), python=sys.executable, no_deps=True)
        self.assertTrue(db.try_begin_package_delete("gcpkg", "1.0.0", "default"))
        # While status='deleting', acquire_leases_checked MUST reject it
        lids, unavail = db.acquire_leases_checked(os.getpid(), "p1", [{"name": "gcpkg", "version": "1.0.0", "build": "default"}])
        self.assertEqual(lids, [])
        self.assertEqual(unavail, [("gcpkg", "1.0.0", "default")])
        db.abort_package_delete("gcpkg", "1.0.0", "default")

    def test_bug2_cleanup_incomplete_protects_active_install_transactions(self):
        active_staging = self.gpds_home / "cache" / "install_active_tx"
        active_staging.mkdir(parents=True)
        (active_staging / "file.whl").write_text("active", encoding="utf-8")
        tx_id = db.begin_install_tx(str(active_staging), "activepkg")

        stale_staging = self.gpds_home / "cache" / "install_dead_tx"
        stale_staging.mkdir(parents=True)
        (stale_staging / "old.txt").write_text("dead", encoding="utf-8")
        old_time = time.time() - 120.0
        os.utime(stale_staging, (old_time, old_time))

        try:
            cleaned = store.cleanup_incomplete()
            self.assertGreaterEqual(cleaned, 1)
            self.assertTrue(active_staging.exists(), "Active install staging dir must NOT be deleted!")
            self.assertFalse(stale_staging.exists(), "Old orphaned staging dir should be cleaned")
        finally:
            db.finish_install_tx(tx_id)

    def test_bug3_shared_blob_immutability_and_corruption_detection(self):
        wheels = self.tmp / "w_blob"
        wheels.mkdir()
        shared_bytes = b"IMMUTABLE_SHARED_BLOB_" * 100
        w1 = _make_wheel(wheels, "pkgone", "1.0.0", extra_files={"pkgone/data.bin": shared_bytes})
        w2 = _make_wheel(wheels, "pkgtwo", "1.0.0", extra_files={"pkgtwo/data.bin": shared_bytes})
        r1 = store.install(str(w1), python=sys.executable, no_deps=True)
        r2 = store.install(str(w2), python=sys.executable, no_deps=True)

        digest = hashlib.sha256(shared_bytes).hexdigest()
        blob_file = self.gpds_home / "store" / "blobs" / digest[:2] / digest
        self.assertTrue(blob_file.is_file())
        self.assertFalse(os.access(blob_file, os.W_OK), "Shared blob must be read-only")

        # Uninstall pkgone: pkgtwo and blob_file MUST remain intact and read-only!
        store.remove_package_safe("pkgone", "1.0.0", r1["build"], r1["store_path"])
        self.assertTrue(blob_file.is_file())
        self.assertFalse(os.access(blob_file, os.W_OK), "Shared blob must remain read-only after sibling uninstall!")
        self.assertEqual((Path(r2["store_path"]) / "pkgtwo" / "data.bin").read_bytes(), shared_bytes)

        # Corrupt blob and verify verify_store(full=True) detects it
        os.chmod(blob_file, stat.S_IWRITE | stat.S_IREAD)
        blob_file.write_bytes(b"CORRUPTED")
        issues = store.verify_store(full=True)
        self.assertTrue(any(i[0] == "blob" for i in issues), f"Expected blob corruption issue, got: {issues}")

    def test_bug4_primary_index_url_and_multispec_forwarding(self):
        args = ["torch", "torchvision", "torchaudio", "--index-url", "https://download.pytorch.org/whl/cu124", "--pre"]
        idx, extras, fl, pre, no_idx, bld = pip_hook.extract_pip_index_options(args)
        self.assertEqual(idx, "https://download.pytorch.org/whl/cu124")
        self.assertEqual(extras, [])
        self.assertTrue(pre)
        self.assertFalse(no_idx)
        self.assertEqual(bld, "cu124")

        # Verify store.install passes --index-url (NOT --extra-index-url) to subprocess
        captured_cmds = []
        def fake_run(cmd, cwd=None, env=None):
            captured_cmds.append(list(cmd))
            # Create minimal staged dist so store.install sees an expected failure or inspect cmd
            return subprocess.CompletedProcess(cmd, 1, "", "simulated")

        with mock.patch.object(store, "run_cmd", side_effect=fake_run), \
             mock.patch("gpds.hardware.validate_cuda_build_compatibility", return_value=(True, "ok")):
            with self.assertRaises(RuntimeError):
                store.install(
                    spec=["torch", "torchvision", "torchaudio"],
                    python=sys.executable,
                    build="cu124",
                    index_url="https://download.pytorch.org/whl/cu124",
                )
        self.assertEqual(len(captured_cmds), 1)
        cmd = captured_cmds[0]
        self.assertIn("--index-url", cmd)
        self.assertNotIn("--extra-index-url", cmd)
        self.assertEqual(cmd[cmd.index("--index-url") + 1], "https://download.pytorch.org/whl/cu124")
        self.assertIn("torch", cmd)
        self.assertIn("torchvision", cmd)
        self.assertIn("torchaudio", cmd)

    def test_bug5_strict_isolation_blocks_silent_system_fallback(self):
        # Create a "system site-packages" directory with numpy 2.2.0
        fake_sys_sp = self.tmp / "fake_sys_site"
        fake_sys_sp.mkdir()
        (fake_sys_sp / "fakenumpy").mkdir()
        (fake_sys_sp / "fakenumpy" / "__init__.py").write_text("__version__ = '2.2.0'\n", encoding="utf-8")

        proj = self.tmp / "strict_proj"
        proj.mkdir()
        (proj / "requirements.txt").write_text("fakenumpy==1.26.4\n", encoding="utf-8")

        env = dict(os.environ)
        env["GPDS_HOME"] = str(self.gpds_home)
        env["PYTHONPATH"] = os.pathsep.join([str(self.gpds_home), str(fake_sys_sp)])

        # Without opt-in, importing fakenumpy MUST fail instead of silently importing 2.2.0!
        r_fail = subprocess.run(
            [sys.executable, "-c", "import fakenumpy"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(r_fail.returncode, 0)
        self.assertIn("GPDS strict isolation", r_fail.stderr)

        # gpds run must also fail BEFORE launching the script
        orig = os.getcwd()
        try:
            os.chdir(proj)
            rc_run = cli.main(["run", "--", sys.executable, "-c", "print('should not run')"])
            self.assertEqual(rc_run, 1)
        finally:
            os.chdir(orig)

        # With explicit opt-in GPDS_ALLOW_SYSTEM_FALLBACK=1, fallback is allowed
        env["GPDS_ALLOW_SYSTEM_FALLBACK"] = "1"
        r_opt = subprocess.run(
            [sys.executable, "-c", "import fakenumpy; print(fakenumpy.__version__)"],
            cwd=proj,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r_opt.returncode, 0, r_opt.stderr)
        self.assertEqual(r_opt.stdout.strip(), "2.2.0")

    def test_phase7_synchronized_10_process_stress_with_gc_and_crash(self):
        wheels = self.tmp / "w_stress"
        wheels.mkdir()
        for ver in ("1.26.4", "2.2.0", "2.3.0"):
            store.install(str(_make_wheel(wheels, "numpy", ver)), python=sys.executable, no_deps=True)
        # Also install an unreferenced package that GC SHOULD remove while numpy versions are protected
        unused_rec = store.install(str(_make_wheel(wheels, "unusedpkg", "0.0.1")), python=sys.executable, no_deps=True)

        configs = [
            ("A", "1.26.4"), ("B", "2.2.0"), ("C", "2.3.0"), ("D", "1.26.4"), ("E", "2.2.0"),
            ("F", "2.3.0"), ("G", "1.26.4"), ("H", "2.2.0"), ("I", "2.3.0"), ("J", "1.26.4"),
        ]
        barrier_go = self.tmp / "go.flag"
        stop_flag = self.tmp / "stop.flag"
        ready_dir = self.tmp / "ready"
        ready_dir.mkdir()

        env = dict(os.environ)
        env["GPDS_HOME"] = str(self.gpds_home)
        env["PYTHONPATH"] = str(self.gpds_home)

        procs = []
        for label, ver in configs:
            pdir = self.tmp / f"stress_{label}"
            pdir.mkdir()
            (pdir / "gpds.toml").write_text(f'[project]\nname = "proj_{label}"\n\n[dependencies]\nnumpy = "=={ver}"\n', encoding="utf-8")
            code = (
                "import pathlib, time, numpy\n"
                f"pathlib.Path({str(ready_dir / label)!r}).write_text('1')\n"
                f"while not pathlib.Path({str(barrier_go)!r}).exists():\n"
                "    time.sleep(0.02)\n"
                f"while not pathlib.Path({str(stop_flag)!r}).exists():\n"
                "    time.sleep(0.05)\n"
                "print(f'{numpy.__version__}|{numpy.__file__}')\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=pdir,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append((label, ver, proc))

        try:
            # Wait for all 10 processes to import numpy and acquire leases
            deadline = time.monotonic() + 20
            while len(list(ready_dir.iterdir())) < 10 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(list(ready_dir.iterdir())), 10, "All 10 processes must reach ready barrier")

            # Crash process A unexpectedly while others are active
            procs[0][2].kill()
            procs[0][2].wait()

            # Trigger synchronized start + run GC concurrently while 9 processes are active!
            barrier_go.write_text("1")
            pruned = store.prune_unreferenced(dry_run=False)
            pruned_names = {p[0] for p in pruned}
            self.assertIn("unusedpkg", pruned_names)
            self.assertNotIn("numpy", pruned_names)
            self.assertFalse(Path(unused_rec["store_path"]).exists())
        finally:
            stop_flag.write_text("1")

        # Verify all remaining 9 processes exit 0 with exact expected version and store path
        for label, ver, proc in procs[1:]:
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, f"Process {label} failed: {err}")
            got_ver, got_file = out.strip().split("|", 1)
            self.assertEqual(got_ver, ver)
            self.assertIn(ver, got_file)

        self.assertEqual(store.verify_store(full=True), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
