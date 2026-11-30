"""
GPDS Command Line Interface.
Supports full lifecycle management, dependency inspection,
hardware detection, package operations, and repair/diagnostics.
"""
import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

from . import __version__, db, environments, paths, store
from .hardware import get_hardware_profile
from .pep440 import SimpleSpecifierSet, parse_requirement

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

        p = Path(p_path)
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
        db.delete_package(p_name, p_ver, p_build)
        db.remove_all_references_for_package(p_name, p_ver, p_build)
        print(f"Removed {p_name} {p_ver} [{p_build}] from Global Store.")
    return 1 if had_refusal else 0


def cmd_install(args):
    """Installs a package into the Global Store."""
    try:
        from . import environments as _envs
        _target_python = _envs._resolve_target_python(args.python) if args.python else None
        rec = store.install(
            spec=args.spec,
            python=_target_python,
            build=args.build,
            extra_index_url=args.extra_index_url,
            no_deps=args.no_deps,
        )
        print(f"Installed {rec['name']} {rec['version']} [{rec.get('build', args.build)}] -> {rec['store_path']}")

        if args.python:
            from . import environments, db
            python = _target_python
            info = environments.probe_python(python)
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
                existing_bindings = {db.canonicalize_name(p[0]): (p[1], p[2]) for p in db.get_env_packages(env_id)}
                for item in rec.get("installed_all", [rec]):
                    name = db.canonicalize_name(item["name"])
                    version = item["version"]
                    p_build = item["build"]
                    store_p = item["store_path"]
                    old = existing_bindings.get(name)
                    if old and old != (version, p_build):
                        db.remove_reference(env_id, name, old[0], old[1])
                        db.remove_env_package(env_id, name)
                    db.add_reference(env_id, name, version, p_build)
                    db.upsert_env_package(env_id, name, version, p_build, store_p)
                    existing_bindings[name] = (version, p_build)
        return 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_update(args):
    """Updates a package or installs newest version into Global Store."""
    print(f"Updating '{args.spec}' in Global Store...")
    try:
        rec = store.install(spec=args.spec, python=args.python, build=args.build)
        print(f"Updated {rec['name']} to version {rec['version']} [{rec['build']}] -> {rec['store_path']}")
        return 0
    except Exception as e:
        print(f"Error updating '{args.spec}': {e}", file=sys.stderr)
        return 1


def cmd_list(args):
    """Lists packages stored in the Global Store."""
    rows = db.list_packages(args.name)
    if not rows:
        print("No packages found in Global Store.")
        return 0
    for r in rows:
        print(f"{r[0]} {r[1]} [{r[2]}] {r[3]}")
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
    from . import bootstrap
    reqs = bootstrap.scan_project_requirements()
    env_reqs = bootstrap.load_env_bound_packages(sys.executable)
    print("Project Requirements:    ", reqs if reqs else "(None detected in cwd)")
    print("Environment Bindings:    ", env_reqs if env_reqs else "(None)")

    store_pkgs = bootstrap.load_store_packages()
    resolved, conflicts, _ = bootstrap.resolve_dependency_graph(reqs, store_pkgs, fallback_specs=env_reqs)
    print(f"Resolved Store Packages ({len(resolved)}):")
    for p in resolved:
        print(f"  -> {p}")
    if conflicts:
        print(f"Dependency Conflicts ({len(conflicts)}):")
        for c in conflicts:
            print(f"  ! {c}")
        return 1
    return 0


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


def cmd_storage(args):
    """Displays storage usage and package breakdown."""
    size_bytes = store.store_size_bytes()
    print(f"Total Store Size: {size_bytes / (1024 * 1024):.2f} MB ({size_bytes} bytes)")
    pkgs = db.list_packages()
    envs = db.list_envs()
    unref = db.get_unreferenced_packages()
    print(f"Stored Packages:  {len(pkgs)}")
    print(f"Environments:     {len(envs)}")
    print(f"Unreferenced:     {len(unref)} (can be cleaned with 'gpds prune')")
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
    p.add_argument("--build", default="default", help="Build tag (default, cpu, cu124, etc.)")
    p.add_argument("--extra-index-url", default=None, help="Extra package index URL")
    p.add_argument("--no-deps", action="store_true", help="Do not install dependencies")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("update", help="Update package in Global Store")
    p.add_argument("spec", help="Package specification")
    p.add_argument("--python", default=None)
    p.add_argument("--build", default="default")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("list", help="List stored packages")
    p.add_argument("name", nargs="?", help="Filter by package name")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("environments", help="List discovered Python environments")
    p.add_argument("--refresh", action="store_true", help="Force a fresh Python interpreter scan")
    p.set_defaults(func=cmd_environments)

    p = sub.add_parser("integrate", help="Integrate GPDS into target environment")
    p.add_argument("target", nargs="?", help="Target venv or python path")
    p.set_defaults(func=cmd_integrate)

    sub.add_parser("inspect", help="Inspect runtime dependency resolution for cwd").set_defaults(func=cmd_inspect)
    sub.add_parser("check", help="Check database vs filesystem consistency").set_defaults(func=cmd_check)
    sub.add_parser("storage", help="Display storage statistics").set_defaults(func=cmd_storage)

    p = sub.add_parser("prune", help="Safely clean unreferenced packages")
    p.add_argument("--dry-run", action="store_true", help="Report reclaimable space without deleting")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("cache", help="Cache management")
    csub = p.add_subparsers(dest="cache_cmd", required=True)
    csub.add_parser("clean", help="Clean staging cache").set_defaults(func=cmd_cache_clean)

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
