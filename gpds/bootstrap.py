"""
GPDS Runtime Dependency Selector & Bootstrap Hook.
Intercepts Python startup, reads active environment and project requirements,
resolves complete dependency graphs with conflict detection via PEP 440 solver,
and injects selected package paths into sys.path.
"""
import atexit
import os
import re
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import paths, project, resolver
from .pep440 import (
    SimpleSpecifierSet,
    canonicalize_name,
    evaluate_marker,
    parse_requirement,
    parse_version,
)


def _get_home() -> Path:
    return paths.home()


def _clean_text(text: str) -> str:
    """Strips UTF-8 BOM and normalizes line endings."""
    return text.lstrip("\ufeff").replace("\r\n", "\n")


def parse_requirements_text(text: str) -> List[str]:
    reqs = []
    text = _clean_text(text)
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        # Strip inline comment preserving markers/quotes where safe
        if ";" not in line:
            line = re.sub(r"\s+#.*$", "", line).strip()
        if line:
            reqs.append(line)
    return reqs


def _parse_pyproject_dependencies(text: str) -> List[str]:
    try:
        import tomllib  # Python 3.11+
        data = tomllib.loads(text)
        deps = data.get("project", {}).get("dependencies", [])
        if isinstance(deps, list):
            return [str(d).strip() for d in deps if isinstance(d, str) and d.strip()]
    except Exception:
        pass

    # Fallback scoped to [project] section on Python 3.10
    sec = re.search(r"(?ms)^\[project\]\s*(.*?)(?=^\[|\Z)", text)
    if not sec:
        return []
    m = re.search(r"dependencies\s*=\s*\[(.*?)\]", sec.group(1), re.DOTALL)
    if not m:
        return []
    out = []
    for item in m.group(1).split(","):
        item = re.sub(r"#.*$", "", item).strip().strip('"').strip("'").strip()
        if item:
            out.append(item)
    return out


def scan_project_context() -> Tuple[Optional[Path], List[str], List[str], Optional[str]]:
    """Returns (project_root, requirement_specs, constraint_specs, build_preference)."""
    reqs: List[str] = []
    cons: List[str] = []
    build_pref: Optional[str] = None

    env_proj = os.environ.get("GPDS_PROJECT_ROOT")
    start = Path(env_proj) if env_proj else None
    target_dir = project.find_project_root(start_dir=start, max_up=4)
    if target_dir is None:
        return None, reqs, cons, build_pref

    toml_data = project.load_gpds_toml(target_dir)
    if toml_data:
        t_reqs, t_cons, build_pref = project.toml_dependencies_to_specs(toml_data)
        reqs.extend(t_reqs)
        cons.extend(t_cons)

    for name in ("requirements.txt", "pyproject.toml"):
        fp = target_dir / name
        if not fp.is_file():
            continue
        try:
            text = _clean_text(fp.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        if name == "requirements.txt":
            reqs.extend(parse_requirements_text(text))
        else:
            reqs.extend(_parse_pyproject_dependencies(text))

    cf = target_dir / "constraints.txt"
    if cf.is_file():
        try:
            cons.extend(parse_requirements_text(_clean_text(cf.read_text(encoding="utf-8", errors="ignore"))))
        except Exception:
            pass

    # Include SQLite project-bound packages if no explicit manifest specs conflicted
    try:
        from . import db as _db
        proj_bound = _db.get_project_packages(str(target_dir))
        existing_names = {parse_requirement(r)[0] for r in reqs if parse_requirement(r)[0]}
        for pkg, ver, _bld, _sp in proj_bound:
            cname = canonicalize_name(pkg)
            if cname not in existing_names:
                reqs.append(f"{cname}=={ver}")
    except Exception:
        pass

    # Apply gpds.lock pinned constraints if python ABI matches and no explicit overrides conflict
    lock_data = project.load_lockfile(target_dir)
    if lock_data and lock_data.get("python_abi") == f"cp{sys.version_info.major}{sys.version_info.minor}":
        locked_pkgs = lock_data.get("packages", {})
        if not reqs:
            for lname, linfo in locked_pkgs.items():
                if isinstance(linfo, dict) and linfo.get("version"):
                    reqs.append(f"{canonicalize_name(lname)}=={linfo['version']}")
        else:
            for lname, linfo in locked_pkgs.items():
                if isinstance(linfo, dict) and linfo.get("version"):
                    cons.append(f"{canonicalize_name(lname)}=={linfo['version']}")

    return target_dir, reqs, cons, build_pref


def scan_project_requirements() -> List[str]:
    """
    Scans cwd (or up to 4 parent directories) for gpds.toml / gpds.lock /
    requirements.txt / pyproject.toml and returns requirement specs.
    """
    _root, reqs, _cons, _bp = scan_project_context()
    return reqs


def scan_project_constraints() -> List[str]:
    """Reads constraints.txt and gpds.toml [constraints] from the nearest project root."""
    _root, _reqs, cons, _bp = scan_project_context()
    return cons


def load_store_packages() -> List[Tuple]:
    """Loads indexed package records from SQLite for zero-disk-I/O resolution."""
    db_file = paths.db_path()
    if not db_file.exists():
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(db_file), timeout=5.0)
        try:
            rows = conn.execute(
                """SELECT name, version, build, store_path, python_requires,
                          wheel_tags, requires_dist, provides_extra, cuda_tag,
                          abi_tag, platform_tag
                   FROM packages
                   WHERE install_status IS NULL OR install_status='ready'"""
            ).fetchall()
            return [
                (canonicalize_name(r[0]), str(r[1]), r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10])
                for r in rows
            ]
        except sqlite3.OperationalError:
            rows = conn.execute("SELECT name, version, build, store_path, python_requires FROM packages").fetchall()
            return [(canonicalize_name(r[0]), str(r[1]), r[2], r[3], r[4]) for r in rows]
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def load_env_bound_packages(python_exe: str) -> List[str]:
    """Loads packages explicitly bound to this interpreter in GPDS database."""
    db_file = paths.db_path()
    if not db_file.exists():
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(db_file), timeout=5.0)
        try:
            from . import db as _db
            env_id = _db.resolve_env_id(python_exe)
        except Exception:
            env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, python_exe))
        rows = conn.execute("SELECT package, version FROM env_packages WHERE env_id=?", (env_id,)).fetchall()
        if not rows:
            try:
                from . import db as _db
                env_row = _db.get_env_by_python(python_exe)
                if env_row:
                    rows = conn.execute("SELECT package, version FROM env_packages WHERE env_id=?", (env_row[0],)).fetchall()
            except Exception:
                pass
        if not rows and os.name == "nt":
            norm = os.path.abspath(python_exe)
            env_row = conn.execute("SELECT id FROM environments WHERE LOWER(python)=LOWER(?)", (norm,)).fetchone()
            if env_row:
                rows = conn.execute("SELECT package, version FROM env_packages WHERE env_id=?", (env_row[0],)).fetchall()
        return [f"{canonicalize_name(r[0])}=={r[1]}" for r in rows]
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def read_package_requires(store_path: str) -> List[str]:
    """Reads Requires-Dist specifications from .dist-info/METADATA."""
    sp = Path(store_path)
    reqs: List[str] = []
    if not sp.exists():
        return reqs
    for dist in sp.glob("*.dist-info"):
        meta = dist / "METADATA"
        if meta.exists():
            try:
                for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line.strip():
                        break
                    if line.startswith("Requires-Dist:"):
                        req = line.split(":", 1)[1].strip()
                        reqs.append(req)
            except Exception:
                pass
    return reqs


def _wheel_tags_compatible(store_path: str) -> bool:
    """Checks .dist-info/WHEEL tags against current Python ABI."""
    sp = Path(store_path)
    if not sp.exists():
        return False
    cur_major, cur_minor = sys.version_info.major, sys.version_info.minor
    cur_abi = f"cp{cur_major}{cur_minor}"
    for dist in sp.glob("*.dist-info"):
        wf = dist / "WHEEL"
        if not wf.exists():
            continue
        try:
            tags = [
                line.split(":", 1)[1].strip().lower()
                for line in wf.read_text(encoding="utf-8", errors="ignore").splitlines()
                if line.startswith("Tag:")
            ]
            if not tags:
                continue
            for tag in tags:
                parts = tag.split("-")
                if len(parts) < 3:
                    return True
                py_tag, abi_tag, _plat = parts[0], parts[1], parts[2]
                if abi_tag in ("none", cur_abi):
                    return True
                if abi_tag == "abi3" and py_tag.startswith("cp") and len(py_tag) >= 4:
                    min_major = int(py_tag[2])
                    min_minor = int(py_tag[3:])
                    if (cur_major, cur_minor) >= (min_major, min_minor):
                        return True
            return False
        except Exception:
            pass
    return True


def is_build_compatible(build: str, store_path: Optional[str] = None, python_requires: Optional[str] = None) -> bool:
    """Verifies whether a stored package build and Requires-Python match current interpreter."""
    return resolver.is_build_compatible(build, store_path=store_path, python_requires=python_requires)


def resolve_dependency_graph(
    initial_specs: List[str],
    store_packages: List[Tuple],
    fallback_specs: Optional[List[str]] = None,
    constraint_specs: Optional[List[str]] = None,
) -> Tuple[List[str], List[str], Dict[str, Tuple[Any, str, str]]]:
    """
    Resolves complete transitive dependency graph with constraint accumulation and backtracking.
    Delegates to gpds.resolver.resolve() and returns (resolved_store_paths, conflict_messages, selected_map).
    """
    res = resolver.resolve(
        initial_specs=initial_specs,
        store_packages=store_packages,
        fallback_specs=fallback_specs,
        constraint_specs=constraint_specs,
    )
    return res.resolved_paths, res.conflicts, res.selected


def resolve_dependency_closure(initial_specs: List[str], store_packages: List[Tuple]) -> List[str]:
    """Backwards-compatible wrapper returning resolved store paths list."""
    paths_list, _conflicts, _sel = resolve_dependency_graph(initial_specs, store_packages)
    return paths_list


def _install_missing_dependency_blocker(blocked_names: Set[str], reasons: List[str]) -> None:
    """Blocks silent fallback to system site-packages for unresolved/conflicting project dependencies."""
    if not blocked_names:
        return
    from importlib.abc import MetaPathFinder

    norm_blocked = {n.replace("-", "_").lower() for n in blocked_names if n}
    reason_text = "; ".join(reasons[:5])

    class _GPDSMissingDependencyBlocker(MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            top = fullname.split(".", 1)[0].replace("-", "_").lower()
            if top in norm_blocked:
                raise ModuleNotFoundError(
                    f"GPDS strict isolation blocked import of '{fullname}': {reason_text}. "
                    f"Install into GPDS store (e.g. 'gpds pip install ...') or set GPDS_ALLOW_SYSTEM_FALLBACK=1.",
                    name=fullname,
                )
            return None

    sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "_GPDSMissingDependencyBlocker"]
    sys.meta_path.insert(0, _GPDSMissingDependencyBlocker())


def activate():
    """
    Core activation function: runs at Python startup, scans project requirements,
    isolates __pycache__ per runtime, acquires atomic process leases, blocks silent
    system fallback on missing/conflicting project deps, and binds sys.path.
    """
    if os.environ.get("GPDS_BYPASS_HOOK") == "1" or os.environ.get("GPDS_DISABLE") == "1":
        return

    proj_root, project_specs, constraint_specs, build_pref = scan_project_context()
    env_specs = load_env_bound_packages(sys.executable)
    if not project_specs and not env_specs:
        return

    store_pkgs = load_store_packages()
    res = resolver.resolve(
        initial_specs=project_specs,
        store_packages=store_pkgs,
        fallback_specs=env_specs,
        constraint_specs=constraint_specs,
        build_preference=build_pref,
    )
    if not res.resolved_paths and constraint_specs:
        # Retry without stale lockfile constraints if project manifest changed
        res = resolver.resolve(
            initial_specs=project_specs,
            store_packages=store_pkgs,
            fallback_specs=env_specs,
            build_preference=build_pref,
        )

    if os.environ.get("GPDS_DEBUG"):
        for c in res.conflicts:
            sys.stderr.write(f"GPDS dependency conflict: {c}\n")
        for m in res.missing:
            sys.stderr.write(f"GPDS missing dependency: {m}\n")
        for w in res.runtime_warnings:
            sys.stderr.write(f"GPDS runtime isolation warning: {w}\n")

    allow_fallback = os.environ.get("GPDS_ALLOW_SYSTEM_FALLBACK") == "1"
    if project_specs and (res.missing or res.conflicts) and not allow_fallback:
        blocked: Set[str] = set()
        for m in res.missing:
            pname = parse_requirement(m.split(" (required by", 1)[0])[0]
            if pname:
                blocked.add(pname)
        if res.conflicts:
            for raw in project_specs:
                pname = parse_requirement(raw)[0]
                if pname and pname not in res.selected:
                    blocked.add(pname)
        reasons = list(res.conflicts) + [f"missing {m}" for m in res.missing]
        _install_missing_dependency_blocker(blocked, reasons)
        if os.environ.get("GPDS_STRICT") == "1":
            for r in reasons:
                sys.stderr.write(f"GPDS strict error: {r}\n")
            raise SystemExit(1)

    if not res.resolved_paths:
        return

    # Separate __pycache__ per project/runtime so shared store stays immutable
    if hasattr(sys, "pycache_prefix") and sys.pycache_prefix is None and not os.environ.get("PYTHONPYCACHEPREFIX"):
        try:
            sys.pycache_prefix = str(project.runtime_pycache_dir(proj_root, fallback_key=sys.executable))
        except Exception:
            pass

    # Acquire active process leases atomically BEFORE binding sys.path (fail-closed)
    if os.environ.get("GPDS_NO_LEASE") != "1" and res.selected:
        from . import db as _db
        pid_str = _db.resolve_project_id(str(proj_root)) if proj_root else _db.resolve_env_id(sys.executable)
        lease_ids: List[str] = []
        try:
            lease_items = [
                {"name": name, "version": str(info[0]), "build": info[1]}
                for name, info in res.selected.items()
            ]
            lease_ids, unavail = _db.acquire_leases_checked(os.getpid(), pid_str, lease_items, require_ready=True)
            if unavail:
                _db.release_leases(lease_ids=lease_ids)
                lease_ids = []
                # Re-resolve once if GC was mid-deleting an unreferenced package
                store_pkgs = load_store_packages()
                res = resolver.resolve(
                    initial_specs=project_specs,
                    store_packages=store_pkgs,
                    fallback_specs=env_specs,
                    constraint_specs=constraint_specs,
                    build_preference=build_pref,
                )
                if res.selected:
                    lease_items = [
                        {"name": name, "version": str(info[0]), "build": info[1]}
                        for name, info in res.selected.items()
                    ]
                    lease_ids, unavail = _db.acquire_leases_checked(os.getpid(), pid_str, lease_items, require_ready=True)
            if unavail:
                _db.release_leases(lease_ids=lease_ids)
                raise RuntimeError(f"Unable to acquire process leases for unavailable packages: {unavail}")
            if lease_ids:
                atexit.register(_db.release_leases, None, lease_ids)
        except Exception as exc:
            if lease_ids:
                try:
                    _db.release_leases(lease_ids=lease_ids)
                except Exception:
                    pass
            sys.stderr.write(f"GPDS lease acquisition error (fail-closed): {exc}\n")
            if project_specs:
                _install_missing_dependency_blocker(set(res.selected.keys()), [f"lease failure: {exc}"])
            if os.environ.get("GPDS_STRICT") == "1" or (proj_root is not None and (proj_root / "gpds.toml").is_file()):
                raise SystemExit(1)
            return

    # Keep sys.path[0] (script directory or cwd) ahead of store packages
    insert_idx = 1 if len(sys.path) > 0 else 0
    for p in reversed(res.resolved_paths):
        if Path(p).exists():
            if p in sys.path:
                sys.path.remove(p)
            sys.path.insert(insert_idx, p)


def install_pip_finder():
    """
    Installs a lazy meta-path hook that patches pip after its package finishes
    importing. Patching from find_spec() is unsafe: it imports pip._internal
    while the parent ``pip`` package is still initializing, which on Python 3.14
    leaves ``pip._internal`` missing from the parent module and breaks pip's
    logging configuration.
    """
    from importlib.abc import MetaPathFinder
    from importlib.machinery import PathFinder

    class _GPDSPipLoader:
        def __init__(self, loader):
            self._loader = loader

        def create_module(self, spec):
            create = getattr(self._loader, "create_module", None)
            return create(spec) if create else None

        def exec_module(self, module):
            self._loader.exec_module(module)
            try:
                from . import pip_hook
                pip_hook.patch(module)
            except Exception:
                pass

        def __getattr__(self, name):
            return getattr(self._loader, name)

    class _GPDSPipFinder(MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            if fullname != "pip":
                return None
            spec = PathFinder.find_spec(fullname, path)
            if spec is None or spec.loader is None:
                return None
            if not isinstance(spec.loader, _GPDSPipLoader):
                spec.loader = _GPDSPipLoader(spec.loader)
            return spec

    if not any(type(f).__name__ == "_GPDSPipFinder" for f in sys.meta_path):
        sys.meta_path.insert(0, _GPDSPipFinder())


def write_bootstrap(dest: Path):
    """Writes a self-contained bootstrap stub into a virtual environment or target directory."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    stub = (
        "# GPDS Bootstrap Stub\n"
        "import os, sys\n"
        "if os.environ.get('GPDS_BYPASS_HOOK') != '1' and os.environ.get('GPDS_DISABLE') != '1':\n"
        "    _gpds_home = os.environ.get('GPDS_HOME') or os.path.join(\n"
        "        os.environ.get('LOCALAPPDATA', os.path.expanduser('~')), 'GPDS'\n"
        "    )\n"
        "    if _gpds_home and os.path.isdir(_gpds_home) and _gpds_home not in sys.path:\n"
        "        sys.path.insert(0, _gpds_home)\n"
        "    try:\n"
        "        import gpds.bootstrap as _b\n"
        "        _b.activate()\n"
        "        _b.install_pip_finder()\n"
        "    except Exception as _e:\n"
        "        if os.environ.get('GPDS_DEBUG'):\n"
        "            sys.stderr.write(f'GPDS bootstrap notice: {_e}\\n')\n"
    )
    dest.write_text(stub, encoding="utf-8")
