"""
GPDS 0.3.1 Targeted Reliability, Windows Handle, Constraint, Backtracking & Stress Tests.
"""
import base64
import concurrent.futures
import hashlib
import os
import shutil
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
# NOTE: do not purge/reimport gpds here. All test modules in one process
# must share a single gpds module identity; purging made this module's
# `db`/`bootstrap` objects diverge from sys.modules, so mock.patch on
# db.acquire_leases_checked no longer reached bootstrap.activate().

from gpds import bootstrap, cli, db, pep440, pip_hook, resolver, store


def _make_wheel(dest_dir: Path, name: str, version: str, requires_dist=None, extra_files=None, tag="py3-none-any") -> Path:
    dist_name = name.replace("-", "_")
    whl_path = dest_dir / f"{dist_name}-{version}-{tag}.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    meta_lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    for r in (requires_dist or []):
        meta_lines.append(f"Requires-Dist: {r}")
    wheel_lines = ["Wheel-Version: 1.0", "Generator: gpds-031-test", "Root-Is-Purelib: true", f"Tag: {tag}"]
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


class TestGPDS031Fixes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gpds_031_"))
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

    def _add_store_pkg(self, name, version, reqs=None, build="default"):
        norm = pep440.canonicalize_name(name)
        mod = norm.replace("-", "_")
        sp = self.gpds_home / "store" / norm / version / build
        sp.mkdir(parents=True, exist_ok=True)
        (sp / mod).mkdir(exist_ok=True)
        (sp / mod / "__init__.py").write_text(f"__version__ = {version!r}\n", encoding="utf-8")
        di = sp / f"{mod}-{version}.dist-info"
        di.mkdir(exist_ok=True)
        meta = ["Metadata-Version: 2.1", f"Name: {norm}", f"Version: {version}"]
        for r in (reqs or []):
            meta.append(f"Requires-Dist: {r}")
        (di / "METADATA").write_text("\n".join(meta) + "\n", encoding="utf-8")
        (di / "WHEEL").write_text("Wheel-Version: 1.0\nTag: py3-none-any\n", encoding="utf-8")
        h, fp = store.hash_and_fingerprint_directory(sp)
        db.upsert_package({
            "id": f"{norm}-{version}-{build}",
            "name": norm,
            "version": version,
            "build": build,
            "store_path": str(sp),
            "hash": h,
            "fingerprint": fp,
            "wheel_tags": ["py3-none-any"],
            "requires_dist": list(reqs or []),
        })
        return sp

    def test_bug1_fail_closed_leases_and_no_missing_or_duplicate_leases(self):
        # 1. acquire_leases_checked(require_ready=True) must reject missing and non-ready packages
        lids, unavail = db.acquire_leases_checked(
            os.getpid(), "p1", [{"name": "nonexistent", "version": "1.0.0", "build": "default"}], require_ready=True
        )
        self.assertEqual(lids, [])
        self.assertEqual(unavail, [("nonexistent", "1.0.0", "default")])

        # 2. Deduplication: acquiring twice for same PID + package returns existing lease without duplicate rows
        self._add_store_pkg("leasepkg", "1.0.0")
        l1, u1 = db.acquire_leases_checked(os.getpid(), "p1", [{"name": "leasepkg", "version": "1.0.0", "build": "default"}])
        l2, u2 = db.acquire_leases_checked(os.getpid(), "p1", [{"name": "leasepkg", "version": "1.0.0", "build": "default"}])
        self.assertEqual(u1, [])
        self.assertEqual(u2, [])
        self.assertEqual(l1, l2)
        db.release_leases(lease_ids=l1)

        # 3. Fail-closed bootstrap.activate() when lease acquisition fails
        proj = self.tmp / "fail_closed_proj"
        proj.mkdir()
        (proj / "gpds.toml").write_text('[project]\nname = "fc"\n\n[dependencies]\nleasepkg = "==1.0.0"\n', encoding="utf-8")
        orig_cwd = os.getcwd()
        try:
            os.chdir(proj)
            with mock.patch.object(db, "acquire_leases_checked", side_effect=RuntimeError("db locked")):
                with self.assertRaises(SystemExit):
                    bootstrap.activate()
        finally:
            os.chdir(orig_cwd)

    def test_bug2_windows_x64_ctypes_signatures_and_handle_safety(self):
        if os.name != "nt":
            self.skipTest("Windows-specific ctypes handle test")
        import ctypes
        from ctypes import wintypes

        k32 = db._get_win32_kernel32()
        self.assertEqual(k32.OpenProcess.restype, wintypes.HANDLE)
        self.assertEqual(k32.CloseHandle.restype, wintypes.BOOL)
        self.assertEqual(k32.GetExitCodeProcess.restype, wintypes.BOOL)
        self.assertEqual(k32.GetProcessTimes.restype, wintypes.BOOL)

        st = db.get_process_start_time(os.getpid())
        self.assertGreater(st, 0)
        self.assertTrue(db.is_pid_alive(os.getpid(), st))
        # Mismatched start time -> PID reuse detected as dead
        self.assertFalse(db.is_pid_alive(os.getpid(), st + 1000))
        # Invalid PID
        self.assertFalse(db.is_pid_alive(99999999, 0))

    def test_bug3_concurrent_blob_dedup_and_orphan_gc_safety(self):
        wheels = self.tmp / "w_blob_race"
        wheels.mkdir()
        shared = b"CONCURRENT_BLOB_CONTENT_" * 80
        digest = hashlib.sha256(shared).hexdigest()
        w_paths = [
            _make_wheel(wheels, f"blobpkg{i}", "1.0.0", extra_files={f"blobpkg{i}/data.bin": shared})
            for i in range(6)
        ]

        # Run concurrent installs and concurrent _cleanup_orphan_blobs simultaneously
        def install_worker(wp):
            return store.install(str(wp), python=sys.executable, no_deps=True)

        def gc_worker():
            for _ in range(5):
                store._cleanup_orphan_blobs()
                time.sleep(0.01)

        with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
            futs = [pool.submit(install_worker, wp) for wp in w_paths]
            futs.append(pool.submit(gc_worker))
            for f in futs:
                f.result()

        blob_file = self.gpds_home / "store" / "blobs" / digest[:2] / digest
        self.assertTrue(blob_file.is_file())
        self.assertFalse(os.access(blob_file, os.W_OK))
        self.assertEqual(store.verify_blobs(), [])

    def test_bug4_pip_constraints_and_binary_flags_end_to_end(self):
        # 1. Argument parsing for -c, --constraint, --constraint=, multiple files, --only-binary, --no-binary
        c1 = self.tmp / "c1.txt"
        c2 = self.tmp / "c2.txt"
        c1.write_text("dep<2.0\n", encoding="utf-8")
        c2.write_text("dep!=1.5.0\n", encoding="utf-8")
        args = [
            "-c", str(c1),
            f"--constraint={c2}",
            "--only-binary=:all:",
            "--no-binary=none",
            "--index-url", "https://example.org/simple",
            "app>=1.0",
        ]
        specs, _rfs = pip_hook.parse_install_arguments(args)
        self.assertEqual(specs, ["app>=1.0"])
        opts = pip_hook.extract_pip_install_options(args)
        self.assertEqual(opts["constraint_files"], [str(c1), str(c2)])
        self.assertEqual(opts["only_binary"], [":all:"])
        self.assertEqual(opts["no_binary"], ["none"])
        self.assertEqual(opts["index_url"], "https://example.org/simple")

        # 2. End-to-end offline local wheel index with constraint file restricting dep<2.0
        idx_dir = self.tmp / "local_index"
        idx_dir.mkdir()
        _make_wheel(idx_dir, "cdep", "1.0.0")
        _make_wheel(idx_dir, "cdep", "2.0.0")
        _make_wheel(idx_dir, "capp", "1.0.0", requires_dist=["cdep>=1.0"])

        proj = self.tmp / "cproj"
        proj.mkdir()
        (proj / "gpds.toml").write_text('[project]\nname = "cproj"\n\n[dependencies]\n', encoding="utf-8")
        (proj / "constraints.txt").write_text("cdep<2.0\n", encoding="utf-8")

        orig_cwd = os.getcwd()
        try:
            os.chdir(proj)
            rc = cli.main([
                "pip", "install",
                "--no-index",
                "--find-links", str(idx_dir),
                "-c", "constraints.txt",
                "capp==1.0.0",
            ])
            self.assertEqual(rc, 0)
        finally:
            os.chdir(orig_cwd)

        bound = {r[0]: r[1] for r in db.get_project_packages(str(proj))}
        self.assertEqual(bound.get("capp"), "1.0.0")
        self.assertEqual(bound.get("cdep"), "1.0.0")

    def test_bug5_resolver_backtracking_branch_local_missing_and_conflicts(self):
        # Case A: First candidate (app 2.0) has missing dep 'ghost', second (app 1.0) resolves cleanly
        self._add_store_pkg("realdep", "1.0.0")
        self._add_store_pkg("app", "2.0.0", reqs=["ghost>=1.0"])
        self._add_store_pkg("app", "1.0.0", reqs=["realdep>=1.0"])
        res_a = resolver.resolve(["app"], bootstrap.load_store_packages())
        self.assertEqual(res_a.conflicts, [])
        self.assertEqual(res_a.missing, [], f"False missing dep leaked across backtrack: {res_a.missing}")
        self.assertEqual(str(res_a.selected["app"][0]), "1.0.0")
        self.assertIn("realdep", res_a.selected)

        # Case B: First candidate causes version conflict on shared dep, second works
        self._add_store_pkg("shared", "2.0.0")
        self._add_store_pkg("shared", "1.0.0")
        self._add_store_pkg("mid", "2.0.0", reqs=["shared==2.0.0"])
        self._add_store_pkg("mid", "1.0.0", reqs=["shared==1.0.0"])
        self._add_store_pkg("consumer", "1.0.0", reqs=["mid>=1.0", "shared<2.0"])
        res_b = resolver.resolve(["consumer"], bootstrap.load_store_packages())
        self.assertEqual(res_b.conflicts, [])
        self.assertEqual(str(res_b.selected["mid"][0]), "1.0.0")
        self.assertEqual(str(res_b.selected["shared"][0]), "1.0.0")

        # Case D: All candidates genuinely fail (genuine missing dep)
        self._add_store_pkg("broken", "1.0.0", reqs=["never-installed>=1.0"])
        res_d = resolver.resolve(["broken"], bootstrap.load_store_packages())
        self.assertTrue(any("never-installed" in m for m in res_d.missing))

    def test_phase3_concurrent_install_uninstall_gc_and_10_process_stress(self):
        wheels = self.tmp / "w_stress31"
        wheels.mkdir()
        for ver in ("1.26.4", "2.2.0", "2.3.0"):
            store.install(str(_make_wheel(wheels, "numpy", ver)), python=sys.executable, no_deps=True)
        extra_whls = [_make_wheel(wheels, f"cinst{i}", "1.0.0") for i in range(4)]

        ready_dir = self.tmp / "ready31"
        ready_dir.mkdir()
        go_flag = self.tmp / "go31.flag"
        stop_flag = self.tmp / "stop31.flag"

        env = dict(os.environ)
        env["GPDS_HOME"] = str(self.gpds_home)
        env["PYTHONPATH"] = str(self.gpds_home)

        vers = ["1.26.4", "2.2.0", "2.3.0", "1.26.4", "2.2.0", "2.3.0", "1.26.4", "2.2.0", "2.3.0", "1.26.4"]
        procs = []
        for idx, ver in enumerate(vers):
            pdir = self.tmp / f"sproj_{idx}"
            pdir.mkdir()
            (pdir / "gpds.toml").write_text(f'[project]\nname = "sp{idx}"\n\n[dependencies]\nnumpy = "=={ver}"\n', encoding="utf-8")
            code = (
                "import pathlib, time, numpy\n"
                f"pathlib.Path({str(ready_dir / str(idx))!r}).write_text('1')\n"
                f"while not pathlib.Path({str(go_flag)!r}).exists():\n"
                "    time.sleep(0.02)\n"
                f"while not pathlib.Path({str(stop_flag)!r}).exists():\n"
                "    time.sleep(0.04)\n"
                "print(f'{numpy.__version__}|{numpy.__file__}')\n"
            )
            procs.append((idx, ver, subprocess.Popen([sys.executable, "-c", code], cwd=pdir, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)))

        try:
            deadline = time.monotonic() + 20
            while len(list(ready_dir.iterdir())) < 10 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(list(ready_dir.iterdir())), 10)

            # Kill process 0 mid-flight
            procs[0][2].kill()
            procs[0][2].wait()

            # Concurrently run installs + GC + cleanup_incomplete while 9 processes run
            go_flag.write_text("1")
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(store.install, str(w), python=sys.executable, no_deps=True) for w in extra_whls]
                futs.append(pool.submit(store.prune_unreferenced, False))
                futs.append(pool.submit(store.cleanup_incomplete, False))
                for f in futs:
                    f.result()
        finally:
            stop_flag.write_text("1")

        for idx, ver, proc in procs[1:]:
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, f"Proc {idx} failed: {err}")
            got_v, got_f = out.strip().split("|", 1)
            self.assertEqual(got_v, ver)
            self.assertIn(ver, got_f)

        # Verify SQLite and store integrity
        conn = db.connect()
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        conn.close()
        self.assertEqual(store.verify_store(full=True), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
