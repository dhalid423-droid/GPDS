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

from . import db, paths, project, store
from .pep440 import canonicalize_name, parse_requirement, parse_version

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


def extract_pip_install_options(args: List[str], options=None) -> dict:
    """Extracts all pip install options including primary --index-url, --extra-index-url,
    --find-links, -c/--constraint files, --only-binary, --no-binary, --pre, and --no-index."""
    index_url: Optional[str] = getattr(options, "index_url", None) if options else None
    extra_urls: List[str] = list(getattr(options, "extra_index_urls", None) or []) if options else []
    find_links: List[str] = list(getattr(options, "find_links", None) or []) if options else []
    constraint_files: List[str] = list(getattr(options, "constraints", None) or []) if options else []
    only_binary: List[str] = []
    no_binary: List[str] = []
    pre: bool = bool(getattr(options, "pre", False)) if options else False
    no_index: bool = bool(getattr(options, "no_index", False)) if options else False

    def _add_unique(lst: List[str], val: str):
        if val and val not in lst:
            lst.append(val)

    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-i", "--index-url") and i + 1 < len(args):
            index_url = args[i + 1]
            i += 2
            continue
        if a.startswith("--index-url="):
            index_url = a.split("=", 1)[1]
        elif a.startswith("-i") and len(a) > 2:
            index_url = a[2:]
        elif a == "--extra-index-url" and i + 1 < len(args):
            _add_unique(extra_urls, args[i + 1])
            i += 2
            continue
        elif a.startswith("--extra-index-url="):
            _add_unique(extra_urls, a.split("=", 1)[1])
        elif a in ("-f", "--find-links") and i + 1 < len(args):
            _add_unique(find_links, args[i + 1])
            i += 2
            continue
        elif a.startswith("--find-links="):
            _add_unique(find_links, a.split("=", 1)[1])
        elif a in ("-c", "--constraint") and i + 1 < len(args):
            _add_unique(constraint_files, args[i + 1])
            i += 2
            continue
        elif a.startswith("--constraint="):
            _add_unique(constraint_files, a.split("=", 1)[1])
        elif a.startswith("-c") and len(a) > 2:
            _add_unique(constraint_files, a[2:])
        elif a == "--only-binary" and i + 1 < len(args):
            _add_unique(only_binary, args[i + 1])
            i += 2
            continue
        elif a.startswith("--only-binary="):
            _add_unique(only_binary, a.split("=", 1)[1])
        elif a == "--no-binary" and i + 1 < len(args):
            _add_unique(no_binary, args[i + 1])
            i += 2
            continue
        elif a.startswith("--no-binary="):
            _add_unique(no_binary, a.split("=", 1)[1])
        elif a == "--pre":
            pre = True
        elif a == "--no-index":
            no_index = True
        i += 1

    inferred_build = "default"
    for cand_url in [index_url, *extra_urls]:
        if cand_url and "download.pytorch.org/whl/" in cand_url:
            tail = cand_url.rstrip("/").rsplit("/", 1)[-1].lower()
            if tail == "cpu" or re.match(r"^cu\d{3,4}$", tail):
                inferred_build = tail
                break

    return {
        "index_url": index_url,
        "extra_index_urls": extra_urls,
        "find_links": find_links,
        "constraint_files": constraint_files,
        "only_binary": only_binary,
        "no_binary": no_binary,
        "pre": pre,
        "no_index": no_index,
        "inferred_build": inferred_build,
    }


def extract_pip_index_options(args: List[str], options=None):
    """Backwards-compatible tuple wrapper returning (index_url, extra_urls, find_links, pre, no_index, inferred_build)."""
    opts = extract_pip_install_options(args, options)
    return (
        opts["index_url"],
        opts["extra_index_urls"],
        opts["find_links"],
        opts["pre"],
        opts["no_index"],
        opts["inferred_build"],
    )


# Source archives delegate to native pip (they must build into the target
# env). Prebuilt .whl files deliberately do NOT delegate: they are immutable
# artifacts routed into the Global Store (store.install tracks wheel_sha256).
_LOCAL_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".zip", ".bz2", ".xz")


def _is_local_install_path(a: str) -> bool:
    """True when a pip arg is a local directory/archive path in any path form.

    Covers relative (``.``, ``./pkg``, ``.\\pkg.whl``), POSIX-style and
    Windows drive/UNC absolute paths (``C:\\pkg``, ``\\\\share\\pkg``).
    Bare distribution names are never local paths, even when a same-named
    directory exists in the cwd (pip treats those as index names).
    """
    if not a or a.startswith("-") or "://" in a:
        return False
    if a in (".", ".."):
        return True
    lowered = a.lower()
    if lowered.endswith(_LOCAL_ARCHIVE_SUFFIXES) and os.path.isfile(a):
        return True
    has_separator = ("/" in a) or ("\\" in a)
    if not has_separator:
        return False
    if os.path.isdir(a):
        return True
    # Path-like archive references delegate even when missing so pip
    # produces its native error instead of a garbled store install.
    return lowered.endswith(_LOCAL_ARCHIVE_SUFFIXES)


def _is_pip_self_upgrade(args: List[str]) -> bool:
    """True when the command only targets pip itself (e.g. pip install --upgrade pip)."""
    positional = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in _VALUE_FLAGS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        positional.append(a)
        i += 1
    if not positional:
        return False
    return all(canonicalize_name(parse_requirement(p)[0] or p) == "pip" for p in positional)


def _should_global_route() -> bool:
    return os.environ.get("GPDS_FORCE_HOOK") == "1" or paths.is_global_pip_enabled()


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
    return any(_is_local_install_path(a) for a in args)


def _is_integrated_venv() -> bool:
    """Checks if the running interpreter has GPDS .pth integration in its site-packages."""
    try:
        import site
        candidates = []
        if hasattr(site, "getsitepackages"):
            candidates.extend(site.getsitepackages())
        sp = Path(sys.prefix) / ("Lib/site-packages" if os.name == "nt" else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
        candidates.append(str(sp))
        return any((Path(p) / "gpds.pth").is_file() for p in candidates if p)
    except Exception:
        return False


def _current_scripts_dir() -> Optional[Path]:
    """Scripts directory of the interpreter running pip (native pip parity)."""
    try:
        import sysconfig

        scripts = sysconfig.get_path("scripts")
        return Path(scripts) if scripts else None
    except Exception:
        return None


def _shim_console_scripts(store_path: str) -> None:
    scripts_dir = _current_scripts_dir()
    if scripts_dir is None:
        return
    try:
        store.install_script_shims(store_path, scripts_dir)
    except Exception as exc:
        if os.environ.get("GPDS_DEBUG"):
            sys.stderr.write(f"GPDS console-script shim warning for {store_path}: {exc}\n")


def _unshim_console_scripts(store_path: str) -> None:
    scripts_dir = _current_scripts_dir()
    if scripts_dir is None:
        return
    try:
        store.remove_script_shims(store_path, scripts_dir)
    except Exception:
        pass


def _active_project_root() -> Optional[Path]:
    env_root = os.environ.get("GPDS_PROJECT_ROOT")
    if env_root:
        p = Path(env_root)
        if p.is_dir():
            return p.resolve()
    return project.find_project_root()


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

        proj_root = _active_project_root()
        integrated_venv = _is_integrated_venv()
        if proj_root is None and not integrated_venv and not _should_global_route():
            # Outside GPDS-managed projects, integrated venvs, and global-pip mode, preserve native pip
            return original_install_run(self, options, args)

        if proj_root is None and _is_pip_self_upgrade(args):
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

        opts = extract_pip_install_options(args, options)
        no_deps = bool(getattr(options, "ignore_dependencies", False))

        installed_records = []
        batch_items = []
        try:
            rec = store.install(
                spec=specs,
                python=exe,
                build=opts["inferred_build"],
                index_url=opts["index_url"],
                extra_index_urls=opts["extra_index_urls"],
                find_links=opts["find_links"],
                constraint_files=opts["constraint_files"],
                only_binary=opts["only_binary"],
                no_binary=opts["no_binary"],
                no_deps=no_deps,
                offline=opts["no_index"],
                pre=opts["pre"],
            )
            all_installed = rec.get("installed_all", [rec])
            batch_items.extend(all_installed)
            # Track primary requested top-level specs
            req_names = {canonicalize_name(parse_requirement(s)[0] or s) for s in specs}
            for item in all_installed:
                if canonicalize_name(item["name"]) in req_names:
                    installed_records.append(item)
            if not installed_records:
                installed_records.append(rec)
            for r in installed_records:
                print(f"GPDS: Successfully installed {r['name']}-{r['version']} [{r['build']}] -> {r['store_path']}")
        except Exception as e:
            sys.stderr.write(f"GPDS install error for '{' '.join(specs)}': {e}\n")
            return 1

        if batch_items:
            if proj_root is not None:
                manifest_type = "gpds.toml" if (proj_root / "gpds.toml").is_file() else "requirements"
                db.bind_project_packages_batch(str(proj_root), batch_items, manifest_type=manifest_type)
                if (proj_root / "gpds.toml").is_file():
                    for rec in installed_records:
                        project.update_toml_dependency(proj_root, rec["name"], f"=={rec['version']}")
            if integrated_venv or proj_root is None:
                db.bind_env_packages_batch(env_id, batch_items)
            for item in batch_items:
                _shim_console_scripts(item["store_path"])

        if installed_records:
            summary = ", ".join(f"{r['name']}-{r['version']}" for r in installed_records)
            print(f"Successfully installed {summary}")
        return 0

    def gpds_uninstall_run(self, options, args):
        if os.environ.get("GPDS_BYPASS_HOOK") == "1":
            return original_uninstall_run(self, options, args)

        proj_root = _active_project_root()
        integrated_venv = _is_integrated_venv()
        if proj_root is None and not integrated_venv and not _should_global_route():
            return original_uninstall_run(self, options, args)

        env_id, _exe, _py_ver, _prefix = get_environment_info()
        pkgs_to_uninstall, _ = parse_install_arguments(args, options)
        pkgs_to_uninstall = [
            (parse_requirement(a)[0] or a) for a in pkgs_to_uninstall if a
        ]
        pkgs_to_uninstall = [p for p in pkgs_to_uninstall if p]
        if not pkgs_to_uninstall:
            return original_uninstall_run(self, options, args)

        env_packages = db.get_env_packages(env_id)
        env_pkg_map = {canonicalize_name(p[0]): (p[0], p[1], p[2], p[3]) for p in env_packages}
        proj_pkg_map = {}
        if proj_root is not None:
            proj_pkg_map = {canonicalize_name(p[0]): (p[0], p[1], p[2], p[3]) for p in db.get_project_packages(str(proj_root))}

        uninstalled = []
        fallback_pkgs = []
        for raw_name in pkgs_to_uninstall:
            norm_name = canonicalize_name(raw_name)
            did_unbind = False
            if proj_root is not None and norm_name in proj_pkg_map:
                orig_name, version, p_build, _store_p = proj_pkg_map[norm_name]
                db.unbind_project_package(str(proj_root), norm_name)
                project.remove_toml_dependency(proj_root, norm_name)
                _unshim_console_scripts(_store_p)
                uninstalled.append(f"{orig_name}-{version}")
                did_unbind = True
                print(f"GPDS: Unbound {orig_name} {version} from project '{proj_root.name}'.")
                rc = db.reference_count(norm_name, version, p_build)
                if rc > 0:
                    print(f"GPDS: Package files preserved in Global Store (referenced by {rc} active reference(s)).")
            if norm_name in env_pkg_map and (integrated_venv or proj_root is None):
                orig_name, version, p_build, _store_p = env_pkg_map[norm_name]
                db.remove_env_package(env_id, norm_name)
                db.remove_reference(env_id, norm_name, version, p_build)
                _unshim_console_scripts(_store_p)
                if not did_unbind:
                    uninstalled.append(f"{orig_name}-{version}")
                    print(f"GPDS: Unbound {orig_name} {version} from current environment.")
                    rc = db.reference_count(norm_name, version, p_build)
                    if rc > 0:
                        print(f"GPDS: Package files preserved in Global Store (referenced by {rc} other environment(s)).")
                did_unbind = True
            if not did_unbind:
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
