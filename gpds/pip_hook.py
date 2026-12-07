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

from . import db, project, store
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


def extract_pip_index_options(args: List[str], options=None):
    """Extracts (index_url, extra_index_urls, find_links, pre, no_index, inferred_build)
    preserving primary --index-url separately from --extra-index-url."""
    index_url: Optional[str] = getattr(options, "index_url", None) if options else None
    extra_urls: List[str] = list(getattr(options, "extra_index_urls", None) or []) if options else []
    find_links: List[str] = list(getattr(options, "find_links", None) or []) if options else []
    pre: bool = bool(getattr(options, "pre", False)) if options else False
    no_index: bool = bool(getattr(options, "no_index", False)) if options else False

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
            if args[i + 1] not in extra_urls:
                extra_urls.append(args[i + 1])
            i += 2
            continue
        elif a.startswith("--extra-index-url="):
            val = a.split("=", 1)[1]
            if val not in extra_urls:
                extra_urls.append(val)
        elif a in ("-f", "--find-links") and i + 1 < len(args):
            if args[i + 1] not in find_links:
                find_links.append(args[i + 1])
            i += 2
            continue
        elif a.startswith("--find-links="):
            val = a.split("=", 1)[1]
            if val not in find_links:
                find_links.append(val)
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

    return index_url, extra_urls, find_links, pre, no_index, inferred_build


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
        if proj_root is None and not integrated_venv and os.environ.get("GPDS_FORCE_HOOK") != "1":
            # Outside GPDS-managed projects and integrated venvs, preserve native pip behavior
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

        index_url, extra_urls, find_links, pre, no_index, inferred_build = extract_pip_index_options(args, options)
        no_deps = bool(getattr(options, "ignore_dependencies", False))

        installed_records = []
        batch_items = []
        try:
            rec = store.install(
                spec=specs,
                python=exe,
                build=inferred_build,
                index_url=index_url,
                extra_index_urls=extra_urls,
                find_links=find_links,
                no_deps=no_deps,
                offline=no_index,
                pre=pre,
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

        if installed_records:
            summary = ", ".join(f"{r['name']}-{r['version']}" for r in installed_records)
            print(f"Successfully installed {summary}")
        return 0

    def gpds_uninstall_run(self, options, args):
        if os.environ.get("GPDS_BYPASS_HOOK") == "1":
            return original_uninstall_run(self, options, args)

        proj_root = _active_project_root()
        integrated_venv = _is_integrated_venv()
        if proj_root is None and not integrated_venv and os.environ.get("GPDS_FORCE_HOOK") != "1":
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
