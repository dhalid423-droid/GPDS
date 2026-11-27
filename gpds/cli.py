import argparse, os, sys, json, shutil
from pathlib import Path
from . import paths, db, store, environments

def cmd_install(args):
    spec = args.spec
    python = args.python
    build = args.build
    rec = store.install(spec, python, build)
    print(f"Installed {rec['name']} {rec['version']} [{rec.get('build', build)}] -> {rec['store_path']}")

def cmd_list(args):
    rows = db.list_packages()
    name_filter = args.name
    for r in rows:
        if name_filter and r[0].lower() != name_filter.lower():
            continue
        print(f"{r[0]} {r[1]} [{r[2]}] {r[3]}")

def cmd_environments(args):
    envs = environments.detect_environments()
    for e in envs:
        print(f"{e['python']}  {e['version']}  {e['site_packages']}")

def cmd_integrate(args):
    target = args.target
    py, sp = environments.integrate(target)
    print(f"Integrated GPDS into {py}")
    print(f"site-packages: {sp}")

def cmd_inspect(args):
    # show current interpreter and resolved routing
    print("Python:", sys.executable)
    print("Version:", sys.version.split()[0])
    # scan requirements in cwd
    import gpds.bootstrap as b
    reqs = b._scan_requirements()
    print("Detected requirements:", reqs)
    pkgs = b._load_packages()
    by_name = {}
    for name, version, build, sp in pkgs:
        by_name.setdefault(name.lower(), []).append((version, build, sp))
    for spec in reqs:
        name = b._name(spec)
        op, want = b._version_of(spec)
        cands = by_name.get(name.lower(), [])
        sat = [c for c in cands if b._satisfies(c[0], op, want)] if want else cands
        if not sat: sat = cands
        if sat:
            sat.sort(key=lambda c: c[0])
            print(f"  {name}: {sat[-1][0]} [{sat[-1][1]}] {sat[-1][2]}")
        else:
            print(f"  {name}: NOT FOUND in store")

def cmd_check(args):
    rows = db.list_packages()
    missing = 0
    for r in rows:
        if not Path(r[3]).exists():
            missing += 1
            print("MISSING:", r[0], r[1], r[3])
    print(f"Checked {len(rows)} packages, {missing} missing.")

def cmd_storage(args):
    print("Store size:", store.store_size(), "bytes")
    print("Packages:", len(db.list_packages()))
    print("Environments:", len(db.list_envs()))

def cmd_cache_clean(args):
    cache = paths.cache_root()
    if cache.exists():
        shutil.rmtree(cache)
        cache.mkdir(parents=True, exist_ok=True)
    print("Cache cleaned.")

def cmd_uninstall(args):
    spec = args.spec
    name = spec.split("==")[0].strip()
    version = None
    if "==" in spec:
        version = spec.split("==", 1)[1].strip()
    if not version:
        print("Please specify version: gpds uninstall name==version")
        return
    build = args.build or "default"
    rc = db.reference_count(name, version, build)
    if rc > 0 and not getattr(args, "force", False):
        print(f"Refused: {name} {version} is used by {rc} environment(s). Use --force to override.")
        return
    db.delete_package(name, version, build)
    db.remove_all_references_for_package(name, version, build)
    import shutil
    target = paths.store_root() / name.lower().replace("-","_").replace(".","_") / version / build
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    print(f"Removed {name} {version}")

def cmd_python(args):
    print(sys.executable)

def cmd_verify(args):
    bad = store.verify()
    if not bad:
        print("All stored packages verified (hashes + presence).")
    else:
        for b in bad:
            print("PROBLEM:", b)

def cmd_repair(args):
    gph = str(paths.home())
    user_path = os.environ.get("PYTHONPATH", "")
    if gph not in user_path.split(os.pathsep):
        new = user_path + (os.pathsep if user_path else "") + gph
        # persist
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE)
            winreg.SetValueEx(key, "PYTHONPATH", 0, winreg.REG_EXPAND_SZ, new)
            winreg.CloseKey(key)
            print("Repaired PYTHONPATH (user). Restart terminal to apply.")
        except Exception as e:
            print("Repair failed:", e)
    else:
        print("PYTHONPATH already contains GPDS_HOME.")

def cmd_disable(args):
    gph = str(paths.home())
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE)
        val = None
        try:
            val, _ = winreg.QueryValueEx(key, "PYTHONPATH")
        except FileNotFoundError:
            val = None
        if val:
            parts = [p for p in val.split(os.pathsep) if p != gph]
            new = os.pathsep.join(parts)
            winreg.SetValueEx(key, "PYTHONPATH", 0, winreg.REG_EXPAND_SZ, new)
        winreg.CloseKey(key)
        print("GPDS disabled in user PYTHONPATH. Restart terminal.")
    except Exception as e:
        print("Disable failed:", e)

def main(argv=None):
    parser = argparse.ArgumentParser(prog="gpds")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("install")
    p.add_argument("spec")
    p.add_argument("--python", default=None)
    p.add_argument("--build", default="default")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("list")
    p.add_argument("name", nargs="?")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("environments")
    p.set_defaults(func=cmd_environments)

    p = sub.add_parser("integrate")
    p.add_argument("target", nargs="?")
    p.set_defaults(func=cmd_integrate)

    p = sub.add_parser("inspect")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("check")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("storage")
    p.set_defaults(func=cmd_storage)

    p = sub.add_parser("cache")
    csub = p.add_subparsers(dest="c", required=True)
    cc = csub.add_parser("clean")
    cc.set_defaults(func=cmd_cache_clean)

    p = sub.add_parser("uninstall")
    p.add_argument("spec")
    p.add_argument("--build", default="default")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_uninstall)

    p = sub.add_parser("python")
    p.set_defaults(func=cmd_python)

    p = sub.add_parser("verify")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("repair")
    p.set_defaults(func=cmd_repair)

    p = sub.add_parser("disable")
    p.set_defaults(func=cmd_disable)

    args = parser.parse_args(argv)
    paths.ensure_dirs()
    args.func(args)

if __name__ == "__main__":
    main()