"""
GPDS Pip Integration Hook.
Safely intercepts pip commands (install, uninstall) to route packages into the
GPDS Global Store and maintain per-environment bindings and references.
Preserves original pip binaries and gracefully falls back on unsupported versions.
"""
import os
import re
import sys
from pathlib import Path
from typing import List, Optional, Set, Tuple

from . import db, store
from .pep440 import canonicalize_name, parse_version

MIN_SUPPORTED_PIP_VERSION = "20.0"

# Pip install flags that consume the immediately following token as a value
_VALUE_FLAGS = {
    "-r", "--requirement", "-c", "--constraint", "-e", "--editable",
    "-t", "--target", "-i", "--index-url", "--extra-index-url",
    "-f", "--find-links", "--platform", "--python-version", "--implementation",
    "--abi", "--cache-dir", "--prefix", "--root", "--src", "--upgrade-strategy",
    "--timeout", "--retries", "--cert", "--client-cert", "--trusted-host",
    "--proxy", "-C", "--config-settings", "--no-binary", "--only-binary",
    "--build-constraint", "--requirements-from-script", "--python",
}


def get_environment_info() -> Tuple[str, str, str, str]:
    """Returns (env_id, python_exe, py_version, prefix)."""
    exe = sys.executable
    env_id = db.resolve_env_id(exe)
    py_ver = sys.version.split()[0]
    prefix = sys.prefix
    return env_id, exe, py_ver, prefix


def _read_req_file(rf: str, seen: Optional[Set[str]] = None) -> List[str]:
    seen = seen if seen is not None else set()
    norm = os.path.abspath(rf)
    if norm in seen or not os.path.isfile(norm):
        return []
    seen.add(norm)
    out: List[str] = []
    base_dir = Path(norm).parent
    try:
        with open(norm, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                line = raw.strip().lstrip("\ufeff")
                if not line or line.startswith("#"):
                    continue
                if line.startswith(("-r ", "--requirement ")):
                    sub = line.split(None, 1)[1].strip()
                    out.extend(_read_req_file(str(base_dir / sub), seen))
                    continue
                if line.startswith("-"):
                    continue
                if ";" not in line:
                    line = re.sub(r"\s+#.*$", "", line).strip()
                if line:
                    out.append(line)
    except Exception:
        pass
    return out


def parse_install_arguments(args: List[str], options=None) -> Tuple[List[str], List[str]]:
    """Extracts package specs and requirement files from pip install arguments."""
    specs: List[str] = []
    req_files: List[str] = []
    filtered = list(args)

    if options and getattr(options, "requirements", None):
        for rf in options.requirements:
            if rf and rf not in req_files:
                req_files.append(rf)

    i = 0
    while i < len(filtered):
        a = filtered[i]
        if a in ("-r", "--requirement"):
            if i + 1 < len(filtered):
                if filtered[i + 1] not in req_files:
                    req_files.append(filtered[i + 1])
                i += 2
                continue
        elif a.startswith("-r") and len(a) > 2:
            val = a[2:]
            if val not in req_files:
                req_files.append(val)
            i += 1
            continue
        elif a.startswith("--requirement="):
            val = a.split("=", 1)[1]
            if val not in req_files:
                req_files.append(val)
            i += 1
            continue
        elif a in _VALUE_FLAGS:
            i += 2
            continue
        elif a.startswith("-"):
            i += 1
            continue
        else:
            specs.append(a)
            i += 1

    seen_files: Set[str] = set()
    for rf in req_files:
        specs.extend(_read_req_file(rf, seen_files))

    return specs, req_files


def _should_delegate_to_native_pip(options, args: List[str]) -> bool:
    """Delegates editables, custom targets, dry-run, download, or local directory installs to native pip."""
    if options:
        if getattr(options, "editables", None):
            return True
        if getattr(options, "target_dir", None):
            return True
        if getattr(options, "dry_run", False):
            return True
        if getattr(options, "prefix_path", None) or getattr(options, "root_path", None):
            return True
    for a in args:
        if a in (".", "./") or a.startswith((".", "/", "\\")):
            if os.path.isdir(a) or a.endswith((".tar.gz", ".zip")):
                return True
    return False


def patch(pip_module) -> bool:
    """Applies non-destructive runtime patches to pip's InstallCommand and UninstallCommand."""
    if os.environ.get("GPDS_BYPASS_HOOK") == "1" or os.environ.get("GPDS_DISABLE") == "1":
        return False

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

    if getattr(InstallCommand, "_gpds_patched", False):
        return True

    original_install_run = InstallCommand.run
    original_uninstall_run = UninstallCommand.run

    def gpds_install_run(self, options, args):
        if os.environ.get("GPDS_BYPASS_HOOK") == "1":
            return original_install_run(self, options, args)

        if _should_delegate_to_native_pip(options, args):
            return original_install_run(self, options, args)

        specs, _req_files = parse_install_arguments(args, options)
        if not specs:
            return original_install_run(self, options, args)

        env_id, exe, py_ver, prefix = get_environment_info()
        db.upsert_env({
            "id": env_id,
            "python": exe,
            "version": py_ver,
            "prefix": prefix,
            "site_packages": "",
        })

        extra_urls = getattr(options, "extra_index_urls", None)
        extra_index = extra_urls[0] if extra_urls else None
        no_deps = bool(getattr(options, "ignore_dependencies", False))

        # Index existing bindings so upgrades clean up stale references cleanly
        existing_bindings = {
            canonicalize_name(p[0]): (p[1], p[2]) for p in db.get_env_packages(env_id)
        }

        installed_records = []
        for spec in specs:
            try:
                rec = store.install(
                    spec=spec,
                    python=exe,
                    build="default",
                    extra_index_url=extra_index,
                    no_deps=no_deps,
                )
                all_installed = rec.get("installed_all", [rec])
                for item in all_installed:
                    name = canonicalize_name(item["name"])
                    version = item["version"]
                    p_build = item["build"]
                    store_p = item["store_path"]

                    old = existing_bindings.get(name)
                    if old and old != (version, p_build):
                        db.remove_reference(env_id, name, old[0], old[1])

                    db.add_reference(env_id, name, version, p_build)
                    db.upsert_env_package(env_id, name, version, p_build, store_p)
                    existing_bindings[name] = (version, p_build)

                installed_records.append(rec)
                print(f"GPDS: Successfully installed {rec['name']}-{rec['version']} [{rec['build']}] -> {rec['store_path']}")
            except Exception as e:
                sys.stderr.write(f"GPDS install error for '{spec}': {e}\n")
                return 1

        if installed_records:
            summary = ", ".join(f"{r['name']}-{r['version']}" for r in installed_records)
            print(f"Successfully installed {summary}")
        return 0

    def gpds_uninstall_run(self, options, args):
        if os.environ.get("GPDS_BYPASS_HOOK") == "1":
            return original_uninstall_run(self, options, args)

        env_id, _exe, _py_ver, _prefix = get_environment_info()
        pkgs_to_uninstall = [a for a in args if not a.startswith("-")]
        if not pkgs_to_uninstall:
            return original_uninstall_run(self, options, args)

        env_packages = db.get_env_packages(env_id)
        env_pkg_map = {canonicalize_name(p[0]): (p[0], p[1], p[2], p[3]) for p in env_packages}

        uninstalled = []
        fallback_pkgs = []
        for raw_name in pkgs_to_uninstall:
            norm_name = canonicalize_name(raw_name)
            if norm_name in env_pkg_map:
                orig_name, version, p_build, _store_p = env_pkg_map[norm_name]
                db.remove_env_package(env_id, norm_name)
                db.remove_reference(env_id, norm_name, version, p_build)
                uninstalled.append(f"{orig_name}-{version}")
                print(f"GPDS: Unbound {orig_name} {version} from current environment.")
                rc = db.reference_count(norm_name, version, p_build)
                if rc > 0:
                    print(f"GPDS: Package files preserved in Global Store (referenced by {rc} other environment(s)).")
            else:
                fallback_pkgs.append(raw_name)

        if fallback_pkgs and not uninstalled:
            print(f"GPDS: '{', '.join(fallback_pkgs)}' not found in GPDS bindings; running standard pip uninstall...")
            return original_uninstall_run(self, options, args)
        if fallback_pkgs:
            original_uninstall_run(self, options, fallback_pkgs)

        if uninstalled:
            print(f"Successfully uninstalled {', '.join(uninstalled)}")
        return 0

    InstallCommand.run = gpds_install_run
    UninstallCommand.run = gpds_uninstall_run
    InstallCommand._gpds_patched = True
    UninstallCommand._gpds_patched = True
    return True
