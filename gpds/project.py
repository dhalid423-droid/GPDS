"""
GPDS Project Manifest (gpds.toml), Lockfile (gpds.lock), and Runtime View Manager.
Handles automatic project root detection, dependency manifest parsing/updating,
deterministic lockfiles, and per-runtime __pycache__ isolation directories.
"""
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import db, paths
from .pep440 import canonicalize_name, parse_requirement

MANIFEST_FILES = ("gpds.toml", "gpds.lock", "requirements.txt", "pyproject.toml")


def find_project_root(start_dir: Optional[Path] = None, max_up: int = 4) -> Optional[Path]:
    """Finds the nearest ancestor directory (up to max_up levels) containing a project manifest."""
    try:
        cur = Path(start_dir or Path.cwd()).resolve()
    except Exception:
        return None
    for _ in range(max_up + 1):
        for fname in MANIFEST_FILES:
            if (cur / fname).is_file():
                return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _parse_toml_fallback(text: str) -> Dict[str, Any]:
    """Minimal TOML parser for gpds.toml on Python 3.10 when tomllib is absent."""
    data: Dict[str, Any] = {}
    section: Optional[str] = None
    for raw in text.splitlines():
        line = re.sub(r"#.*$", "", raw).strip()
        if not line:
            continue
        sec_m = re.match(r"^\[([A-Za-z0-9_.-]+)\]$", line)
        if sec_m:
            section = sec_m.group(1)
            data.setdefault(section, {})
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip().strip('"').strip("'")
            v = v.strip()
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                val: Any = v[1:-1]
            else:
                val = v
            if section:
                data.setdefault(section, {})[k] = val
            else:
                data[k] = val
    return data


def load_gpds_toml(project_root: Path) -> Dict[str, Any]:
    toml_file = Path(project_root) / "gpds.toml"
    if not toml_file.is_file():
        return {}
    text = toml_file.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff")
    try:
        import tomllib
        return tomllib.loads(text)
    except Exception:
        return _parse_toml_fallback(text)


def save_gpds_toml(project_root: Path, data: Dict[str, Any]) -> Path:
    toml_file = Path(project_root) / "gpds.toml"
    lines: List[str] = []
    proj = data.get("project", {})
    lines.append("[project]")
    lines.append(f'name = "{proj.get("name", Path(project_root).name)}"')
    if proj.get("requires-python"):
        lines.append(f'requires-python = "{proj["requires-python"]}"')
    if proj.get("build"):
        lines.append(f'build = "{proj["build"]}"')
    lines.append("")

    deps = data.get("dependencies", {})
    lines.append("[dependencies]")
    for k in sorted(deps.keys()):
        lines.append(f'"{k}" = "{deps[k]}"')
    lines.append("")

    cons = data.get("constraints", {})
    if cons:
        lines.append("[constraints]")
        for k in sorted(cons.keys()):
            lines.append(f'"{k}" = "{cons[k]}"')
        lines.append("")

    tmp = toml_file.with_name(toml_file.name + ".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, toml_file)
    return toml_file


def init_project(project_root: Optional[Path] = None, name: Optional[str] = None, from_requirements: bool = True) -> Path:
    """Initializes gpds.toml in project_root, importing requirements.txt if present."""
    root = Path(project_root or Path.cwd()).resolve()
    toml_file = root / "gpds.toml"
    if toml_file.is_file():
        return toml_file

    deps: Dict[str, str] = {}
    req_file = root / "requirements.txt"
    if from_requirements and req_file.is_file():
        for raw in req_file.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff").splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", "-")):
                continue
            p_name, extras, spec_set, marker = parse_requirement(line)
            if p_name:
                ex = f"[{','.join(extras)}]" if extras else ""
                mk = f"; {marker}" if marker else ""
                deps[f"{p_name}{ex}"] = f"{str(spec_set)}{mk}".strip() or "*"

    data = {
        "project": {
            "name": name or root.name,
            "requires-python": f">={sys.version_info.major}.{sys.version_info.minor}",
            "build": "default",
        },
        "dependencies": deps,
    }
    return save_gpds_toml(root, data)


def toml_dependencies_to_specs(data: Dict[str, Any]) -> Tuple[List[str], List[str], Optional[str]]:
    """Extracts (dependency_specs, constraint_specs, build_preference) from loaded gpds.toml."""
    deps_dict = data.get("dependencies", {}) or {}
    specs: List[str] = []
    if isinstance(deps_dict, dict):
        for pkg, spec in deps_dict.items():
            s = str(spec).strip()
            if not s or s == "*":
                specs.append(str(pkg))
            elif s.startswith(";"):
                specs.append(f"{pkg}{s}")
            else:
                specs.append(f"{pkg}{s}" if s[0] in "=<>!~[" else f"{pkg}=={s}")

    cons_dict = data.get("constraints", {}) or {}
    cons: List[str] = []
    if isinstance(cons_dict, dict):
        for pkg, spec in cons_dict.items():
            s = str(spec).strip()
            if s and s != "*":
                cons.append(f"{pkg}{s}" if s[0] in "=<>!~" else f"{pkg}=={s}")

    build_pref = None
    proj = data.get("project", {}) or {}
    if isinstance(proj, dict) and proj.get("build") and proj.get("build") != "default":
        build_pref = str(proj["build"])
    return specs, cons, build_pref


def update_toml_dependency(project_root: Path, pkg_name: str, version_spec: str) -> None:
    if not (project_root / "gpds.toml").is_file():
        return
    data = load_gpds_toml(project_root)
    deps = data.setdefault("dependencies", {})
    deps[canonicalize_name(pkg_name)] = version_spec
    save_gpds_toml(project_root, data)


def remove_toml_dependency(project_root: Path, pkg_name: str) -> None:
    if not (project_root / "gpds.toml").is_file():
        return
    data = load_gpds_toml(project_root)
    deps = data.get("dependencies", {})
    cname = canonicalize_name(pkg_name)
    removed = False
    for k in list(deps.keys()):
        if canonicalize_name(k.split("[", 1)[0]) == cname:
            del deps[k]
            removed = True
    if removed:
        save_gpds_toml(project_root, data)


def write_lockfile(project_root: Path, selected: Dict[str, Tuple[Any, str, str]]) -> Path:
    """Writes gpds.lock capturing exact resolved versions, builds, and store paths."""
    lock_file = Path(project_root) / "gpds.lock"
    pkgs = {}
    for name in sorted(selected.keys()):
        ver, bld, sp = selected[name]
        row = db.get_package(name, str(ver), bld)
        pkgs[name] = {
            "version": str(ver),
            "build": bld,
            "store_path": sp,
            "hash": row[4] if row else None,
        }
    payload = {
        "lock_version": 1,
        "generated_at": time.time(),
        "python_abi": f"cp{sys.version_info.major}{sys.version_info.minor}",
        "packages": pkgs,
    }
    tmp = lock_file.with_name(lock_file.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, lock_file)
    return lock_file


def load_lockfile(project_root: Path) -> Optional[Dict[str, Any]]:
    lock_file = Path(project_root) / "gpds.lock"
    if not lock_file.is_file():
        return None
    try:
        data = json.loads(lock_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("packages"), dict):
            return data
    except Exception:
        pass
    return None


def runtime_pycache_dir(project_root: Optional[Path] = None, fallback_key: Optional[str] = None) -> Path:
    """Returns a per-project / per-runtime isolated __pycache__ directory."""
    if project_root is not None:
        norm = os.path.normcase(os.path.abspath(str(project_root))) if os.name == "nt" else os.path.abspath(str(project_root))
        key = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    else:
        raw = fallback_key or sys.executable
        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    py_tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    d = paths.runtimes_root() / f"{key}_{py_tag}" / "pycache"
    d.mkdir(parents=True, exist_ok=True)
    return d
