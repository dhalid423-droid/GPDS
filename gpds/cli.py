"""
GPDS Command Line Interface.
Supports full lifecycle management, dependency inspection,
hardware detection, package operations, and repair/diagnostics.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, db, environments, paths, project, store
from .hardware import get_hardware_profile
from .pep440 import SimpleSpecifierSet, canonicalize_name, parse_requirement

BACKUP_FILE = paths.home() / "backup_env.json"


def _get_user_pythonpath() -> str:
    """Reads current user PYTHONPATH from Windows Registry or environment."""
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ)
            val, _ = winreg.QueryValueEx(key, "PYTHONPATH")
            winreg.CloseKey(key)
            return val or ""
        except Exception:
            return ""
    return os.environ.get("PYTHONPATH", "")


def _broadcast_env_change():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 2, 1000, None)
        except Exception:
            pass


def _set_user_pythonpath(new_val: str) -> bool:
    """Sets user PYTHONPATH in Windows Registry."""
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE)
            if new_val:
                winreg.SetValueEx(key, "PYTHONPATH", 0, winreg.REG_EXPAND_SZ, new_val)
            else:
                try:
                    winreg.DeleteValue(key, "PYTHONPATH")
                except FileNotFoundError:
                    pass
            winreg.CloseKey(key)
            _broadcast_env_change()
            return True
        except Exception as e:
            print(f"Error setting registry PYTHONPATH: {e}", file=sys.stderr)
            return False
    return True


def _deploy_runtime_payload() -> Path:
    """Deploys sitecustomize.py and gpds/*.py into GPDS_HOME so global integration works standalone."""
    home = paths.home()
    pkg_src = Path(__file__).parent.resolve()

    bundled_sc = pkg_src / "sitecustomize.py"
    target_sc = home / "sitecustomize.py"
    if bundled_sc.exists():
        target_sc.write_text(bundled_sc.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        target_sc.write_text(
            "import os, sys\n"
            "h = os.environ.get('GPDS_HOME') or os.path.join(os.environ.get('LOCALAPPDATA', ''), 'GPDS')\n"
            "if h not in sys.path: sys.path.insert(0, h)\n"
            "try:\n    import gpds.bootstrap as _b; _b.activate()\nexcept Exception: pass\n",
            encoding="utf-8",
        )

    pkg_dst = (home / "gpds").resolve()
    if pkg_src != pkg_dst:
        pkg_dst.mkdir(parents=True, exist_ok=True)
        for py_file in pkg_src.glob("*.py"):
            shutil.copy2(str(py_file), str(pkg_dst / py_file.name))

    return target_sc


def _deploy_shims() -> Path:
    """Deploys project-aware Windows command shims into GPDS_HOME/shims without altering global PATH."""
    shims_dir = paths.shims_root()
    shims_dir.mkdir(parents=True, exist_ok=True)
    py_exe = sys.executable

    if os.name == "nt":
        pip_shim = (
            "@echo off\r\n"
            "setlocal\r\n"
            "set \"_GPDS_FOUND=0\"\r\n"
            "set \"_DIR=%CD%\"\r\n"
            "for /L %%I in (1,1,5) do (\r\n"
            "  if exist \"!_DIR!\\gpds.toml\" set \"_GPDS_FOUND=1\"\r\n"
            "  if exist \"%_DIR%\\gpds.toml\" set \"_GPDS_FOUND=1\"\r\n"
            "  if exist \"%_DIR%\\gpds.lock\" set \"_GPDS_FOUND=1\"\r\n"
            "  if exist \"%_DIR%\\requirements.txt\" set \"_GPDS_FOUND=1\"\r\n"
            "  if exist \"%_DIR%\\pyproject.toml\" set \"_GPDS_FOUND=1\"\r\n"
            ")\r\n"
            f"\"{py_exe}\" -c \"import os,sys; sys.exit(0 if __import__('gpds.project', fromlist=['find_project_root']).find_project_root() else 1)\" >nul 2>&1\r\n"
            "if %ERRORLEVEL%==0 (\r\n"
            f"  \"{py_exe}\" -m gpds.cli pip %*\r\n"
            "  exit /b %ERRORLEVEL%\r\n"
            ") else (\r\n"
            "  set \"GPDS_BYPASS_HOOK=1\"\r\n"
            f"  \"{py_exe}\" -m pip %*\r\n"
            "  exit /b %ERRORLEVEL%\r\n"
            ")\r\n"
        )
        # Clean, reliable shim using python project detector without delayed expansion issues
        pip_shim = (
            "@echo off\r\n"
            "setlocal\r\n"
            "if exist \"%CD%\\gpds.toml\" goto :gpds_pip\r\n"
            "if exist \"%CD%\\gpds.lock\" goto :gpds_pip\r\n"
            "if exist \"%CD%\\requirements.txt\" goto :gpds_pip\r\n"
            "if exist \"%CD%\\pyproject.toml\" goto :gpds_pip\r\n"
            f"\"{py_exe}\" -c \"import sys; from gpds.project import find_project_root; sys.exit(0 if find_project_root() else 1)\" >nul 2>&1\r\n"
            "if %ERRORLEVEL%==0 goto :gpds_pip\r\n"
            "set \"GPDS_BYPASS_HOOK=1\"\r\n"
            f"\"{py_exe}\" -m pip %*\r\n"
            "exit /b %ERRORLEVEL%\r\n"
            ":gpds_pip\r\n"
            f"\"{py_exe}\" -m gpds.cli pip %*\r\n"
            "exit /b %ERRORLEVEL%\r\n"
        )
        (shims_dir / "pip.cmd").write_text(pip_shim, encoding="utf-8")
        (shims_dir / "pip3.cmd").write_text(pip_shim, encoding="utf-8")
        py_shim = (
            "@echo off\r\n"
            f"\"{py_exe}\" -m gpds.cli run -- \"{py_exe}\" %*\r\n"
            "exit /b %ERRORLEVEL%\r\n"
        )
        (shims_dir / "gpds-python.cmd").write_text(py_shim, encoding="utf-8")
    return shims_dir


def cmd_setup(args):
    """Initializes GPDS directories, installs sitecustomize.py + runtime, and configures persistent PYTHONPATH."""
    print("=== GPDS Setup ===")
    paths.ensure_dirs()
    gph = str(paths.home())

    current_pp = _get_user_pythonpath()
    # Preserve pre-GPDS PYTHONPATH on repeated setup calls
    if not BACKUP_FILE.exists():
        clean_parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip() and p.strip().lower() != gph.lower()]
        backup_data = {
            "original_pythonpath": os.pathsep.join(clean_parts),
            "gpds_home": gph,
        }
        try:
            BACKUP_FILE.write_text(json.dumps(backup_data, indent=2), encoding="utf-8")
            print(f"Backed up original PYTHONPATH configuration to: {BACKUP_FILE}")
        except Exception as e:
            print(f"Warning: could not write backup: {e}")

    target_sc = _deploy_runtime_payload()
    print(f"Deployed runtime & sitecustomize hook: {target_sc}")
    shims_dir = _deploy_shims()
    print(f"Deployed project-aware command shims: {shims_dir}")

    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip()]
    if not any(p.lower() == gph.lower() for p in parts):
        parts.append(gph)
        new_pp = os.pathsep.join(parts)
        if _set_user_pythonpath(new_pp):
            print(f"Configured persistent user PYTHONPATH with GPDS_HOME: {gph}")
        else:
            print("Failed to update registry. You can manually set PYTHONPATH to include GPDS_HOME.", file=sys.stderr)
            return 1
    else:
        print(f"PYTHONPATH already includes GPDS_HOME: {gph}")

    db.connect().close()
    try:
        if getattr(args, "refresh", False):
            envs = environments.detect_environments(refresh=True)
        else:
            envs = environments.detect_environments()
        print(f"Environment registry ready ({len(envs)} interpreter(s)).")
    except Exception as e:
        print(f"Notice during environment scan: {e}")

    print("\nGPDS setup complete! Restart your terminals to apply global integration.")
    return 0


def cmd_status(args):
    """Displays comprehensive GPDS operational status and health summary."""
    gph = paths.home()
    print("=== GPDS Operational Status ===")
    print(f"GPDS Version:    {__version__}")
    print(f"GPDS Home:       {gph}")
    print(f"Store Path:      {paths.store_root()} (exists: {paths.store_root().exists()})")
    print(f"Database:        {paths.db_path()} (exists: {paths.db_path().exists()})")

    size_bytes = store.store_size_bytes()
    pkgs = db.list_packages()
    envs = db.list_envs()
    print(f"Storage Usage:   {size_bytes / (1024 * 1024):.2f} MB ({len(pkgs)} packages, {len(envs)} environments registered)")

    user_pp = _get_user_pythonpath()
    in_reg = str(gph).lower() in [p.strip().lower() for p in user_pp.split(os.pathsep) if p.strip()]
    in_env = str(gph).lower() in [p.strip().lower() for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p.strip()]
    print(f"PYTHONPATH (Registry): {'ACTIVE' if in_reg else 'NOT CONFIGURED'}")
    print(f"PYTHONPATH (Session):  {'ACTIVE' if in_env else 'NOT CONFIGURED'}")

    profile = get_hardware_profile()
    gpu = profile["gpu"]
    if gpu["has_gpu"]:
        print(f"GPU Hardware:    {gpu['gpu_name']} (Driver: {gpu['driver_version']}, Max CUDA: {gpu['max_cuda_version']})")
    else:
        print("GPU Hardware:    No NVIDIA GPU detected (CPU mode active)")
    tk = profile["cuda_toolkit"]
    if tk["installed"]:
        print(f"CUDA Toolkit:    Installed ({tk['version'] or 'detected at ' + tk['cuda_path']})")

    print(f"Current Python:  {sys.executable} (version {sys.version.split()[0]})")
    return 0


def cmd_doctor(args):
    """Runs a complete diagnostic suite and outputs a structured health report."""
    print("=== Running GPDS Doctor Diagnostics ===\n")
    all_ok = True
    full = bool(getattr(args, "full", False))

    for name, p in [("Home", paths.home()), ("Store", paths.store_root()), ("Cache", paths.cache_root()), ("Database Dir", paths.db_path().parent)]:
        if p.exists():
            print(f"[PASS] {name} directory exists: {p}")
        else:
            print(f"[FAIL] {name} directory missing: {p}")
            all_ok = False

    try:
        conn = db.connect()
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        if integrity == "ok":
            print("[PASS] SQLite metadata database integrity: OK")
        else:
            print(f"[FAIL] SQLite database corruption: {integrity}")
            all_ok = False
    except Exception as e:
        print(f"[FAIL] SQLite connection error: {e}")
        all_ok = False

    try:
        package_rows = db.list_packages()
        mode = "full re-hash" if full else "incremental"
        print(f"[ .. ] Verifying {len(package_rows)} stored packages ({mode})...", flush=True)
        stats = {}
        started = time.perf_counter()
        issues = store.verify_store(full=full, stats=stats)
        elapsed = time.perf_counter() - started
        if not issues:
            print(
                f"[PASS] All {len(package_rows)} package files verified on disk "
                f"({stats.get('hashed', 0)} hashed, {stats.get('reused', 0)} unchanged, {elapsed:.2f}s)."
            )
        else:
            print(f"[FAIL] Found {len(issues)} package verification problem(s):")
            for iss in issues:
                print(f"       - {iss[0]} {iss[1]} [{iss[2]}]: {iss[3]}")
            all_ok = False
    except Exception as e:
        print(f"[FAIL] Package verification failed: {e}")
        all_ok = False

    sc = paths.home() / "sitecustomize.py"
    rt_init = paths.home() / "gpds" / "__init__.py"
    if sc.exists() and sc.stat().st_size > 0 and rt_init.exists():
        print(f"[PASS] sitecustomize.py & runtime installed: {sc}")
    else:
        print(f"[FAIL] sitecustomize.py or runtime missing under: {paths.home()}")
        all_ok = False

    user_pp = _get_user_pythonpath()
    if str(paths.home()).lower() in [p.strip().lower() for p in user_pp.split(os.pathsep) if p.strip()]:
        print("[PASS] Persistent user PYTHONPATH configured correctly.")
    else:
        print("[WARN] Persistent user PYTHONPATH does not contain GPDS_HOME. Run 'gpds repair'.")

    uv_path = shutil.which("uv")
    if uv_path:
        print(f"[PASS] Fast package backend (uv) found: {uv_path}")
    else:
        print("[WARN] 'uv' not found in PATH. Package installations fall back to python -m pip.")

    prof = get_hardware_profile(refresh=full)
    if prof["gpu"]["has_gpu"]:
        print(f"[PASS] NVIDIA GPU acceleration: {prof['gpu']['gpu_name']}")
    else:
        print("[INFO] Running in CPU-only mode (No NVIDIA GPU detected).")

    print("\nDoctor check completed.")
    return 0 if all_ok else 1


def cmd_repair(args):
    """Repairs broken directories, corrupt DB, stale temp files, hooks, and persistent PYTHONPATH."""
    print("=== GPDS Repair ===")
    paths.ensure_dirs()
    gph = str(paths.home())

    db.repair_database()
    print("Database integrity validated and repaired.")

    cleaned = store.cleanup_incomplete()
    if cleaned:
        print(f"Cleaned {cleaned} incomplete staging/temp directory(s).")

    target_sc = _deploy_runtime_payload()
    print(f"Repaired runtime & sitecustomize hook: {target_sc}")
    _deploy_shims()

    current_pp = _get_user_pythonpath()
    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip()]
    if not any(p.lower() == gph.lower() for p in parts):
        parts.append(gph)
        new_pp = os.pathsep.join(parts)
        _set_user_pythonpath(new_pp)
        print(f"Repaired user PYTHONPATH in Windows Registry: {new_pp}")
    else:
        print("PYTHONPATH already valid in registry.")

    print("Repair finished successfully.")
    return 0


def cmd_disable(args):
    """Temporarily disables GPDS by removing GPDS_HOME from user PYTHONPATH without deleting files."""
    print("=== GPDS Disable ===")
    gph = str(paths.home())
    current_pp = _get_user_pythonpath()
    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip() and p.strip().lower() != gph.lower()]
    new_pp = os.pathsep.join(parts)
    if _set_user_pythonpath(new_pp):
        print("Removed GPDS_HOME from user PYTHONPATH.")
        print("GPDS is now disabled in new terminal sessions. Run 'gpds repair' or 'gpds setup' to re-enable.")
        return 0
    print("Failed to update registry.", file=sys.stderr)
    return 1


def cmd_uninstall(args):
    """Uninstalls packages or performs complete removal of GPDS integration."""
    if args.all:
        print("=== GPDS Complete Uninstallation ===")
        if BACKUP_FILE.exists():
            try:
                data = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
                orig = data.get("original_pythonpath", "")
                _set_user_pythonpath(orig)
                BACKUP_FILE.unlink(missing_ok=True)
                print(f"Restored original user PYTHONPATH: '{orig}'")
            except Exception as e:
                print(f"Could not restore backup: {e}")
                cmd_disable(args)
        else:
            cmd_disable(args)

        for e in db.list_envs():
            try:
                environments.unintegrate(e[1])
                print(f"Unintegrated from: {e[1]}")
            except Exception:
                pass

        sc = paths.home() / "sitecustomize.py"
        if sc.exists():
            sc.unlink()

        if getattr(args, "purge", False):
            print("Purging all package store files and metadata...")
            shutil.rmtree(paths.home(), ignore_errors=True)
            print("GPDS data completely removed.")
        else:
            print(f"GPDS disabled. Package store files preserved at: {paths.home()} (use --purge to delete files)")
        return 0

    if not args.spec:
        print("Error: Specify a package to uninstall (e.g. 'gpds uninstall numpy==1.26.4') or use '--all'.", file=sys.stderr)
        return 1

    parsed_name, _, spec_set, _ = parse_requirement(args.spec)
    if not parsed_name:
        print(f"Error: Invalid package specification '{args.spec}'.", file=sys.stderr)
        return 1

    build_filter = args.build
    matching = db.list_packages(parsed_name)
    if not matching:
        print(f"Package '{parsed_name}' is not installed in the Global Store.", file=sys.stderr)
        return 1

    target_records = [
        r for r in matching
        if (not spec_set or spec_set.contains(str(r[1])))
        and (build_filter is None or r[2] == build_filter)
    ]
    if not target_records:
        print(f"No stored package found matching '{args.spec}' [build={build_filter or 'any'}].", file=sys.stderr)
        return 1

    had_refusal = False
    for rec in target_records:
        p_name, p_ver, p_build, p_path = rec[0], rec[1], rec[2], rec[3]
        rc = db.reference_count(p_name, p_ver, p_build)
        if rc > 0 and not getattr(args, "force", False):
            print(f"Refused: {p_name} {p_ver} [{p_build}] is referenced by {rc} active environment(s). Use --force to override.", file=sys.stderr)
            had_refusal = True
            continue

        try:
            for e in db.list_envs():
                if e[3]:
                    store.remove_script_shims(p_path, store.scripts_dir_for_prefix(e[3]))
        except Exception:
            pass
        try:
            store.remove_package_safe(p_name, p_ver, p_build, p_path, force=bool(getattr(args, "force", False)))
            print(f"Removed {p_name} {p_ver} [{p_build}] from Global Store.")
        except Exception as exc:
            print(f"Error removing {p_name} {p_ver} [{p_build}]: {exc}", file=sys.stderr)
            had_refusal = True
    return 1 if had_refusal else 0


def cmd_install(args):
    """Installs a package into the Global Store."""
    try:
        from . import environments as _envs
        # Default to the current interpreter: an explicit `gpds install` is
        # an intentional GPDS action, so it must bind the invoking env.
        # (`_resolve_target_python(None)` already returns sys.executable.)
        _target_python = _envs._resolve_target_python(args.python)
        rec = store.install(
            spec=args.spec,
            python=_target_python,
            build=args.build,
            index_url=getattr(args, "index_url", None),
            extra_index_url=args.extra_index_url,
            constraint_files=getattr(args, "constraint", None),
            no_deps=args.no_deps,
            offline=bool(getattr(args, "offline", False)),
        )
        print(f"Installed {rec['name']} {rec['version']} [{rec.get('build', args.build)}] -> {rec['store_path']}")

        from . import environments, db
        info = environments.probe_python(_target_python)
        if info:
            exe = info["executable"]
            env_id = db.resolve_env_id(exe)
            db.upsert_env({
                "id": env_id,
                "python": exe,
                "version": info["version"],
                "prefix": info["prefix"],
                "site_packages": info["site_packages"],
            })
            db.bind_env_packages_batch(env_id, rec.get("installed_all", [rec]))
            scripts_dir = store.scripts_dir_for_prefix(info["prefix"])
            for item in rec.get("installed_all", [rec]):
                try:
                    store.install_script_shims(item["store_path"], scripts_dir)
                except Exception as exc:
                    print(f"Warning: could not install console scripts for {item['name']}: {exc}", file=sys.stderr)

        proj_root = project.find_project_root() if getattr(args, "project", False) or (Path.cwd() / "gpds.toml").is_file() else None
        if proj_root is not None:
            all_items = rec.get("installed_all", [rec])
            manifest_type = "gpds.toml" if (proj_root / "gpds.toml").is_file() else "requirements"
            db.bind_project_packages_batch(str(proj_root), all_items, manifest_type=manifest_type)
            if (proj_root / "gpds.toml").is_file():
                project.update_toml_dependency(proj_root, rec["name"], f"=={rec['version']}")
        return 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_update(args):
    """Updates a package or installs newest version into Global Store."""
    print(f"Updating '{args.spec}' in Global Store...")
    try:
        from . import environments as _envs

        _target_python = _envs._resolve_target_python(args.python)
        rec = store.install(spec=args.spec, python=_target_python, build=args.build)
        print(f"Updated {rec['name']} to version {rec['version']} [{rec['build']}] -> {rec['store_path']}")
        info = environments.probe_python(_target_python)
        if info:
            exe = info["executable"]
            env_id = db.resolve_env_id(exe)
            db.upsert_env({
                "id": env_id,
                "python": exe,
                "version": info["version"],
                "prefix": info["prefix"],
                "site_packages": info["site_packages"],
            })
            db.bind_env_packages_batch(env_id, rec.get("installed_all", [rec]))
            scripts_dir = store.scripts_dir_for_prefix(info["prefix"])
            for item in rec.get("installed_all", [rec]):
                try:
                    store.install_script_shims(item["store_path"], scripts_dir)
                except Exception as exc:
                    print(f"Warning: could not install console scripts for {item['name']}: {exc}", file=sys.stderr)
        return 0
    except Exception as e:
        print(f"Error updating '{args.spec}': {e}", file=sys.stderr)
        return 1


def cmd_list(args):
    """Lists packages stored in the Global Store."""
    rows = db.get_package_details(args.name)
    if not rows:
        print("No packages found in Global Store.")
        return 0
    ref_counts = db.get_reference_counts_map()
    for r in rows:
        name, ver, bld, sp = r[0], r[1], r[2], r[3]
        sz = r[10]
        rc = ref_counts.get((name, ver, bld), 0)
        sz_str = f" {sz / 1024:.1f}KB" if sz is not None else ""
        print(f"{name} {ver} [{bld}] refs={rc}{sz_str} {sp}")
    return 0


def cmd_environments(args):
    """Lists detected and registered Python environments."""
    if getattr(args, "refresh", False):
        envs = environments.detect_environments(refresh=True)
    else:
        envs = environments.detect_environments()
    if not envs:
        print("No environments detected.")
        return 0
    for e in envs:
        site_packages = e.get("site_packages") or ""
        integrated = bool(site_packages) and (Path(site_packages) / "gpds.pth").exists()
        status = "Integrated (.pth)" if integrated else "Available"
        print(f"{e['python']}  {e['version']}  [{status}]")
    return 0


def cmd_integrate(args):
    """Integrates GPDS into a target virtual environment or Python installation."""
    try:
        py, sp = environments.integrate(args.target)
        print(f"Integrated GPDS into {py}")
        print(f"site-packages: {sp}")
        return 0
    except Exception as e:
        print(f"Error integrating environment: {e}", file=sys.stderr)
        return 1


def cmd_inspect(args):
    """Inspects active Python interpreter and resolved dependency routing for current directory."""
    print("Python Interpreter: ", sys.executable)
    print("Python Version:     ", sys.version.split()[0])
    from . import bootstrap, resolver
    reqs = bootstrap.scan_project_requirements()
    constraints = bootstrap.scan_project_constraints()
    env_reqs = bootstrap.load_env_bound_packages(sys.executable)
    print("Project Requirements:    ", reqs if reqs else "(None detected in cwd)")
    if constraints:
        print("Project Constraints:     ", constraints)
    print("Environment Bindings:    ", env_reqs if env_reqs else "(None)")

    store_pkgs = bootstrap.load_store_packages()
    res = resolver.resolve(reqs, store_pkgs, fallback_specs=env_reqs, constraint_specs=constraints)
    print(f"Resolved Store Packages ({len(res.resolved_paths)}):")
    for pkg_name, (ver, bld, sp) in res.selected.items():
        print(f"  -> {pkg_name}=={ver} [{bld}] ({sp})")
    if res.cycles:
        print(f"Circular Dependencies ({len(res.cycles)}):")
        for cyc in res.cycles:
            print(f"  ~ {' -> '.join(cyc)}")
    if res.missing:
        print(f"Missing Store Packages ({len(res.missing)}):")
        for m in res.missing:
            print(f"  ? {m}")
    if res.runtime_warnings:
        print(f"Runtime Isolation Warnings ({len(res.runtime_warnings)}):")
        for w in res.runtime_warnings:
            print(f"  ! {w}")
    if res.conflicts:
        print(f"Dependency Conflicts ({len(res.conflicts)}):")
        for c in res.conflicts:
            print(f"  ! {c}")
        return 1
    return 0


def _resolve_for_cli(specs, constraints, build_pref=None):
    from . import bootstrap, resolver
    proj_reqs = list(specs) if specs else bootstrap.scan_project_requirements()
    proj_cons = list(constraints) if constraints else bootstrap.scan_project_constraints()
    env_reqs = [] if specs else bootstrap.load_env_bound_packages(sys.executable)
    store_pkgs = bootstrap.load_store_packages()
    return proj_reqs, resolver.resolve(
        proj_reqs,
        store_pkgs,
        fallback_specs=env_reqs,
        constraint_specs=proj_cons,
        build_preference=build_pref,
    )


def cmd_resolve(args):
    """Dry-run dependency resolution for project or explicit specs."""
    reqs, res = _resolve_for_cli(args.specs, getattr(args, "constraint", None), getattr(args, "build", None))
    if getattr(args, "json", False):
        payload = {
            "requirements": reqs,
            "selected": {k: {"version": str(v[0]), "build": v[1], "store_path": v[2]} for k, v in res.selected.items()},
            "missing": res.missing,
            "conflicts": res.conflicts,
            "cycles": res.cycles,
            "runtime_warnings": res.runtime_warnings,
        }
        print(json.dumps(payload, indent=2))
        return 1 if res.conflicts else 0

    print("=== GPDS Dependency Resolution ===")
    print("Input Specs:", reqs if reqs else "(None)")
    if res.selected:
        print(f"Resolved ({len(res.selected)}):")
        for k, (ver, bld, sp) in res.selected.items():
            print(f"  {k}=={ver} [{bld}] -> {sp}")
    if res.missing:
        print(f"Missing ({len(res.missing)}):")
        for m in res.missing:
            print(f"  ? {m}")
    if res.cycles:
        print(f"Cycles ({len(res.cycles)}):")
        for cyc in res.cycles:
            print(f"  ~ {' -> '.join(cyc)}")
    if res.conflicts:
        print(f"Conflicts ({len(res.conflicts)}):")
        for c in res.conflicts:
            print(f"  ! {c}")
        return 1
    return 0


def cmd_conflicts(args):
    """Checks for dependency conflicts, missing packages, cycles, and runtime isolation issues."""
    _reqs, res = _resolve_for_cli([], None)
    issues = len(res.conflicts) + len(res.runtime_warnings) + (len(res.missing) if getattr(args, "strict", False) else 0)
    if getattr(args, "json", False):
        print(json.dumps({
            "conflicts": res.conflicts,
            "missing": res.missing,
            "cycles": res.cycles,
            "runtime_warnings": res.runtime_warnings,
        }, indent=2))
        return 1 if issues > 0 else 0

    if not res.conflicts and not res.missing and not res.cycles and not res.runtime_warnings:
        print("No dependency conflicts, missing packages, or isolation issues detected.")
        return 0
    if res.conflicts:
        print(f"Conflicts ({len(res.conflicts)}):")
        for c in res.conflicts:
            print(f"  [CONFLICT] {c}")
    if res.missing:
        print(f"Missing Store Dependencies ({len(res.missing)}):")
        for m in res.missing:
            print(f"  [MISSING]  {m}")
    if res.cycles:
        print(f"Circular Dependencies ({len(res.cycles)}):")
        for cyc in res.cycles:
            print(f"  [CYCLE]    {' -> '.join(cyc)}")
    if res.runtime_warnings:
        print(f"Runtime Isolation Warnings ({len(res.runtime_warnings)}):")
        for w in res.runtime_warnings:
            print(f"  [ISOLATION] {w}")
    return 1 if (res.conflicts or res.runtime_warnings) else 0


def cmd_graph(args):
    """Visualizes the resolved dependency graph as ASCII tree, DOT, or JSON."""
    from . import resolver
    specs = [args.package] if getattr(args, "package", None) else []
    _reqs, res = _resolve_for_cli(specs, None)
    fmt = getattr(args, "format", "tree")
    if fmt == "json":
        print(json.dumps({
            "nodes": {k: {"version": str(v[0]), "build": v[1]} for k, v in res.selected.items()},
            "edges": res.edges,
            "cycles": res.cycles,
        }, indent=2))
    elif fmt == "dot":
        print("digraph gpds {")
        for parent, deps in res.edges.items():
            p_ver = res.selected[parent][0] if parent in res.selected else ""
            for d in deps:
                d_name = d.split("==", 1)[0]
                print(f'  "{parent}=={p_ver}" -> "{d}";')
        print("}")
    else:
        print(resolver.format_graph_tree(res))
    return 1 if res.conflicts else 0


def cmd_check(args):
    """Verifies that database records match physical directories on disk and no incomplete dirs exist."""
    rows = db.list_packages()
    missing = 0
    for r in rows:
        if not Path(r[3]).exists():
            missing += 1
            print("MISSING ON DISK:", r[0], r[1], r[3])
    tmp_dirs = list(paths.store_root().rglob(".tmp_*")) if paths.store_root().exists() else []
    if tmp_dirs:
        print(f"INCOMPLETE TEMP DIRS: {len(tmp_dirs)} (run 'gpds repair')")
    print(f"Checked {len(rows)} packages, {missing} missing.")
    return 1 if (missing > 0 or tmp_dirs) else 0


def cmd_init(args):
    """Initializes a GPDS-managed project with gpds.toml."""
    target = Path(getattr(args, "path", None) or Path.cwd()).resolve()
    toml_path = project.init_project(target, name=getattr(args, "name", None))
    print(f"Initialized GPDS project manifest: {toml_path}")
    return 0


def cmd_run(args):
    """Runs a command in an isolated project runtime with process leases and separate __pycache__."""
    cmd = list(args.cmd or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("Error: Specify a command to execute (e.g. 'gpds run -- python main.py').", file=sys.stderr)
        return 1

    from . import bootstrap, resolver
    proj_root, proj_reqs, proj_cons, build_pref = bootstrap.scan_project_context()
    env_reqs = bootstrap.load_env_bound_packages(sys.executable)
    store_pkgs = bootstrap.load_store_packages()
    res = resolver.resolve(
        proj_reqs,
        store_pkgs,
        fallback_specs=env_reqs,
        constraint_specs=proj_cons,
        build_preference=build_pref,
    )
    allow_fallback = os.environ.get("GPDS_ALLOW_SYSTEM_FALLBACK") == "1" or bool(getattr(args, "allow_system_fallback", False))
    if res.conflicts:
        for c in res.conflicts:
            print(f"GPDS dependency conflict: {c}", file=sys.stderr)
        return 1
    if res.missing and not allow_fallback:
        print("GPDS error: Missing required dependencies in Global Store:", file=sys.stderr)
        for m in res.missing:
            print(f"  - {m}", file=sys.stderr)
        print("Install missing dependencies with 'gpds pip install <spec>' or set GPDS_ALLOW_SYSTEM_FALLBACK=1.", file=sys.stderr)
        return 1

    if proj_root is not None and (proj_root / "gpds.toml").is_file() and res.selected:
        project.write_lockfile(proj_root, res.selected)

    child_env = dict(os.environ)
    child_env["GPDS_HOME"] = str(paths.home())
    if proj_root is not None:
        child_env["GPDS_PROJECT_ROOT"] = str(proj_root)
    pycache_dir = project.runtime_pycache_dir(proj_root, fallback_key=sys.executable)
    child_env["PYTHONPYCACHEPREFIX"] = str(pycache_dir)

    gph = str(paths.home())
    existing_pp = child_env.get("PYTHONPATH", "")
    pp_parts = [p for p in existing_pp.split(os.pathsep) if p]
    if not any(p.lower() == gph.lower() for p in pp_parts):
        pp_parts.insert(0, gph)
    child_env["PYTHONPATH"] = os.pathsep.join(pp_parts)

    # Resolve 'python' / 'python3' to sys.executable when appropriate so current interpreter matches
    if cmd[0] in ("python", "python3") and not os.path.isabs(cmd[0]):
        cmd[0] = sys.executable

    proj_id = db.resolve_project_id(str(proj_root)) if proj_root else db.resolve_env_id(sys.executable)
    lease_items = [
        {"name": name, "version": str(info[0]), "build": info[1]}
        for name, info in res.selected.items()
    ]
    # Acquire pre-launch lease on parent PID before Popen to eliminate GC race window
    pre_lease_ids, unavail = db.acquire_leases_checked(os.getpid(), proj_id, lease_items)
    if unavail:
        db.release_leases(lease_ids=pre_lease_ids)
        print(f"GPDS error: Package(s) currently unavailable due to concurrent removal: {unavail}", file=sys.stderr)
        return 1
    child_lease_ids = []
    try:
        proc = subprocess.Popen(cmd, env=child_env)
        child_lease_ids = db.acquire_leases(proc.pid, proj_id, lease_items)
        db.release_leases(lease_ids=pre_lease_ids)
        pre_lease_ids = []
        return proc.wait()
    finally:
        if pre_lease_ids:
            db.release_leases(lease_ids=pre_lease_ids)
        if child_lease_ids:
            db.release_leases(lease_ids=child_lease_ids)


def cmd_pip(args):
    """Project-aware pip integration without monkeypatching pip internals."""
    pip_args = list(args.pip_args or [])
    if not pip_args:
        print("Error: Specify a pip subcommand (e.g. 'gpds pip install numpy==1.26.4').", file=sys.stderr)
        return 1

    subcmd = pip_args[0].lower()
    rest = pip_args[1:]
    proj_root = project.find_project_root()

    if subcmd == "install":
        from . import pip_hook
        # Delegate special flags like --editable / --target / --dry-run to native pip
        if any(a in ("-e", "--editable", "-t", "--target", "--dry-run", "--prefix", "--root") or a.startswith(("--editable=", "--target=")) for a in rest):
            sub_env = dict(os.environ)
            sub_env["GPDS_BYPASS_HOOK"] = "1"
            return subprocess.run([sys.executable, "-m", "pip", "install", *rest], env=sub_env).returncode

        specs, _rfs = pip_hook.parse_install_arguments(rest)
        if not specs:
            sub_env = dict(os.environ)
            sub_env["GPDS_BYPASS_HOOK"] = "1"
            return subprocess.run([sys.executable, "-m", "pip", "install", *rest], env=sub_env).returncode

        opts = pip_hook.extract_pip_install_options(rest)
        no_deps = "--no-deps" in rest or "--no-dependencies" in rest
        offline = opts["no_index"] or "--offline" in rest

        installed_records = []
        batch_items = []
        try:
            rec = store.install(
                spec=specs,
                python=sys.executable,
                build=opts["inferred_build"],
                index_url=opts["index_url"],
                extra_index_urls=opts["extra_index_urls"],
                find_links=opts["find_links"],
                constraint_files=opts["constraint_files"],
                only_binary=opts["only_binary"],
                no_binary=opts["no_binary"],
                no_deps=no_deps,
                offline=offline,
                pre=opts["pre"],
            )
            all_installed = rec.get("installed_all", [rec])
            batch_items.extend(all_installed)
            req_names = {canonicalize_name(parse_requirement(s)[0] or s) for s in specs}
            for item in all_installed:
                if canonicalize_name(item["name"]) in req_names:
                    installed_records.append(item)
            if not installed_records:
                installed_records.append(rec)
            for r in installed_records:
                print(f"GPDS: Installed {r['name']}-{r['version']} [{r['build']}] -> {r['store_path']}")
        except Exception as exc:
            print(f"GPDS pip install error for '{' '.join(specs)}': {exc}", file=sys.stderr)
            return 1

        if batch_items:
            if proj_root is not None:
                mtype = "gpds.toml" if (proj_root / "gpds.toml").is_file() else "requirements"
                db.bind_project_packages_batch(str(proj_root), batch_items, manifest_type=mtype)
                if (proj_root / "gpds.toml").is_file():
                    for rec in installed_records:
                        project.update_toml_dependency(proj_root, rec["name"], f"=={rec['version']}")
            else:
                env_id = db.resolve_env_id(sys.executable)
                db.upsert_env({
                    "id": env_id,
                    "python": sys.executable,
                    "version": sys.version.split()[0],
                    "prefix": sys.prefix,
                    "site_packages": "",
                })
                db.bind_env_packages_batch(env_id, batch_items)

        if installed_records:
            print("Successfully installed " + ", ".join(f"{r['name']}-{r['version']}" for r in installed_records))
        return 0

    if subcmd == "uninstall":
        from . import pip_hook
        pkgs, _ = pip_hook.parse_install_arguments(rest)
        names = [canonicalize_name(parse_requirement(p)[0] or p) for p in pkgs if p]
        if not names:
            return 1
        removed = []
        for cname in names:
            if proj_root is not None:
                unbound = db.unbind_project_package(str(proj_root), cname)
                if unbound:
                    project.remove_toml_dependency(proj_root, cname)
                    ver, bld = unbound[0]
                    rc = db.reference_count(cname, ver, bld)
                    removed.append(f"{cname}-{ver}")
                    print(f"GPDS: Unbound {cname} {ver} from project '{proj_root.name}' (remaining refs: {rc}).")
                    continue
            env_id = db.resolve_env_id(sys.executable)
            env_pkgs = {canonicalize_name(r[0]): (r[1], r[2]) for r in db.get_env_packages(env_id)}
            if cname in env_pkgs:
                ver, bld = env_pkgs[cname]
                db.remove_env_package(env_id, cname)
                db.remove_reference(env_id, cname, ver, bld)
                rc = db.reference_count(cname, ver, bld)
                removed.append(f"{cname}-{ver}")
                print(f"GPDS: Unbound {cname} {ver} from environment (remaining refs: {rc}).")
        if removed:
            print("Successfully uninstalled " + ", ".join(removed))
            return 0
        print("No matching GPDS-bound packages found.", file=sys.stderr)
        return 1

    # Inspection commands (list, show, freeze, check, etc.) run against active resolved store paths
    from . import bootstrap, resolver
    _root, proj_reqs, proj_cons, build_pref = bootstrap.scan_project_context()
    env_reqs = bootstrap.load_env_bound_packages(sys.executable)
    res = resolver.resolve(
        proj_reqs,
        bootstrap.load_store_packages(),
        fallback_specs=env_reqs,
        constraint_specs=proj_cons,
        build_preference=build_pref,
    )
    sub_env = dict(os.environ)
    sub_env["GPDS_BYPASS_HOOK"] = "1"
    existing_pp = [p for p in sub_env.get("PYTHONPATH", "").split(os.pathsep) if p]
    sub_env["PYTHONPATH"] = os.pathsep.join(list(res.resolved_paths) + existing_pp)
    return subprocess.run([sys.executable, "-m", "pip", subcmd, *rest], env=sub_env).returncode


def cmd_leases(args):
    """Lists active process leases protecting in-use store packages."""
    if getattr(args, "clean", False):
        reaped = db.reap_dead_leases()
        print(f"Reaped {reaped} stale process lease(s).")
    leases = db.list_active_leases()
    if not leases:
        print("No active process leases.")
        return 0
    now = time.time()
    print(f"Active Process Leases ({len(leases)}):")
    for _lid, pid, proj_id, pkg, ver, bld, started, _hb in leases:
        age = max(0.0, now - float(started or now))
        print(f"  PID={pid:<7} {pkg}=={ver} [{bld}] project={proj_id[:8]} age={age:.1f}s")
    return 0


def cmd_storage(args):
    """Displays comprehensive storage, deduplication, sharing, and reclaimable space metrics."""
    a = db.get_storage_analytics()
    actual_disk = store.store_size_bytes()
    mb = 1024 * 1024
    print("=== GPDS Storage & Deduplication Report ===")
    print(f"Total Global Storage (Disk):   {actual_disk / mb:.2f} MB ({actual_disk} bytes)")
    print(f"Logical Package Storage:       {a['total_logical_bytes'] / mb:.2f} MB")
    print(f"Blob Deduplication Saved:      {a['dedup_saved_bytes'] / mb:.2f} MB")
    print(f"Unique Package Storage:        {a['unique_package_bytes'] / mb:.2f} MB")
    print(f"Shared Package Storage:        {a['shared_package_bytes'] / mb:.2f} MB")
    print(f"Duplicate Storage Avoided:     {a['duplicate_avoided_bytes'] / mb:.2f} MB")
    print(f"Stored Packages:               {a['package_count']}")
    print(f"Registered Environments:       {a['env_count']}")
    print(f"Registered Projects:           {a['project_count']}")
    print(f"Unused Packages:               {len(a['unused_packages'])}")
    print(f"Potential Space Recoverable:   {a['reclaimable_bytes'] / mb:.2f} MB")

    if a["by_version"]:
        print("\nPackages by Version:")
        for item in a["by_version"]:
            print(
                f"  {item['name']} {item['version']} [{item['build']}]: "
                f"{item['size_bytes'] / 1024:.1f} KB "
                f"(projects={item['project_refs']}, envs={item['env_refs']}, leases={item['active_leases']})"
            )

    if a["projects"]:
        print("\nProjects Referencing Store:")
        for _pid, root_p, pname, cnt in a["projects"]:
            print(f"  {pname} ({root_p}): {cnt} package reference(s)")
    return 0


def cmd_prune(args):
    """Safely deletes packages with 0 active references."""
    pruned = store.prune_unreferenced(dry_run=args.dry_run)
    if not pruned:
        print("No unreferenced packages to prune.")
        return 0
    total_freed = sum(p[3] for p in pruned)
    for name, ver, bld, sz in pruned:
        status = "Would remove" if args.dry_run else "Removed"
        print(f"{status}: {name} {ver} [{bld}] ({sz / 1024:.1f} KB)")
    print(f"Total space {'reclaimable' if args.dry_run else 'freed'}: {total_freed / (1024 * 1024):.2f} MB")
    return 0


def cmd_cache_clean(args):
    """Cleans temporary download staging cache."""
    cache = paths.cache_root()
    if cache.exists():
        shutil.rmtree(cache, ignore_errors=True)
        cache.mkdir(parents=True, exist_ok=True)
    print("Cache cleaned.")
    return 0


def cmd_cache_list(args):
    """Lists cached wheels and temporary staging directories."""
    cache = paths.cache_root()
    if not cache.exists():
        print("Cache is empty.")
        return 0
    files = [p for p in cache.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    wheels = [p for p in files if p.suffix == ".whl"]
    print(f"Cache Root:   {cache}")
    print(f"Total Files:  {len(files)} ({len(wheels)} wheel(s))")
    print(f"Total Size:   {total / (1024 * 1024):.2f} MB")
    return 0


def cmd_verify(args):
    """Verifies SHA-256 hashes of all packages in the store."""
    full = bool(getattr(args, "full", False))
    stats = {}
    started = time.perf_counter()
    bad = store.verify_store(full=full, stats=stats)
    elapsed = time.perf_counter() - started
    if not bad:
        mode = "full" if full else "incremental"
        print(
            f"All {stats.get('total', 0)} stored packages verified successfully "
            f"({mode}: {stats.get('hashed', 0)} hashed, {stats.get('reused', 0)} unchanged, {elapsed:.2f}s)."
        )
        return 0
    for b in bad:
        print("INTEGRITY ISSUE:", b)
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gpds", description="Global Python Dependency Store")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("setup", help="Configure GPDS persistent environment integration")
    p.add_argument("--refresh", action="store_true", help="Force a fresh Python interpreter scan")
    p.set_defaults(func=cmd_setup)
    sub.add_parser("status", help="Show GPDS operational status").set_defaults(func=cmd_status)
    p = sub.add_parser("doctor", help="Run comprehensive health diagnostics")
    p.add_argument("--full", action="store_true", help="Re-hash every stored package instead of incremental verification")
    p.set_defaults(func=cmd_doctor)
    sub.add_parser("repair", help="Repair broken configuration or hooks").set_defaults(func=cmd_repair)
    sub.add_parser("disable", help="Disable GPDS in terminal sessions").set_defaults(func=cmd_disable)

    p = sub.add_parser("uninstall", help="Uninstall package or GPDS integration")
    p.add_argument("spec", nargs="?", help="Package spec (e.g. numpy==1.26.4)")
    p.add_argument("--build", default=None, help="Specific build tag to remove")
    p.add_argument("--force", action="store_true", help="Force deletion even if referenced")
    p.add_argument("--all", action="store_true", help="Uninstall GPDS system integration completely")
    p.add_argument("--purge", action="store_true", help="Purge all store files during system uninstall")
    p.set_defaults(func=cmd_uninstall)

    p = sub.add_parser("install", help="Install package into Global Store")
    p.add_argument("spec", help="Package specification (e.g. requests>=2.28)")
    p.add_argument("--python", default=None, help="Target Python interpreter")
    p.add_argument("--build", default="default", help="Build tag (default, auto, cpu, cu124, etc.)")
    p.add_argument("-i", "--index-url", default=None, help="Primary package index URL")
    p.add_argument("--extra-index-url", default=None, help="Extra package index URL")
    p.add_argument("-c", "--constraint", action="append", default=None, help="Constraint file path")
    p.add_argument("--no-deps", action="store_true", help="Do not install dependencies")
    p.add_argument("--offline", action="store_true", help="Reuse local store/wheel cache without network")
    p.add_argument("--project", action="store_true", help="Bind installed package to the current project")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("init", help="Initialize gpds.toml in current project")
    p.add_argument("--name", default=None, help="Project name")
    p.add_argument("--path", default=None, help="Project directory")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("run", help="Run a command inside isolated project runtime with process leases")
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute (e.g. -- python main.py)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("pip", help="Run project-aware pip commands against the Global Store")
    p.add_argument("pip_args", nargs=argparse.REMAINDER, help="Arguments passed to pip")
    p.set_defaults(func=cmd_pip)

    p = sub.add_parser("leases", help="Show active Python process leases")
    p.add_argument("--clean", action="store_true", help="Reap leases from exited processes")
    p.set_defaults(func=cmd_leases)

    p = sub.add_parser("update", help="Update package in Global Store")
    p.add_argument("spec", help="Package specification")
    p.add_argument("--python", default=None)
    p.add_argument("--build", default="default")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("list", aliases=["packages"], help="List stored packages")
    p.add_argument("name", nargs="?", help="Filter by package name")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("environments", help="List discovered Python environments")
    p.add_argument("--refresh", action="store_true", help="Force a fresh Python interpreter scan")
    p.set_defaults(func=cmd_environments)

    p = sub.add_parser("integrate", help="Integrate GPDS into target environment")
    p.add_argument("target", nargs="?", help="Target venv or python path")
    p.set_defaults(func=cmd_integrate)

    sub.add_parser("inspect", help="Inspect runtime dependency resolution for cwd").set_defaults(func=cmd_inspect)

    p = sub.add_parser("resolve", help="Dry-run dependency resolution for project or specs")
    p.add_argument("specs", nargs="*", help="Optional package specifications")
    p.add_argument("-c", "--constraint", action="append", default=None, help="Constraint specification")
    p.add_argument("--build", default=None, help="Preferred CUDA/CPU build tag")
    p.add_argument("--json", action="store_true", help="Output JSON")
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("conflicts", help="Detect dependency conflicts, cycles, and isolation issues")
    p.add_argument("--strict", action="store_true", help="Treat missing store packages as failure")
    p.add_argument("--json", action="store_true", help="Output JSON")
    p.set_defaults(func=cmd_conflicts)

    p = sub.add_parser("graph", help="Visualize dependency graph")
    p.add_argument("package", nargs="?", help="Optional root package spec")
    p.add_argument("--format", choices=["tree", "dot", "json"], default="tree", help="Output format")
    p.set_defaults(func=cmd_graph)

    sub.add_parser("check", help="Check database vs filesystem consistency").set_defaults(func=cmd_check)
    sub.add_parser("storage", help="Display storage statistics").set_defaults(func=cmd_storage)

    p = sub.add_parser("prune", aliases=["gc"], help="Safely clean unreferenced packages")
    p.add_argument("--dry-run", action="store_true", help="Report reclaimable space without deleting")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("cache", help="Cache management")
    csub = p.add_subparsers(dest="cache_cmd", required=True)
    csub.add_parser("clean", help="Clean staging cache").set_defaults(func=cmd_cache_clean)
    csub.add_parser("list", help="Show cache usage and cached wheels").set_defaults(func=cmd_cache_list)

    p = sub.add_parser("verify", help="Verify package file hashes")
    p.add_argument("--full", action="store_true", help="Re-hash every stored package instead of incremental verification")
    p.set_defaults(func=cmd_verify)

    args = parser.parse_args(argv)
    paths.ensure_dirs()
    rc = args.func(args)
    if argv is None:
        sys.exit(rc or 0)
    return rc or 0


if __name__ == "__main__":
    main()
