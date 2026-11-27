"""
GPDS Command Line Interface.
Production-ready CLI supporting full lifecycle management, dependency inspection,
hardware detection, package operations, and repair/diagnostics.
"""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import List, Optional

from . import paths, db, store, environments
from .pep440 import canonicalize_name, parse_requirement
from .hardware import get_hardware_profile, validate_cuda_build_compatibility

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
            return True
        except Exception as e:
            print(f"Error setting registry PYTHONPATH: {e}")
            return False
    return True

# --- Commands ---

def cmd_setup(args):
    """Initializes GPDS directories, installs sitecustomize.py, and configures persistent PYTHONPATH."""
    print("=== GPDS Setup ===")
    paths.ensure_dirs()
    gph = str(paths.home())

    # 1. Back up existing configuration
    current_pp = _get_user_pythonpath()
    backup_data = {
        "original_pythonpath": current_pp,
        "gpds_home": gph,
    }
    try:
        BACKUP_FILE.write_text(json.dumps(backup_data, indent=2), encoding="utf-8")
        print(f"Backed up configuration to: {BACKUP_FILE}")
    except Exception as e:
        print(f"Warning: could not write backup: {e}")

    # 2. Deploy sitecustomize.py to GPDS_HOME
    bundled_sc = Path(__file__).parent / "sitecustomize.py"
    target_sc = paths.home() / "sitecustomize.py"
    if bundled_sc.exists():
        target_sc.write_text(bundled_sc.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        # Fallback minimal sitecustomize
        target_sc.write_text(
            "import os, sys\n"
            "h = os.environ.get('GPDS_HOME') or os.path.join(os.environ.get('LOCALAPPDATA', ''), 'GPDS')\n"
            "if h not in sys.path: sys.path.insert(0, h)\n"
            "try:\n    import gpds.bootstrap as _b; _b.activate()\nexcept Exception: pass\n",
            encoding="utf-8"
        )
    print(f"Deployed sitecustomize hook: {target_sc}")

    # 3. Configure user PYTHONPATH persistently
    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip()]
    if gph not in parts:
        parts.append(gph)
        new_pp = os.pathsep.join(parts)
        if _set_user_pythonpath(new_pp):
            print(f"Configured persistent user PYTHONPATH with GPDS_HOME: {gph}")
        else:
            print("Failed to update registry. You can manually set PYTHONPATH to include GPDS_HOME.")
    else:
        print(f"PYTHONPATH already includes GPDS_HOME: {gph}")

    # 4. Initialize database and register current environment
    db.connect().close()
    try:
        environments.detect_environments()
        print("Discovered and registered local Python environments.")
    except Exception as e:
        print(f"Notice during environment scan: {e}")

    print("\nGPDS setup complete! Restart your terminals to apply global integration.")

def cmd_status(args):
    """Displays comprehensive GPDS operational status and health summary."""
    gph = paths.home()
    print("=== GPDS Operational Status ===")
    print(f"GPDS Home:       {gph}")
    print(f"Store Path:      {paths.store_root()} (exists: {paths.store_root().exists()})")
    print(f"Database:        {paths.db_path()} (exists: {paths.db_path().exists()})")
    
    # Store statistics
    size_bytes = store.store_size_bytes()
    size_mb = size_bytes / (1024 * 1024)
    pkgs = db.list_packages()
    envs = db.list_envs()
    print(f"Storage Usage:   {size_mb:.2f} MB ({len(pkgs)} packages, {len(envs)} environments registered)")

    # PYTHONPATH status
    user_pp = _get_user_pythonpath()
    in_reg = str(gph).lower() in [p.lower() for p in user_pp.split(os.pathsep)]
    in_env = str(gph).lower() in [p.lower() for p in os.environ.get("PYTHONPATH", "").split(os.pathsep)]
    print(f"PYTHONPATH (Registry): {'ACTIVE' if in_reg else 'NOT CONFIGURED'}")
    print(f"PYTHONPATH (Session):  {'ACTIVE' if in_env else 'NOT CONFIGURED'}")

    # Hardware & CUDA Profile
    profile = get_hardware_profile()
    gpu = profile["gpu"]
    if gpu["has_gpu"]:
        print(f"GPU Hardware:    {gpu['gpu_name']} (Driver: {gpu['driver_version']}, Max CUDA: {gpu['max_cuda_version']})")
    else:
        print("GPU Hardware:    No NVIDIA GPU detected (CPU mode active)")
    tk = profile["cuda_toolkit"]
    if tk["installed"]:
        print(f"CUDA Toolkit:    Installed ({tk['version'] or 'detected at ' + tk['cuda_path']})")

    # Current Python
    print(f"Current Python:  {sys.executable} (version {sys.version.split()[0]})")

def cmd_doctor(args):
    """Runs a complete diagnostic suite and outputs a structured health report."""
    print("=== Running GPDS Doctor Diagnostics ===\n")
    all_ok = True

    # 1. Directory Checks
    for name, p in [("Home", paths.home()), ("Store", paths.store_root()), ("Cache", paths.cache_root()), ("Database Dir", paths.db_path().parent)]:
        if p.exists():
            print(f"[PASS] {name} directory exists: {p}")
        else:
            print(f"[FAIL] {name} directory missing: {p}")
            all_ok = False

    # 2. Database Integrity Check
    try:
        conn = db.connect()
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        conn.close()
        if integrity == "ok":
            print("[PASS] SQLite metadata database integrity: OK")
        else:
            print(f"[FAIL] SQLite database corruption: {integrity}")
            all_ok = False
    except Exception as e:
        print(f"[FAIL] SQLite connection error: {e}")
        all_ok = False

    # 3. Store Package Verification
    issues = store.verify_store()
    if not issues:
        print(f"[PASS] All {len(db.list_packages())} package files and SHA-256 hashes verified on disk.")
    else:
        print(f"[WARN] Found {len(issues)} package verification problem(s):")
        for iss in issues:
            print(f"       - {iss[0]} {iss[1]} [{iss[2]}]: {iss[3]}")
        all_ok = False

    # 4. Sitecustomize check
    sc = paths.home() / "sitecustomize.py"
    if sc.exists() and sc.stat().st_size > 0:
        print(f"[PASS] sitecustomize.py hook installed: {sc}")
    else:
        print(f"[FAIL] sitecustomize.py hook missing or empty: {sc}")
        all_ok = False

    # 5. PYTHONPATH Check
    user_pp = _get_user_pythonpath()
    if str(paths.home()).lower() in [p.lower() for p in user_pp.split(os.pathsep)]:
        print("[PASS] Persistent user PYTHONPATH configured correctly.")
    else:
        print("[WARN] Persistent user PYTHONPATH does not contain GPDS_HOME. Run 'gpds repair'.")

    # 6. Tool availability (uv)
    uv_path = shutil.which("uv")
    if uv_path:
        print(f"[PASS] Fast package backend (uv) found: {uv_path}")
    else:
        print("[WARN] 'uv' not found in PATH. Package installations may fall back to standard pip.")

    # 7. Hardware Profile
    prof = get_hardware_profile()
    if prof["gpu"]["has_gpu"]:
        print(f"[PASS] NVIDIA GPU acceleration: {prof['gpu']['gpu_name']}")
    else:
        print("[INFO] Running in CPU-only mode (No NVIDIA GPU detected).")

    print("\nDoctor check completed.")
    return 0 if all_ok else 1

def cmd_repair(args):
    """Repairs broken directories, missing sitecustomize hooks, and restores persistent PYTHONPATH."""
    print("=== GPDS Repair ===")
    paths.ensure_dirs()
    gph = str(paths.home())

    # Re-deploy sitecustomize.py
    bundled_sc = Path(__file__).parent / "sitecustomize.py"
    target_sc = paths.home() / "sitecustomize.py"
    if bundled_sc.exists():
        target_sc.write_text(bundled_sc.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"Repaired sitecustomize hook: {target_sc}")

    # Fix user PYTHONPATH
    current_pp = _get_user_pythonpath()
    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip()]
    if gph not in parts:
        parts.append(gph)
        new_pp = os.pathsep.join(parts)
        _set_user_pythonpath(new_pp)
        print(f"Repaired user PYTHONPATH in Windows Registry: {new_pp}")
    else:
        print("PYTHONPATH already valid in registry.")

    # Repair database schema and re-run migrations
    conn = db.connect()
    conn.close()
    print("Database schema validated.")
    print("Repair finished successfully.")

def cmd_disable(args):
    """Temporarily disables GPDS by removing GPDS_HOME from user PYTHONPATH without deleting files."""
    print("=== GPDS Disable ===")
    gph = str(paths.home())
    current_pp = _get_user_pythonpath()
    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip() and p.strip().lower() != gph.lower()]
    new_pp = os.pathsep.join(parts)
    if _set_user_pythonpath(new_pp):
        print(f"Removed GPDS_HOME from user PYTHONPATH.")
        print("GPDS is now disabled in new terminal sessions. Run 'gpds repair' or 'gpds setup' to re-enable.")
    else:
        print("Failed to update registry.")

def cmd_uninstall(args):
    """Uninstalls packages or performs complete removal of GPDS integration."""
    if args.all:
        print("=== GPDS Complete Uninstallation ===")
        # 1. Restore original PYTHONPATH
        if BACKUP_FILE.exists():
            try:
                data = json.loads(BACKUP_FILE.read_text(encoding="utf-8"))
                orig = data.get("original_pythonpath", "")
                _set_user_pythonpath(orig)
                print(f"Restored original user PYTHONPATH: '{orig}'")
            except Exception as e:
                print(f"Could not restore backup: {e}")
        else:
            cmd_disable(args)

        # 2. Remove .pth from all registered environments
        envs = db.list_envs()
        for e in envs:
            py = e[1]
            try:
                environments.unintegrate(py)
                print(f"Unintegrated from: {py}")
            except Exception:
                pass

        # 3. Clean up sitecustomize.py
        sc = paths.home() / "sitecustomize.py"
        if sc.exists():
            sc.unlink()

        if getattr(args, "purge", False):
            print("Purging all package store files and metadata...")
            shutil.rmtree(paths.home(), ignore_errors=True)
            print("GPDS data completely removed.")
        else:
            print(f"GPDS disabled. Package store files preserved at: {paths.home()} (use --purge to delete files)")
        return

    # Package uninstallation
    if not args.spec:
        print("Error: Specify a package to uninstall (e.g. 'gpds uninstall numpy==1.26.4') or use '--all' for system removal.")
        return

    spec = args.spec
    parsed_name, _, spec_set, _ = parse_requirement(spec)
    if not parsed_name:
        print("Invalid package name.")
        return

    # Extract version if provided
    version = None
    if "==" in spec:
        version = spec.split("==", 1)[1].strip()

    build = args.build or "default"
    matching = db.list_packages(parsed_name)
    if not matching:
        print(f"Package '{parsed_name}' is not installed in the Global Store.")
        return

    target_records = [r for r in matching if (version is None or str(r[1]) == version) and (build == "default" or r[2] == build)]
    if not target_records:
        print(f"No stored package found matching '{spec}' [build={build}].")
        return

    for rec in target_records:
        p_name, p_ver, p_build, p_path = rec[0], rec[1], rec[2], rec[3]
        rc = db.reference_count(p_name, p_ver, p_build)
        if rc > 0 and not getattr(args, "force", False):
            print(f"Refused: {p_name} {p_ver} [{p_build}] is referenced by {rc} active environment(s). Use --force to override.")
            continue

        db.delete_package(p_name, p_ver, p_build)
        db.remove_all_references_for_package(p_name, p_ver, p_build)
        if Path(p_path).exists():
            shutil.rmtree(p_path, ignore_errors=True)
        print(f"Removed {p_name} {p_ver} [{p_build}] from Global Store.")

def cmd_install(args):
    """Installs a package into the Global Store."""
    spec = args.spec
    python = args.python
    build = args.build
    extra_idx = args.extra_index_url
    rec = store.install(spec=spec, python=python, build=build, extra_index_url=extra_idx, no_deps=args.no_deps)
    print(f"Installed {rec['name']} {rec['version']} [{rec.get('build', build)}] -> {rec['store_path']}")

def cmd_update(args):
    """Updates a package or re-installs newest version into Global Store."""
    spec = args.spec
    print(f"Updating '{spec}' in Global Store...")
    rec = store.install(spec=spec, python=args.python, build=args.build)
    print(f"Updated {rec['name']} to version {rec['version']} -> {rec['store_path']}")

def cmd_list(args):
    """Lists packages stored in the Global Store."""
    rows = db.list_packages(args.name)
    if not rows:
        print("No packages found in Global Store.")
        return
    for r in rows:
        print(f"{r[0]} {r[1]} [{r[2]}] {r[3]}")

def cmd_environments(args):
    """Lists detected and registered Python environments."""
    envs = environments.detect_environments()
    if not envs:
        print("No environments detected.")
        return
    for e in envs:
        status = "Integrated (.pth)" if environments.is_integrated(e["python"]) else "Available"
        print(f"{e['python']}  {e['version']}  [{status}]")

def cmd_integrate(args):
    """Integrates GPDS into a target virtual environment or Python installation."""
    py, sp = environments.integrate(args.target)
    print(f"Integrated GPDS into {py}")
    print(f"site-packages: {sp}")

def cmd_inspect(args):
    """Inspects active Python interpreter and resolved dependency routing for current directory."""
    print("Python Interpreter: ", sys.executable)
    print("Python Version:     ", sys.version.split()[0])
    from . import bootstrap
    reqs = bootstrap.scan_project_requirements()
    env_reqs = bootstrap.load_env_bound_packages(sys.executable)
    print("Project Requirements:    ", reqs if reqs else "(None detected in cwd)")
    print("Environment Bindings:    ", env_reqs if env_reqs else "(None)")

    all_specs = reqs + env_reqs
    store_pkgs = bootstrap.load_store_packages()
    resolved = bootstrap.resolve_dependency_closure(all_specs, store_pkgs)
    print(f"Resolved Store Packages ({len(resolved)}):")
    for p in resolved:
        print(f"  -> {p}")

def cmd_check(args):
    """Verifies that database records match physical directories on disk."""
    rows = db.list_packages()
    missing = 0
    for r in rows:
        if not Path(r[3]).exists():
            missing += 1
            print("MISSING ON DISK:", r[0], r[1], r[3])
    print(f"Checked {len(rows)} packages, {missing} missing.")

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

def cmd_prune(args):
    """Safely deletes packages with 0 active references."""
    pruned = store.prune_unreferenced(dry_run=args.dry_run)
    if not pruned:
        print("No unreferenced packages to prune.")
        return
    total_freed = sum(p[3] for p in pruned)
    for name, ver, bld, sz in pruned:
        status = "Would remove" if args.dry_run else "Removed"
        print(f"{status}: {name} {ver} [{bld}] ({sz / 1024:.1f} KB)")
    print(f"Total space {'reclaimable' if args.dry_run else 'freed'}: {total_freed / (1024 * 1024):.2f} MB")

def cmd_cache_clean(args):
    """Cleans temporary download staging cache."""
    cache = paths.cache_root()
    if cache.exists():
        shutil.rmtree(cache, ignore_errors=True)
        cache.mkdir(parents=True, exist_ok=True)
    print("Cache cleaned.")

def cmd_verify(args):
    """Verifies SHA-256 hashes of all packages in the store."""
    bad = store.verify_store()
    if not bad:
        print(f"All {len(db.list_packages())} stored packages verified successfully (integrity: OK).")
    else:
        for b in bad:
            print("INTEGRITY ISSUE:", b)

def main(argv=None):
    parser = argparse.ArgumentParser(prog="gpds", description="Global Python Dependency Store")
    sub = parser.add_subparsers(dest="command", required=True)

    # setup
    p = sub.add_parser("setup", help="Configure GPDS persistent environment integration")
    p.set_defaults(func=cmd_setup)

    # status
    p = sub.add_parser("status", help="Show GPDS operational status")
    p.set_defaults(func=cmd_status)

    # doctor
    p = sub.add_parser("doctor", help="Run comprehensive health diagnostics")
    p.set_defaults(func=cmd_doctor)

    # repair
    p = sub.add_parser("repair", help="Repair broken configuration or hooks")
    p.set_defaults(func=cmd_repair)

    # disable
    p = sub.add_parser("disable", help="Disable GPDS in terminal sessions")
    p.set_defaults(func=cmd_disable)

    # uninstall
    p = sub.add_parser("uninstall", help="Uninstall package or GPDS integration")
    p.add_argument("spec", nargs="?", help="Package spec (e.g. numpy==1.26.4)")
    p.add_argument("--build", default="default")
    p.add_argument("--force", action="store_true", help="Force deletion even if referenced")
    p.add_argument("--all", action="store_true", help="Uninstall GPDS system integration completely")
    p.add_argument("--purge", action="store_true", help="Purge all store files during system uninstall")
    p.set_defaults(func=cmd_uninstall)

    # install
    p = sub.add_parser("install", help="Install package into Global Store")
    p.add_argument("spec", help="Package specification (e.g. requests>=2.28)")
    p.add_argument("--python", default=None, help="Target Python interpreter")
    p.add_argument("--build", default="default", help="Build tag (default, cpu, cu124, etc.)")
    p.add_argument("--extra-index-url", default=None, help="Extra package index URL")
    p.add_argument("--no-deps", action="store_true", help="Do not install dependencies")
    p.set_defaults(func=cmd_install)

    # update
    p = sub.add_parser("update", help="Update package in Global Store")
    p.add_argument("spec", help="Package specification")
    p.add_argument("--python", default=None)
    p.add_argument("--build", default="default")
    p.set_defaults(func=cmd_update)

    # list
    p = sub.add_parser("list", help="List stored packages")
    p.add_argument("name", nargs="?", help="Filter by package name")
    p.set_defaults(func=cmd_list)

    # environments
    p = sub.add_parser("environments", help="List discovered Python environments")
    p.set_defaults(func=cmd_environments)

    # integrate
    p = sub.add_parser("integrate", help="Integrate GPDS into target environment")
    p.add_argument("target", nargs="?", help="Target venv or python path")
    p.set_defaults(func=cmd_integrate)

    # inspect
    p = sub.add_parser("inspect", help="Inspect runtime dependency resolution for cwd")
    p.set_defaults(func=cmd_inspect)

    # check
    p = sub.add_parser("check", help="Check database vs filesystem consistency")
    p.set_defaults(func=cmd_check)

    # storage
    p = sub.add_parser("storage", help="Display storage statistics")
    p.set_defaults(func=cmd_storage)

    # prune
    p = sub.add_parser("prune", help="Safely clean unreferenced packages")
    p.add_argument("--dry-run", action="store_true", help="Report reclaimable space without deleting")
    p.set_defaults(func=cmd_prune)

    # cache clean
    p = sub.add_parser("cache", help="Cache management")
    csub = p.add_subparsers(dest="cache_cmd", required=True)
    cc = csub.add_parser("clean", help="Clean staging cache")
    cc.set_defaults(func=cmd_cache_clean)

    # verify
    p = sub.add_parser("verify", help="Verify package file hashes")
    p.set_defaults(func=cmd_verify)

    args = parser.parse_args(argv)
    paths.ensure_dirs()
    args.func(args)

if __name__ == "__main__":
    main()
