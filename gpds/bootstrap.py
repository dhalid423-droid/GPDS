"""
GPDS Runtime Dependency Selector & Bootstrap Hook.
Intercepts Python startup, reads active environment and project requirements,
resolves complete dependency graphs with conflict detection via PEP 440 solver,
and injects selected package paths into sys.path.
"""
import os
import re
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import paths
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


def scan_project_requirements() -> List[str]:
    """
    Scans cwd for requirements.txt / pyproject.toml.
    If neither exists in cwd, walks up to 4 parent directories and stops at the
    nearest ancestor directory that defines project requirements.
    """
    reqs: List[str] = []
    try:
        cwd = Path.cwd()
    except Exception:
        return reqs

    target_dir = None
    cur = cwd
    for _ in range(5):
        if (cur / "requirements.txt").is_file() or (cur / "pyproject.toml").is_file():
            target_dir = cur
            break
        if cur.parent == cur:
            break
        cur = cur.parent

    if target_dir is None:
        return reqs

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
    return reqs


def load_store_packages() -> List[Tuple[str, str, str, str, Optional[str]]]:
    """Loads all package records (name, version, build, store_path, python_requires) from SQLite."""
    db_file = paths.db_path()
    if not db_file.exists():
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(db_file), timeout=5.0)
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
    if python_requires:
        py_ver = ".".join(str(x) for x in sys.version_info[:3])
        if not SimpleSpecifierSet(python_requires).contains(py_ver):
            return False

    current_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
    if build.startswith("cp") and build != current_abi:
        return False

    if store_path and not _wheel_tags_compatible(store_path):
        return False

    return True


def _normalize_store_tuples(store_packages: List[Tuple]) -> List[Tuple[str, str, str, str, Optional[str]]]:
    out = []
    for row in store_packages:
        if len(row) == 4:
            out.append((canonicalize_name(row[0]), str(row[1]), row[2], row[3], None))
        else:
            out.append((canonicalize_name(row[0]), str(row[1]), row[2], row[3], row[4]))
    return out


def resolve_dependency_graph(
    initial_specs: List[str],
    store_packages: List[Tuple],
    fallback_specs: Optional[List[str]] = None,
) -> Tuple[List[str], List[str], Dict[str, Tuple[Any, str, str]]]:
    """
    Resolves complete transitive dependency graph with constraint accumulation and backtracking.
    Never silently substitutes an incompatible version when a specifier fails.
    Returns (resolved_store_paths, conflict_messages, selected_map).
    """
    current_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
    by_name: Dict[str, List[Tuple[Any, int, str, str]]] = {}
    for name, version_str, build, store_path, py_req in _normalize_store_tuples(store_packages):
        if not Path(store_path).exists():
            continue
        if not is_build_compatible(build, store_path=store_path, python_requires=py_req):
            continue
        v = parse_version(version_str)
        # Prefer exact ABI builds over 'default' at identical version
        build_rank = 2 if build == current_abi else (1 if build != "default" else 0)
        by_name.setdefault(name, []).append((v, build_rank, build, store_path))

    for name in by_name:
        by_name[name].sort(key=lambda item: (item[0], item[1]), reverse=True)

    # Parse direct specs, keeping project constraints higher priority than env bindings for same package
    direct_constraints: Dict[str, List[Tuple[SimpleSpecifierSet, str]]] = {}
    direct_extras: Dict[str, Set[str]] = {}
    direct_order: List[str] = []

    for raw in initial_specs:
        parsed = parse_requirement(raw)
        if not parsed or not parsed[0]:
            continue
        name, extras, spec_set, marker = parsed
        if marker and not evaluate_marker(marker):
            continue
        if name not in by_name:
            continue
        if name not in direct_order:
            direct_order.append(name)
        direct_constraints.setdefault(name, []).append((spec_set, "project"))
        direct_extras.setdefault(name, set()).update(extras)

    for raw in (fallback_specs or []):
        parsed = parse_requirement(raw)
        if not parsed or not parsed[0]:
            continue
        name, extras, spec_set, marker = parsed
        if name in direct_constraints:
            continue
        if marker and not evaluate_marker(marker):
            continue
        if name not in by_name:
            continue
        if name not in direct_order:
            direct_order.append(name)
        direct_constraints.setdefault(name, []).append((spec_set, "env"))
        direct_extras.setdefault(name, set()).update(extras)

    best_conflicts: List[str] = []
    steps = 0
    MAX_STEPS = 4000

    def _satisfies_all(ver: Any, c_list: List[Tuple[SimpleSpecifierSet, str]]) -> bool:
        return all(sp.contains(ver) for sp, _ in c_list)

    def _solve(
        queue: List[str],
        chosen: Dict[str, Tuple[Any, str, str]],
        constraints: Dict[str, List[Tuple[SimpleSpecifierSet, str]]],
        extras_map: Dict[str, Set[str]],
    ) -> Optional[Dict[str, Tuple[Any, str, str]]]:
        nonlocal steps
        steps += 1
        if steps > MAX_STEPS:
            return None

        while queue:
            pkg = queue[0]
            if pkg in chosen:
                chosen_ver = chosen[pkg][0]
                pkg_cons = constraints.get(pkg, [])
                if not _satisfies_all(chosen_ver, pkg_cons):
                    details = "; ".join(f"{str(sp) or '*'} ({src})" for sp, src in pkg_cons)
                    best_conflicts.append(f"Conflict for '{pkg}': selected {chosen_ver} violates [{details}]")
                    return None
                queue = queue[1:]
                continue
            break

        if not queue:
            # Verify final global consistency of all chosen packages against all accumulated constraints
            for pkg, info in chosen.items():
                if not _satisfies_all(info[0], constraints.get(pkg, [])):
                    details = "; ".join(f"{str(sp) or '*'} ({src})" for sp, src in constraints.get(pkg, []))
                    best_conflicts.append(f"Conflict for '{pkg}': version {info[0]} fails [{details}]")
                    return None
            return chosen

        pkg = queue[0]
        rest_queue = queue[1:]
        c_list = constraints.get(pkg, [])
        matching = [c for c in by_name.get(pkg, []) if _satisfies_all(c[0], c_list)]

        if not matching:
            details = "; ".join(f"{str(sp) or '*'} ({src})" for sp, src in c_list)
            best_conflicts.append(f"No stored version of '{pkg}' satisfies [{details}]")
            return None

        for ver, _rank, bld, spath in matching:
            new_chosen = dict(chosen)
            new_chosen[pkg] = (ver, bld, spath)

            new_constraints = {k: list(v) for k, v in constraints.items()}
            new_extras = {k: set(v) for k, v in extras_map.items()}
            new_queue = list(rest_queue)

            parent_extras = new_extras.get(pkg, set())
            conflict_found = False

            for dep_spec in read_package_requires(spath):
                d_parsed = parse_requirement(dep_spec)
                if not d_parsed or not d_parsed[0]:
                    continue
                d_name, d_extras, d_spec_set, d_marker = d_parsed
                if d_marker and not evaluate_marker(d_marker, extras=parent_extras):
                    continue
                if d_name not in by_name:
                    continue

                new_constraints.setdefault(d_name, []).append((d_spec_set, f"{pkg}=={ver}"))
                new_extras.setdefault(d_name, set()).update(d_extras)

                if d_name in new_chosen:
                    if not d_spec_set.contains(new_chosen[d_name][0]):
                        best_conflicts.append(
                            f"Conflict on '{d_name}': {pkg}=={ver} requires '{d_spec_set}' but selected '{new_chosen[d_name][0]}'"
                        )
                        conflict_found = True
                        break
                elif d_name not in new_queue:
                    new_queue.append(d_name)

            if conflict_found:
                continue

            sol = _solve(new_queue, new_chosen, new_constraints, new_extras)
            if sol is not None:
                return sol

        return None

    solution = _solve(direct_order, {}, direct_constraints, direct_extras)
    if solution is None:
        return [], best_conflicts[:5], {}

    resolved_paths: List[str] = []
    for info in solution.values():
        sp = info[2]
        if sp not in resolved_paths and Path(sp).exists():
            resolved_paths.append(sp)
    return resolved_paths, [], solution


def resolve_dependency_closure(initial_specs: List[str], store_packages: List[Tuple]) -> List[str]:
    """Backwards-compatible wrapper returning resolved store paths list."""
    paths_list, _conflicts, _sel = resolve_dependency_graph(initial_specs, store_packages)
    return paths_list


def activate():
    """
    Core activation function: runs at Python startup, scans requirements,
    and prepends compatible store package paths to sys.path.
    """
    if os.environ.get("GPDS_BYPASS_HOOK") == "1" or os.environ.get("GPDS_DISABLE") == "1":
        return

    project_specs = scan_project_requirements()
    env_specs = load_env_bound_packages(sys.executable)
    if not project_specs and not env_specs:
        return

    store_pkgs = load_store_packages()
    if not store_pkgs:
        return

    resolved_paths, conflicts, _ = resolve_dependency_graph(project_specs, store_pkgs, fallback_specs=env_specs)
    if conflicts and os.environ.get("GPDS_DEBUG"):
        for c in conflicts:
            sys.stderr.write(f"GPDS dependency conflict: {c}\n")
    if not resolved_paths:
        return

    # Keep sys.path[0] (script directory or cwd) ahead of store packages
    insert_idx = 1 if len(sys.path) > 0 else 0
    for p in reversed(resolved_paths):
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
