"""
Comprehensive Upgrade Verification Suite for GPDS.
Covers all 12 compatibility & reliability scenarios using isolated GPDS_HOME
directories and lightweight synthetic wheels.
"""
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
# NOTE: do not purge/reimport gpds here (see test_reliability_031.py):
# all test modules must share one gpds module identity per process.

from gpds import bootstrap, cli, db, hardware, pep440, resolver, store


def _make_wheel(
    dest_dir: Path,
    name: str,
    version: str,
    requires_dist=None,
    extra_files=None,
    tag: str = "py3-none-any",
    requires_python: str = None,
    corrupt_record: bool = False,
) -> Path:
    dist_name = name.replace("-", "_")
    whl_path = dest_dir / f"{dist_name}-{version}-{tag}.whl"
    dist_info = f"{dist_name}-{version}.dist-info"

    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
    ]
    if requires_python:
        meta_lines.append(f"Requires-Python: {requires_python}")
    for r in (requires_dist or []):
        meta_lines.append(f"Requires-Dist: {r}")

    wheel_lines = [
        "Wheel-Version: 1.0",
        "Generator: gpds-test",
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
        if corrupt_record and rel.endswith("__init__.py"):
            digest_b64 = base64.urlsafe_b64encode(b"0" * 32).rstrip(b"=").decode("ascii")
        else:
            digest_b64 = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        rec_lines.append(f"{rel},sha256={digest_b64},{len(data)}")
    rec_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(rec_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(whl_path, "w") as zf:
        for rel, data in files.items():
            zf.writestr(rel, data)
    return whl_path


class TestUpgradedGPDS(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gpds_upg_"))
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
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add_store_pkg(self, name, version, reqs=None, build="default", wheel_tag="py3-none-any", py_req=None, extra_files=None):
        norm = pep440.canonicalize_name(name)
        mod = norm.replace("-", "_")
        sp = self.gpds_home / "store" / norm / version / build
        sp.mkdir(parents=True, exist_ok=True)
        (sp / mod).mkdir(exist_ok=True)
        (sp / mod / "__init__.py").write_text(f"__version__ = {version!r}\n", encoding="utf-8")
        for rel, content in (extra_files or {}).items():
            fp = sp / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))

        di = sp / f"{mod}-{version}.dist-info"
        di.mkdir(exist_ok=True)
        meta = [f"Metadata-Version: 2.1", f"Name: {norm}", f"Version: {version}"]
        if py_req:
            meta.append(f"Requires-Python: {py_req}")
        for r in (reqs or []):
            meta.append(f"Requires-Dist: {r}")
        (di / "METADATA").write_text("\n".join(meta) + "\n", encoding="utf-8")
        (di / "WHEEL").write_text(f"Wheel-Version: 1.0\nTag: {wheel_tag}\n", encoding="utf-8")

        h, fp = store.hash_and_fingerprint_directory(sp)
        db.upsert_package({
            "id": f"{norm}-{version}-{build}",
            "name": norm,
            "version": version,
            "build": build,
            "store_path": str(sp),
            "hash": h,
            "fingerprint": fp,
            "python_requires": py_req,
            "wheel_tags": [wheel_tag.lower()],
            "requires_dist": list(reqs or []),
        })
        return sp

    def test_01_multi_version_numpy_isolation_across_projects(self):
        for ver in ("1.26.4", "2.2.0", "2.3.0"):
            self._add_store_pkg("numpy", ver)

        for ver in ("1.26.4", "2.2.0", "2.3.0"):
            proj = self.tmp / f"proj_{ver}"
            proj.mkdir()
            (proj / "requirements.txt").write_text(f"numpy=={ver}\n", encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONPATH"] = str(self.gpds_home)
            env["GPDS_HOME"] = str(self.gpds_home)
            r = subprocess.run(
                [sys.executable, "-c", "import numpy; print(numpy.__version__)"],
                cwd=proj,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), ver)

    def test_02_extras_propagation_and_circular_dependency_detection(self):
        # a -> b, c -> a[cuda]; a[cuda] -> cudatoolkit
        # Also create cycle: x -> y -> x
        self._add_store_pkg("cudatoolkit", "12.4")
        self._add_store_pkg("a", "1.0.0", reqs=["b>=1.0", "cudatoolkit>=12.0; extra == 'cuda'"])
        self._add_store_pkg("b", "1.2.0", reqs=["c>=1.0"])
        self._add_store_pkg("c", "1.0.0", reqs=["a[cuda]>=1.0"])
        self._add_store_pkg("x", "1.0.0", reqs=["y>=1.0"])
        self._add_store_pkg("y", "1.0.0", reqs=["x>=1.0"])

        store_pkgs = bootstrap.load_store_packages()
        res = resolver.resolve(["a", "x"], store_pkgs)
        self.assertEqual(res.conflicts, [])
        self.assertIn("cudatoolkit", res.selected)
        self.assertTrue(any(len(cyc) >= 3 and cyc[0] == cyc[-1] for cyc in res.cycles))

    def test_03_constraints_and_missing_dependencies(self):
        self._add_store_pkg("urllib3", "2.2.0")
        self._add_store_pkg("urllib3", "1.26.18")
        self._add_store_pkg("requests", "2.32.3", reqs=["urllib3>=1.21,<3", "missing-dep>=1.0"])

        store_pkgs = bootstrap.load_store_packages()
        res = resolver.resolve(["requests"], store_pkgs, constraint_specs=["urllib3<2.0"])
        self.assertEqual(str(res.selected["urllib3"][0]), "1.26.18")
        self.assertTrue(any("missing-dep" in m for m in res.missing))

    def test_04_abi3_and_native_build_tag_separation(self):
        # abi3 cp310 wheel should be compatible on Python 3.14; foreign cp311 or linux must be rejected
        cur_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
        self._add_store_pkg("tok", "0.23.1", build="cp310-abi3-win_amd64", wheel_tag="cp310-abi3-win_amd64")
        self._add_store_pkg("tok", "0.24.0", build="cp311-win_amd64", wheel_tag="cp311-cp311-win_amd64")
        self._add_store_pkg("tok", "0.25.0", build="cp314-linux", wheel_tag="cp314-cp314-manylinux_2_17_x86_64")

        res = resolver.resolve(["tok"], bootstrap.load_store_packages())
        if cur_abi != "cp311":
            self.assertEqual(str(res.selected["tok"][0]), "0.23.1")
        self.assertFalse(pep440.is_wheel_tag_compatible("cp314-cp314-manylinux_2_17_x86_64"))
        self.assertTrue(pep440.is_wheel_tag_compatible("cp310-abi3-win_amd64"))

    def test_05_python_version_incompatibility(self):
        self._add_store_pkg("modernpkg", "2.0.0", py_req=">=99.0")
        self._add_store_pkg("modernpkg", "1.0.0", py_req=">=3.10")
        res = resolver.resolve(["modernpkg"], bootstrap.load_store_packages())
        self.assertEqual(str(res.selected["modernpkg"][0]), "1.0.0")

    def test_06_cuda_local_version_and_driver_compatibility(self):
        v_cu = pep440.parse_version("2.5.1+cu124")
        v_cpu = pep440.parse_version("2.5.1+cpu")
        self.assertNotEqual(v_cu, v_cpu)
        self.assertTrue(pep440.SimpleSpecifier("==2.5.1").contains(v_cu))
        self.assertFalse(pep440.SimpleSpecifier("==2.5.1+cpu").contains(v_cu))

        # Toolkit 13.4 / driver 13.4 -> should pick highest official PyTorch build (cu128)
        self.assertEqual(hardware.select_recommended_cuda_build("13.4"), "cu128")
        self.assertEqual(hardware.select_recommended_cuda_build("12.1"), "cu121")
        self.assertEqual(hardware.select_recommended_cuda_build("11.0"), "cpu")
        self.assertEqual(
            hardware.detect_wheel_cuda_variant("2.5.1+cu124", ["nvidia-cuda-runtime-cu12==12.4.127"]),
            "cu124",
        )

        # Incompatible CUDA build rejected on CPU-only mocked machine
        with mock.patch.object(hardware, "get_nvidia_gpu_info", return_value={"has_gpu": False, "max_cuda_version": None}):
            ok, _msg = hardware.validate_cuda_build_compatibility("cu124")
            self.assertFalse(ok)
            cur_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
            self._add_store_pkg("torch", "2.5.1+cu124", build=f"{cur_abi}-win_amd64-cu124")
            self._add_store_pkg("torch", "2.5.1+cpu", build=f"{cur_abi}-win_amd64-cpu")
            res = resolver.resolve(["torch"], bootstrap.load_store_packages())
            self.assertEqual(str(res.selected["torch"][0]), "2.5.1+cpu")

    def test_07_sqlite_v1_migration_and_batch_refs(self):
        # Create a v1 database with user_version=0 and verify migration preserves rows
        v1_db = self.gpds_home / "metadata" / "gpds.db"
        conn = sqlite3.connect(str(v1_db))
        conn.execute("PRAGMA user_version = 0")
        conn.commit()
        conn.close()

        conn2 = db.connect()
        ver = conn2.execute("PRAGMA user_version").fetchone()[0]
        cols = {r[1] for r in conn2.execute("PRAGMA table_info(packages)").fetchall()}
        conn2.close()
        self.assertEqual(ver, db.SCHEMA_VERSION)
        self.assertIn("requires_dist", cols)
        self.assertIn("cuda_tag", cols)

        db.bind_env_packages_batch("env-1", [
            {"name": "pkg-a", "version": "1.0.0", "build": "default", "store_path": "p1"},
            {"name": "pkg-b", "version": "2.0.0", "build": "default", "store_path": "p2"},
        ])
        rc = db.get_reference_counts_map()
        self.assertEqual(rc[("pkg-a", "1.0.0", "default")], 1)
        self.assertEqual(rc[("pkg-b", "2.0.0", "default")], 1)

    def test_08_safe_removal_and_reference_counting(self):
        sp = self._add_store_pkg("sharedlib", "1.0.0")
        db.add_reference("env-a", "sharedlib", "1.0.0", "default")
        rc = cli.main(["uninstall", "sharedlib==1.0.0"])
        self.assertEqual(rc, 1)
        self.assertTrue(sp.exists())

        db.remove_reference("env-a", "sharedlib", "1.0.0", "default")
        rc2 = cli.main(["uninstall", "sharedlib==1.0.0"])
        self.assertEqual(rc2, 0)
        self.assertFalse(sp.exists())

    def test_09_corrupted_wheel_record_and_store_verify(self):
        whl_dir = self.tmp / "wheels"
        whl_dir.mkdir()
        bad_whl = _make_wheel(whl_dir, "badpkg", "1.0.0", corrupt_record=True)
        with self.assertRaises(RuntimeError):
            store.install(str(bad_whl), python=sys.executable, no_deps=True)

        sp = self._add_store_pkg("goodpkg", "1.0.0")
        (sp / "goodpkg" / "__init__.py").write_text("TAMPERED = True\n", encoding="utf-8")
        issues = store.verify_store(full=False)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0][0], "goodpkg")

    def test_10_runtime_sys_modules_isolation_detection(self):
        sp = self._add_store_pkg("json", "9.9.9")  # stdlib 'json' is already in sys.modules
        warnings = resolver.validate_runtime_environment({"json": ("9.9.9", "default", str(sp))})
        self.assertTrue(any("already imported" in w for w in warnings))

    def test_11_cli_resolve_conflicts_graph_and_aliases(self):
        self._add_store_pkg("dep", "1.0.0")
        self._add_store_pkg("app", "1.0.0", reqs=["dep>=1.0"])
        proj = self.tmp / "cli_proj"
        proj.mkdir()
        (proj / "requirements.txt").write_text("app>=1.0\n", encoding="utf-8")
        orig_cwd = os.getcwd()
        try:
            os.chdir(proj)
            self.assertEqual(cli.main(["resolve"]), 0)
            self.assertEqual(cli.main(["conflicts"]), 0)
            self.assertEqual(cli.main(["graph", "--format", "tree"]), 0)
            self.assertEqual(cli.main(["packages"]), 0)
            self.assertEqual(cli.main(["gc", "--dry-run"]), 0)
            self.assertEqual(cli.main(["cache", "list"]), 0)
        finally:
            os.chdir(orig_cwd)

    def test_12_windows_hardlink_and_junction_materialization(self):
        sp = self._add_store_pkg("linkpkg", "1.0.0", extra_files={"linkpkg/data.txt": "hello"})
        hl_target = self.tmp / "hl_site"
        cnt = store.materialize_package(str(sp), str(hl_target), mode="hardlink")
        self.assertGreaterEqual(cnt, 2)
        self.assertTrue((hl_target / "linkpkg" / "data.txt").is_file())

        jl_target = self.tmp / "jl_site"
        cnt2 = store.materialize_package(str(sp), str(jl_target), mode="junction")
        self.assertGreaterEqual(cnt2, 1)
        self.assertTrue((jl_target / "linkpkg" / "data.txt").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
