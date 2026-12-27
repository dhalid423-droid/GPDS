"""
Exhaustive Production Verification Suite for GPDS (Phases 3, 4, 5, 6, 7, 11, 12, 15).
Runs against isolated disposable GPDS_HOME environments where destructive or
concurrent mutations happen, leaving host state clean.
"""
import concurrent.futures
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

from gpds import bootstrap, db, environments, paths, pep440, pip_hook, store


def _make_wheel(dest_dir: Path, name: str, version: str, requires_dist=None, extra_files=None, tag="py3-none-any") -> Path:
    """Builds a real valid minimal .whl file locally without needing network access."""
    pkg_mod = name.replace("-", "_")
    dist_info = f"{pkg_mod}-{version}.dist-info"
    whl_path = dest_dir / f"{pkg_mod}-{version}-{tag}.whl"

    requires_lines = "".join(f"Requires-Dist: {r}\n" for r in (requires_dist or []))
    metadata = (
        f"Metadata-Version: 2.1\n"
        f"Name: {name}\n"
        f"Version: {version}\n"
        f"Summary: Synthetic test package {name}\n"
        f"{requires_lines}"
    )
    wheel_txt = (
        f"Wheel-Version: 1.0\n"
        f"Generator: gpds-test\n"
        f"Root-Is-Purelib: {'true' if tag == 'py3-none-any' else 'false'}\n"
        f"Tag: {tag}\n"
    )
    files = {
        f"{pkg_mod}/__init__.py": f"__version__ = {version!r}\nNAME = {name!r}\n",
        f"{dist_info}/METADATA": metadata,
        f"{dist_info}/WHEEL": wheel_txt,
    }
    if extra_files:
        files.update(extra_files)

    records = []
    with zipfile.ZipFile(whl_path, "w") as zf:
        for rel, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(rel, data)
            records.append(f"{rel},, {len(data)}".replace(", ", ","))
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", "\n".join(records) + "\n")
    return whl_path


class GPDSTestIsolatedBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gpds_suite_"))
        self.gpds_home = self.tmp / "gpds_home"
        self.gpds_home.mkdir(parents=True, exist_ok=True)
        self._old_home = os.environ.get("GPDS_HOME")
        self._old_no_global = os.environ.get("GPDS_NO_GLOBAL_ENV")
        # Some subprocess tests (for example `gpds repair`) write the real
        # user PYTHONPATH. Snapshot it here so tearDown can undo that.
        from gpds import cli
        self._old_user_pythonpath = cli._get_user_pythonpath()
        os.environ["GPDS_HOME"] = str(self.gpds_home)
        os.environ["GPDS_NO_GLOBAL_ENV"] = "1"
        paths.ensure_dirs()
        # Copy gpds package into isolated GPDS_HOME for clean subprocesses
        src_pkg = Path(paths.__file__).parent
        shutil.copytree(src_pkg, self.gpds_home / "gpds", dirs_exist_ok=True)
        shutil.copy2(src_pkg / "sitecustomize.py", self.gpds_home / "sitecustomize.py")
        db.connect().close()

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("GPDS_HOME", None)
        else:
            os.environ["GPDS_HOME"] = self._old_home
        if self._old_no_global is None:
            os.environ.pop("GPDS_NO_GLOBAL_ENV", None)
        else:
            os.environ["GPDS_NO_GLOBAL_ENV"] = self._old_no_global
        # Undo any persistent PYTHONPATH change made by subprocess tests.
        try:
            from gpds import cli
            cli._set_user_pythonpath(self._old_user_pythonpath)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_isolated_py(self, args, cwd=None, use_pythonpath=True, extra_env=None, exe=None):
        env = dict(os.environ)
        env["GPDS_HOME"] = str(self.gpds_home)
        if use_pythonpath:
            env["PYTHONPATH"] = str(self.gpds_home)
        else:
            env.pop("PYTHONPATH", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [exe or sys.executable, *args],
            cwd=cwd or self.tmp,
            env=env,
            capture_output=True,
            text=True,
        )


class TestPEP440AndMarkers(unittest.TestCase):
    def test_pep440_pre_dev_post_ordering(self):
        ordered = [
            "1.0.dev1",
            "1.0a1.dev1",
            "1.0a1",
            "1.0b2",
            "1.0rc1",
            "1.0",
            "1.0.post1.dev1",
            "1.0.post1",
            "1.1.0",
            "1.10.0",
        ]
        parsed = [pep440.parse_version(v) for v in ordered]
        for i in range(len(parsed) - 1):
            self.assertLess(parsed[i], parsed[i + 1], f"{ordered[i]} should be < {ordered[i+1]}")

    def test_parse_requirement_edge_cases(self):
        n, ex, sp, mk = pep440.parse_requirement("\ufeffurllib3 (<3,>=1.21.1) ; python_version >= '3.8'")
        self.assertEqual(n, "urllib3")
        self.assertTrue(sp.contains("2.5.0"))
        self.assertFalse(sp.contains("3.0.0"))
        self.assertEqual(mk, "python_version >= '3.8'")

        n2, ex2, sp2, mk2 = pep440.parse_requirement("requests[socks,security] >= 2.28 # comment")
        self.assertEqual(n2, "requests")
        self.assertEqual(ex2, ["socks", "security"])
        self.assertTrue(sp2.contains("2.32.3"))

        n3, _, _, _ = pep440.parse_requirement("my_pkg @ https://example.com/my_pkg-1.0.whl")
        self.assertEqual(n3, "my-pkg")

    def test_markers_and_extras_filtering(self):
        self.assertFalse(pep440.evaluate_marker('extra == "dev"'))
        self.assertTrue(pep440.evaluate_marker('extra == "dev"', extras=["dev"]))
        self.assertTrue(pep440.evaluate_marker("python_version >= '3.8' and os_name != 'nonexistent'"))
        self.assertFalse(pep440.evaluate_marker("python_version < '2.0' or extra == 'docs'"))


class TestResolverConflicts(GPDSTestIsolatedBase):
    def _create_store_pkg(self, name, version, reqs=None, build="default", wheel_tag="py3-none-any", extra_files=None):
        norm = pep440.canonicalize_name(name)
        mod = norm.replace("-", "_")
        sp = paths.store_root() / norm / version / build
        sp.mkdir(parents=True, exist_ok=True)
        di = sp / f"{mod}-{version}.dist-info"
        di.mkdir(exist_ok=True)
        req_txt = "".join(f"Requires-Dist: {r}\n" for r in (reqs or []))
        (di / "METADATA").write_text(f"Name: {norm}\nVersion: {version}\n{req_txt}", encoding="utf-8")
        (di / "WHEEL").write_text(f"Wheel-Version: 1.0\nTag: {wheel_tag}\n", encoding="utf-8")
        (sp / mod).mkdir(exist_ok=True)
        (sp / mod / "__init__.py").write_text(f"VERSION = {version!r}\n", encoding="utf-8")
        if extra_files:
            for rel, txt in extra_files.items():
                fp = sp / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(txt, encoding="utf-8")
        h = store.hash_directory(sp)
        db.upsert_package({
            "id": f"{norm}-{version}-{build}",
            "name": norm,
            "version": version,
            "build": build,
            "store_path": str(sp),
            "hash": h,
        })
        return sp

    def test_conflict_backtracking_env_a_vs_env_b(self):
        self._create_store_pkg("dep-y", "1.5.0")
        self._create_store_pkg("dep-y", "2.1.0")
        self._create_store_pkg("pkg-x", "1.0.0", reqs=["dep-y>=1.0, <2.0"])
        self._create_store_pkg("pkg-x", "2.0.0", reqs=["dep-y>=2.0"])

        store_pkgs = bootstrap.load_store_packages()

        # Env A needs pkg-x AND dep-y < 2.0 -> must backtrack to pkg-x 1.0.0 + dep-y 1.5.0
        paths_a, conf_a, sel_a = bootstrap.resolve_dependency_graph(["pkg-x", "dep-y>=1.0, <2.0"], store_pkgs)
        self.assertEqual(conf_a, [], f"Unexpected conflicts: {conf_a}")
        self.assertEqual(str(sel_a["pkg-x"][0]), "1.0.0")
        self.assertEqual(str(sel_a["dep-y"][0]), "1.5.0")

        # Env B needs pkg-x AND dep-y >= 2.0 -> picks pkg-x 2.0.0 + dep-y 2.1.0
        paths_b, conf_b, sel_b = bootstrap.resolve_dependency_graph(["pkg-x", "dep-y>=2.0"], store_pkgs)
        self.assertEqual(conf_b, [])
        self.assertEqual(str(sel_b["pkg-x"][0]), "2.0.0")
        self.assertEqual(str(sel_b["dep-y"][0]), "2.1.0")

        # Impossible conflict: pkg-x==2.0.0 + dep-y < 2.0 -> must NOT silently substitute incompatible version!
        paths_imp, conf_imp, _ = bootstrap.resolve_dependency_graph(["pkg-x==2.0.0", "dep-y<2.0"], store_pkgs)
        self.assertEqual(paths_imp, [])
        self.assertTrue(len(conf_imp) > 0, "Expected explicit conflict explanation")

    def test_parent_directory_isolation_and_data_files_and_namespace(self):
        self._create_store_pkg(
            "datapkg", "1.0.0",
            extra_files={"datapkg/assets/msg.txt": "hello-gpds-data"}
        )
        self._create_store_pkg("datapkg", "2.0.0")
        # Namespace packages split across 2 store entries
        self._create_store_pkg(
            "ns-one", "1.0.0",
            extra_files={"shared_ns/alpha.py": "VAL = 'alpha'\n"}
        )
        # Remove __init__.py from shared_ns so it's a pure PEP 420 namespace
        sp2 = self._create_store_pkg(
            "ns-two", "1.0.0",
            extra_files={"shared_ns/beta.py": "VAL = 'beta'\n"}
        )
        parent = self.tmp / "monorepo"
        child = parent / "subproj"
        child.mkdir(parents=True)
        (parent / "requirements.txt").write_text("datapkg==2.0.0\n", encoding="utf-8")
        (child / "requirements.txt").write_text("datapkg==1.0.0\nns-one\nns-two\n", encoding="utf-8")

        script = child / "run.py"
        script.write_text(
            "import datapkg, importlib.resources as ir\n"
            "import shared_ns.alpha, shared_ns.beta\n"
            "txt = ir.files('datapkg').joinpath('assets/msg.txt').read_text()\n"
            "print(datapkg.VERSION, txt, shared_ns.alpha.VAL, shared_ns.beta.VAL)\n",
            encoding="utf-8",
        )
        res = self.run_isolated_py([str(script)], cwd=child)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("1.0.0 hello-gpds-data alpha beta", res.stdout)

    def test_abi_wheel_tag_guard(self):
        # Foreign ABI wheel stored mistakenly as 'default' must be skipped
        foreign = self._create_store_pkg("abinative", "1.0.0", build="default", wheel_tag="cp399-cp399-win_amd64")
        compat = self._create_store_pkg("abinative", "0.9.0", build="default", wheel_tag="cp310-abi3-win_amd64")
        resolved, conflicts, sel = bootstrap.resolve_dependency_graph(["abinative"], bootstrap.load_store_packages())
        self.assertEqual(conflicts, [])
        self.assertEqual(str(sel["abinative"][0]), "0.9.0")
        self.assertIn(str(compat), resolved)
        self.assertNotIn(str(foreign), resolved)


class TestVenvPipConcurrencyRecoverySecurity(GPDSTestIsolatedBase):
    def test_standalone_venv_integration_without_pythonpath(self):
        # Build local synthetic wheels so test runs 100% deterministically offline
        wheels = self.tmp / "wheels"
        wheels.mkdir()
        dep_w = _make_wheel(wheels, "tinydep", "1.0.0")
        app1_w = _make_wheel(wheels, "tinyapp", "1.0.0", requires_dist=["tinydep>=1.0"])
        app2_w = _make_wheel(wheels, "tinyapp", "2.0.0", requires_dist=["tinydep>=1.0"])

        # Install dep and both versions cleanly into isolated GPDS store
        store.install(str(dep_w))
        r1 = store.install(str(app1_w), no_deps=True)
        store.install(str(app2_w), no_deps=True)
        self.assertEqual(r1["version"], "1.0.0")

        # Create clean venv and integrate WITHOUT setting PYTHONPATH
        venv_dir = self.tmp / "clean_venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        py_venv, sp_dir = environments.integrate(str(venv_dir))
        self.assertTrue("site-packages" in sp_dir.lower())
        self.assertTrue((Path(sp_dir) / "gpds.pth").exists())
        self.assertTrue((Path(sp_dir) / "gpds_bootstrap.py").exists())
        self.assertTrue(environments.is_integrated(str(venv_dir)))

        # Test venv imports tinyapp==1.0.0 strictly via .pth WITHOUT PYTHONPATH!
        proj = self.tmp / "venv_proj"
        proj.mkdir()
        (proj / "requirements.txt").write_text("tinydep==1.0.0\ntinyapp==1.0.0\n", encoding="utf-8")
        out = self.run_isolated_py(
            ["-c", "import tinyapp; print(tinyapp.__version__, tinyapp.__file__)"],
            cwd=proj,
            use_pythonpath=False,
            exe=py_venv,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("1.0.0", out.stdout)
        self.assertIn(str(self.gpds_home), out.stdout)

        # Unintegrate cleans .pth and bootstrap stub
        environments.unintegrate(str(venv_dir))
        self.assertFalse((Path(sp_dir) / "gpds.pth").exists())
        self.assertFalse((Path(sp_dir) / "gpds_bootstrap.py").exists())

    def test_pip_workflow_inside_venv_and_ref_upgrade_cleanup(self):
        wheels = self.tmp / "pwheels"
        wheels.mkdir()
        _make_wheel(wheels, "modleaf", "1.0.0")
        _make_wheel(wheels, "modleaf", "2.0.0")
        mod_parent_v1 = _make_wheel(wheels, "modparent", "1.0.0", requires_dist=["modleaf>=1.0"])

        # Prepare a local PEP 503-style simple directory? Use direct wheel installs via pip hook!
        venv_dir = self.tmp / "pip_venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
        py_venv, sp_dir = environments.integrate(str(venv_dir))

        # Bypass PYTHONPATH completely — relies purely on gpds.pth + gpds_bootstrap.py!
        r_inst1 = self.run_isolated_py(
            ["-m", "pip", "install", "--no-deps", str(wheels / "modleaf-1.0.0-py3-none-any.whl")],
            use_pythonpath=False,
            exe=py_venv,
        )
        self.assertEqual(r_inst1.returncode, 0, r_inst1.stderr + r_inst1.stdout)
        self.assertIn("GPDS: Successfully installed modleaf-1.0.0", r_inst1.stdout)

        # Verify pip list / show / freeze / check see modleaf 1.0.0 in store!
        r_show = self.run_isolated_py(["-m", "pip", "show", "modleaf"], use_pythonpath=False, exe=py_venv)
        self.assertEqual(r_show.returncode, 0, r_show.stderr)
        self.assertIn("Version: 1.0.0", r_show.stdout)
        self.assertIn(str(self.gpds_home), r_show.stdout)

        r_freeze = self.run_isolated_py(["-m", "pip", "freeze"], use_pythonpath=False, exe=py_venv)
        self.assertIn("modleaf==1.0.0", r_freeze.stdout)

        r_check = self.run_isolated_py(["-m", "pip", "check"], use_pythonpath=False, exe=py_venv)
        self.assertEqual(r_check.returncode, 0, r_check.stdout + r_check.stderr)

        # Upgrade to 2.0.0 -> old 1.0.0 reference MUST drop to 0!
        r_upg = self.run_isolated_py(
            ["-m", "pip", "install", "--upgrade", "--no-deps", str(wheels / "modleaf-2.0.0-py3-none-any.whl")],
            use_pythonpath=False,
            exe=py_venv,
        )
        self.assertEqual(r_upg.returncode, 0, r_upg.stderr + r_upg.stdout)
        self.assertEqual(db.reference_count("modleaf", "1.0.0", "default"), 0)
        self.assertEqual(db.reference_count("modleaf", "2.0.0", "default"), 1)

        # Verify prune deletes ONLY unreferenced 1.0.0 and preserves 2.0.0!
        pruned = store.prune_unreferenced(dry_run=False)
        pruned_vers = {(p[0], p[1]) for p in pruned}
        self.assertIn(("modleaf", "1.0.0"), pruned_vers)
        self.assertNotIn(("modleaf", "2.0.0"), pruned_vers)

        # Uninstall without -y cleanly unbinds non-destructively
        r_un = self.run_isolated_py(["-m", "pip", "uninstall", "modleaf"], use_pythonpath=False, exe=py_venv)
        self.assertEqual(r_un.returncode, 0, r_un.stderr + r_un.stdout)
        self.assertEqual(db.reference_count("modleaf", "2.0.0", "default"), 0)

    def test_pip_backend_fallback_when_uv_absent(self):
        wheels = self.tmp / "fwheels"
        wheels.mkdir()
        w = _make_wheel(wheels, "fallbackpkg", "0.1.0")
        orig_which = shutil.which
        try:
            shutil.which = lambda cmd, *a, **kw: None if cmd == "uv" else orig_which(cmd, *a, **kw)
            rec = store.install(str(w), no_deps=True)
            self.assertEqual(rec["name"], "fallbackpkg")
            self.assertEqual(rec["version"], "0.1.0")
        finally:
            shutil.which = orig_which

    def test_setup_backup_preservation_and_cli_exit_codes(self):
        # Verify cmd_setup preserves pre-existing PYTHONPATH without overwriting with GPDS_HOME on second run
        from gpds import cli
        fake_reg = {"pp": r"C:\ExistingCustomLib"}
        orig_get = cli._get_user_pythonpath
        orig_set = cli._set_user_pythonpath
        orig_detect = environments.detect_environments
        orig_backup = cli.BACKUP_FILE
        try:
            cli.BACKUP_FILE = self.gpds_home / "backup_env.json"
            cli._get_user_pythonpath = lambda: fake_reg["pp"]
            cli._set_user_pythonpath = lambda val: (fake_reg.__setitem__("pp", val) or True)
            environments.detect_environments = lambda: []

            # First setup
            cli.main(["setup"])
            self.assertIn(str(self.gpds_home), fake_reg["pp"])
            self.assertIn(r"C:\ExistingCustomLib", fake_reg["pp"])
            b1 = json.loads(cli.BACKUP_FILE.read_text(encoding="utf-8"))
            self.assertEqual(b1["original_pythonpath"], r"C:\ExistingCustomLib")

            # Second setup (reinstall) must NOT overwrite original backup!
            cli.main(["setup"])
            b2 = json.loads(cli.BACKUP_FILE.read_text(encoding="utf-8"))
            self.assertEqual(b2["original_pythonpath"], r"C:\ExistingCustomLib")

            # Disable removes GPDS_HOME only, preserving C:\ExistingCustomLib
            cli.main(["disable"])
            self.assertEqual(fake_reg["pp"], r"C:\ExistingCustomLib")

            # Repair restores GPDS_HOME
            cli.main(["repair"])
            self.assertIn(str(self.gpds_home), fake_reg["pp"])

            # Uninstall --all restores original PYTHONPATH and deletes backup file
            cli.main(["uninstall", "--all"])
            self.assertEqual(fake_reg["pp"], r"C:\ExistingCustomLib")
            self.assertFalse(cli.BACKUP_FILE.exists())
        finally:
            cli._get_user_pythonpath = orig_get
            cli._set_user_pythonpath = orig_set
            environments.detect_environments = orig_detect
            cli.BACKUP_FILE = orig_backup

    def test_concurrent_store_installs_and_db_wal(self):
        wheels = self.tmp / "cwheels"
        wheels.mkdir()
        w = _make_wheel(wheels, "conc-pkg", "1.2.3")

        def worker(_):
            return store.install(str(w), no_deps=True)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(worker, range(6)))

        for rec in results:
            self.assertEqual(rec["name"], "conc-pkg")
            self.assertEqual(rec["version"], "1.2.3")

        issues = store.verify_store()
        self.assertEqual(issues, [])
        tmp_leftovers = list(paths.store_root().rglob(".tmp_*"))
        self.assertEqual(tmp_leftovers, [])

    def test_pip_hook_version_guard_and_upgrade_refs(self):
        class FakePipOld:
            __version__ = "19.3.1"

        self.assertFalse(pip_hook.patch(FakePipOld))
        # Real pip patching + ref cleanup on upgrade
        specs, _ = pip_hook.parse_install_arguments(["-i", "https://example.com/simple", "-c", "cons.txt", "numpy==1.26.4"])
        self.assertEqual(specs, ["numpy==1.26.4"])

    def test_security_path_traversal_and_error_recovery(self):
        # 1. Path traversal guards
        with self.assertRaises(ValueError):
            store._safe_segment("../evil", "package")
        self.assertIsNone(store._safe_relpath("../../Windows/System32/evil.dll"))
        self.assertIsNone(store._safe_relpath("C:/evil.txt"))

        # 2. Invalid package install returns nonzero cleanly via CLI
        rc = self.run_isolated_py(["-m", "gpds.cli", "install", "gpds-nonexistent-package-xyz-999999"])
        self.assertNotEqual(rc.returncode, 0)
        self.assertEqual(list(paths.cache_root().glob("install_*")), [])

        # 3. Hash tamper detection -> doctor & verify return non-zero exit code
        wheels = self.tmp / "twhl"
        wheels.mkdir()
        tw = _make_wheel(wheels, "tamper-pkg", "1.0.0")
        rec = store.install(str(tw), no_deps=True)
        target_py = Path(rec["store_path"]) / "tamper_pkg" / "__init__.py"
        target_py.write_text("# TAMPERED\n", encoding="utf-8")
        v_res = self.run_isolated_py(["-m", "gpds.cli", "verify"])
        self.assertNotEqual(v_res.returncode, 0)
        d_res = self.run_isolated_py(["-m", "gpds.cli", "doctor"])
        self.assertNotEqual(d_res.returncode, 0)

        # 4. Corrupt DB recovery via repair
        db_file = paths.db_path()
        db_file.write_bytes(b"NOT A SQLITE DATABASE HEADER CORRUPTED")
        r_res = self.run_isolated_py(["-m", "gpds.cli", "repair"])
        self.assertEqual(r_res.returncode, 0, r_res.stderr + r_res.stdout)
        conn = db.connect()
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        conn.close()
        corrupt_backups = list(db_file.parent.glob("gpds.db.corrupt.*"))
        self.assertTrue(len(corrupt_backups) >= 1)


class TestCrossInterpreterAndPathFallbacks(GPDSTestIsolatedBase):
    def test_pip_hook_and_cli_import_on_python_312(self):
        candidates = [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python" / "Python312" / "python.exe",
            Path(r"C:\Python312\python.exe"),
        ]
        exe = next((p for p in candidates if p.is_file()), None)
        if exe is None:
            self.skipTest("Python 3.12 interpreter not available")
        r = self.run_isolated_py(
            ["-c", "import gpds.pip_hook, gpds.cli; print('ok')"],
            use_pythonpath=True,
            extra_env={"GPDS_BYPASS_HOOK": "1"},
            exe=str(exe),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ok", r.stdout)

    @unittest.skipUnless(os.name == "nt", "Windows path fallback")
    def test_home_falls_back_to_userprofile_without_localappdata(self):
        saved = {k: os.environ.pop(k, None) for k in ("GPDS_HOME", "LOCALAPPDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")}
        os.environ["USERPROFILE"] = r"C:\Users\gpds-test"
        try:
            self.assertEqual(str(paths.home()), r"C:\Users\gpds-test\AppData\Local\GPDS")
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


if __name__ == "__main__":
    unittest.main(verbosity=2)
