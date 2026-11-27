"""
GPDS Runtime Dependency Selector & Bootstrap Hook.
Intercepts Python startup, reads active environment and project requirements,
resolves dependencies from the Global Store using PEP 440 specifiers,
and injects selected package paths into sys.path.
"""
import os
import sys
import uuid
import re
from pathlib import Path
from typing import List, Dict, Tuple, Set, Optional

from . import paths
from .pep440 import (
    canonicalize_name,
    parse_requirement,
    parse_version,
    SimpleSpecifierSet,
    evaluate_marker,
)

def _get_home() -> Path:
    return paths.home()

def _clean_text(text: str) -> str:
    """Strips UTF-8 BOM, carriage returns, and trailing whitespaces."""
    return text.lstrip("\ufeff").replace("\r\n", "\n")

def parse_requirements_text(text: str) -> List[str]:
    reqs = []
    text = _clean_text(text)
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        reqs.append(line)
    return reqs

def scan_project_requirements() -> List[str]:
    """
    Scans current working directory and up to 4 parent levels for project dependency specifications
    (requirements.txt, pyproject.toml).
    """
    reqs = []
    try:
        cwd = Path.cwd()
    except Exception:
        return reqs

    candidates = [cwd / "requirements.txt", cwd / "pyproject.toml"]
    p = cwd
    for _ in range(4):
        for name in ("requirements.txt", "pyproject.toml"):
            fp = p / name
            if fp.exists() and fp not in candidates:
                candidates.append(fp)
        p = p.parent

    for fp in candidates:
        if not fp.exists() or not fp.is_file():
            continue
        try:
            text = _clean_text(fp.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue

        if fp.name == "requirements.txt":
            reqs.extend(parse_requirements_text(text))
        elif fp.name == "pyproject.toml":
            # Extract dependencies list from pyproject.toml
            if "dependencies" in text:
                m = re.search(r"dependencies\s*=\s*\[(.*?)\]", text, re.DOTALL)
                if m:
                    for item in m.group(1).split(","):
                        item = item.strip().strip('"').strip("'").strip()
                        if item and not item.startswith("#"):
                            reqs.append(item)
    return reqs

def load_store_packages() -> List[Tuple[str, str, str, str]]:
    """Loads all package records from GPDS SQLite database."""
    import sqlite3
    db_file = paths.db_path()
    if not db_file.exists():
        return []
    try:
        conn = sqlite3.connect(str(db_file), timeout=5.0)
        rows = conn.execute("SELECT name, version, build, store_path FROM packages").fetchall()
        conn.close()
        return [(canonicalize_name(r[0]), str(r[1]), r[2], r[3]) for r in rows]
    except Exception:
        return []

def load_env_bound_packages(python_exe: str) -> List[str]:
    """Loads packages explicitly bound to this environment in GPDS database."""
    import sqlite3
    db_file = paths.db_path()
    if not db_file.exists():
        return []
    try:
        conn = sqlite3.connect(str(db_file), timeout=5.0)
        env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, python_exe))
        rows = conn.execute("SELECT package, version FROM env_packages WHERE env_id=?", (env_id,)).fetchall()
        conn.close()
        return [f"{canonicalize_name(r[0])}=={r[1]}" for r in rows]
    except Exception:
        return []

def read_package_requires(store_path: str) -> List[str]:
    """Reads Requires-Dist specifications from .dist-info/METADATA."""
    sp = Path(store_path)
    reqs = []
    if not sp.exists():
        return reqs
    for dist in sp.glob("*.dist-info"):
        meta = dist / "METADATA"
        if meta.exists():
            try:
                for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("Requires-Dist:"):
                        req = line.split(":", 1)[1].strip()
                        reqs.append(req)
            except Exception:
                pass
    return reqs

def is_build_compatible(build: str) -> bool:
    """Verifies if a package build tag is compatible with the current Python interpreter."""
    if build in ("default", "any", "none-any"):
        return True
    current_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
    if build.startswith("cp"):
        return build == current_abi
    # GPU / CUDA tags: cu124, cpu
    if build in ("cpu", "cu118", "cu121", "cu124", "cu126"):
        return True
    return True

def resolve_dependency_closure(
    initial_specs: List[str],
    store_packages: List[Tuple[str, str, str, str]],
) -> List[str]:
    """
    Resolves the complete transitive closure of required packages using PEP 440 matching.
    Returns ordered list of store filesystem paths to prepend to sys.path.
    """
    by_name: Dict[str, List[Tuple[Any, str, str]]] = {}
    for name, version_str, build, store_path in store_packages:
        if not is_build_compatible(build):
            continue
        v = parse_version(version_str)
        by_name.setdefault(name, []).append((v, build, store_path))

    # Sort each package's available versions descending
    for name in by_name:
        by_name[name].sort(key=lambda item: item[0], reverse=True)

    from collections import deque
    pending = deque(initial_specs)
    resolved_paths: List[str] = []
    resolved_names: Set[str] = set()

    while pending:
        raw_spec = pending.popleft()
        parsed = parse_requirement(raw_spec)
        if not parsed or not parsed[0]:
            continue
        name, extras, spec_set, marker = parsed

        # Check environment marker
        if marker and not evaluate_marker(marker):
            continue

        if name in resolved_names:
            continue

        candidates = by_name.get(name, [])
        if not candidates:
            continue

        # Filter candidates matching specifier set
        matching = [c for c in candidates if spec_set.contains(c[0])]
        if not matching:
            # Fallback to newest candidate if no strict match
            matching = candidates

        chosen = matching[0]  # Newest compatible version
        store_path = chosen[2]

        resolved_names.add(name)
        if store_path not in resolved_paths and Path(store_path).exists():
            resolved_paths.append(store_path)

        # Enqueue transitive dependencies
        for dep_spec in read_package_requires(store_path):
            pending.append(dep_spec)

    return resolved_paths

def activate():
    """
    Core activation function: runs at Python startup, scans requirements,
    and prepends compatible store package paths to sys.path.
    """
    # 1. Collect project and environment requirements
    specs = scan_project_requirements()
    env_specs = load_env_bound_packages(sys.executable)
    specs.extend(env_specs)

    if not specs:
        return

    # 2. Load store packages and resolve closure
    store_pkgs = load_store_packages()
    if not store_pkgs:
        return

    resolved_paths = resolve_dependency_closure(specs, store_pkgs)
    if not resolved_paths:
        return

    # 3. Safely insert resolved paths into sys.path
    # Keep sys.path[0] (script dir or current directory) at index 0 if present
    insert_idx = 1 if len(sys.path) > 0 and sys.path[0] in ("", ".", str(Path.cwd())) else 0
    for p in reversed(resolved_paths):
        if p in sys.path:
            sys.path.remove(p)
        sys.path.insert(insert_idx, p)

def write_bootstrap(dest: Path):
    """Writes a lightweight bootstrap stub into target directory or site-packages."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    stub = (
        "# GPDS Bootstrap Stub\n"
        "try:\n"
        "    import gpds.bootstrap as _b\n"
        "    _b.activate()\n"
        "except Exception as _e:\n"
        "    import sys\n"
        "    if os.environ.get('GPDS_DEBUG'):\n"
        "        sys.stderr.write(f'GPDS bootstrap notice: {_e}\\n')\n"
    )
    dest.write_text(stub, encoding="utf-8")
