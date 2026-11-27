"""
GPDS Pip Integration Hook.
Safely intercepts pip commands (install, uninstall) to route packages into the
GPDS Global Store and maintain per-environment bindings and references.
Preserves original pip binaries and gracefully falls back on unsupported versions.
"""
import os
import sys
import uuid
from typing import List, Tuple, Optional

from . import paths, db, store
from .pep440 import canonicalize_name, parse_requirement, parse_version

MIN_SUPPORTED_PIP_VERSION = "20.0"

def get_environment_info() -> Tuple[str, str, str, str]:
    """Returns (env_id, python_exe, py_version, prefix)."""
    exe = sys.executable
    env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, exe))
    py_ver = sys.version.split()[0]
    prefix = sys.prefix
    return env_id, exe, py_ver, prefix

def parse_install_arguments(args: List[str], options=None) -> Tuple[List[str], List[str]]:
    """
    Extracts package specs and requirement files from pip install arguments.
    Returns (specs, req_files).
    """
    specs = []
    req_files = []
    i = 0
    filtered = list(args)

    # Check options.requirements if provided by pip
    if options and getattr(options, "requirements", None):
        for rf in options.requirements:
            if rf and rf not in req_files:
                req_files.append(rf)

    while i < len(filtered):
        a = filtered[i]
        if a in ("-r", "--requirement"):
            if i + 1 < len(filtered):
                req_files.append(filtered[i + 1])
                i += 2
                continue
        elif a.startswith("-r") and len(a) > 2:
            req_files.append(a[2:])
            i += 1
            continue
        elif a.startswith("--requirement="):
            req_files.append(a.split("=", 1)[1])
            i += 1
            continue
        elif a.startswith("-"):
            # skip other options like -v, -q, -i, etc.
            i += 1
            continue
        else:
            specs.append(a)
            i += 1

    # Read requirements files
    for rf in req_files:
        if os.path.isfile(rf):
            try:
                with open(rf, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip().lstrip("\ufeff")
                        if line and not line.startswith("#") and not line.startswith("-"):
                            specs.append(line)
            except Exception:
                pass

    return specs, req_files

def patch(pip_module) -> bool:
    """
    Applies non-destructive runtime patches to pip's InstallCommand and UninstallCommand.
    Includes pip version compatibility validation.
    """
    pip_ver_str = getattr(pip_module, "__version__", "0.0.0")
    try:
        if parse_version(pip_ver_str) < parse_version(MIN_SUPPORTED_PIP_VERSION):
            sys.stderr.write(
                f"GPDS Notice: pip version {pip_ver_str} is below minimum supported ({MIN_SUPPORTED_PIP_VERSION}). Skipping hook.\n"
            )
            return False
    except Exception:
        pass

    try:
        from pip._internal.commands.install import InstallCommand
        from pip._internal.commands.uninstall import UninstallCommand
    except Exception as e:
        if os.environ.get("GPDS_DEBUG"):
            sys.stderr.write(f"GPDS Pip Hook: cannot import pip internal commands: {e}\n")
        return False

    # Prevent double patching
    if getattr(InstallCommand, "_gpds_patched", False):
        return True

    original_install_run = InstallCommand.run
    original_uninstall_run = UninstallCommand.run

    def gpds_install_run(self, options, args):
        specs, req_files = parse_install_arguments(args, options)

        # If no specific packages requested (e.g. bare pip install or unrecognized flags), fall back to original
        if not specs:
            return original_install_run(self, options, args)

        env_id, exe, py_ver, prefix = get_environment_info()

        # Register environment in GPDS database
        db.upsert_env({
            "id": env_id,
            "python": exe,
            "version": py_ver,
            "prefix": prefix,
            "site_packages": getattr(options, "target_dir", "") or "",
        })

        build = "default"
        # Detect any custom index or build requirements
        extra_index = getattr(options, "extra_index_urls", [None])[0] if getattr(options, "extra_index_urls", None) else None

        installed_records = []
        for spec in specs:
            try:
                rec = store.install(
                    spec=spec,
                    python=exe,
                    build=build,
                    extra_index_url=extra_index,
                )
                installed_records.append(rec)
                # Bind to environment in GPDS database
                name = rec["name"]
                version = rec["version"]
                p_build = rec["build"]
                store_p = rec["store_path"]

                db.add_reference(env_id, name, version, p_build)
                db.upsert_env_package(env_id, name, version, p_build, store_p)
                print(f"GPDS: Successfully installed {name}-{version} [{p_build}] -> {store_p}")
            except Exception as e:
                sys.stderr.write(f"GPDS install error for '{spec}': {e}\n")
                return 1

        # Print standard pip completion summary
        if installed_records:
            summary = ", ".join(f"{r['name']}-{r['version']}" for r in installed_records)
            print(f"Successfully installed {summary}")
        return 0

    def gpds_uninstall_run(self, options, args):
        env_id, exe, py_ver, prefix = get_environment_info()
        pkgs_to_uninstall = [a for a in args if not a.startswith("-")]

        if not pkgs_to_uninstall:
            return original_uninstall_run(self, options, args)

        env_packages = db.get_env_packages(env_id)
        env_pkg_map = {canonicalize_name(p[0]): (p[0], p[1], p[2], p[3]) for p in env_packages}

        uninstalled = []
        for raw_name in pkgs_to_uninstall:
            norm_name = canonicalize_name(raw_name)
            if norm_name in env_pkg_map:
                orig_name, version, p_build, store_p = env_pkg_map[norm_name]
                db.remove_env_package(env_id, norm_name)
                db.remove_reference(env_id, norm_name, version, p_build)
                uninstalled.append(f"{orig_name}-{version}")
                print(f"GPDS: Unbound {orig_name} {version} from current environment.")
                rc = db.reference_count(norm_name, version, p_build)
                if rc > 0:
                    print(f"GPDS: Package files preserved in Global Store (referenced by {rc} other environment(s)).")
            else:
                # Fall back to original pip uninstall for packages residing in local site-packages
                print(f"GPDS: '{raw_name}' not found in GPDS environment bindings; running standard pip uninstall...")
                return original_uninstall_run(self, options, args)

        if uninstalled:
            print(f"Successfully uninstalled {', '.join(uninstalled)}")
        return 0

    InstallCommand.run = gpds_install_run
    UninstallCommand.run = gpds_uninstall_run
    InstallCommand._gpds_patched = True
    UninstallCommand._gpds_patched = True
    return True
