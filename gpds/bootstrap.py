import os, sys, json
from pathlib import Path

def _home():
    env = os.environ.get("GPDS_HOME")
    if env:
        return Path(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", str(Path.home()))
    else:
        base = str(Path.home())
    return Path(base) / "GPDS"

def _parse_requirements_text(text):
    reqs = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        reqs.append(line)
    return reqs

def _scan_requirements():
    reqs = []
    cwd = Path.cwd()
    candidates = [cwd / "requirements.txt", cwd / "pyproject.toml"]
    p = cwd
    for _ in range(4):
        for name in ("requirements.txt", "pyproject.toml"):
            fp = p / name
            if fp.exists() and fp not in candidates:
                candidates.append(fp)
        p = p.parent
    for fp in candidates:
        if not fp.exists():
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if fp.name == "requirements.txt":
            reqs += _parse_requirements_text(text)
        else:
            if "dependencies" in text:
                idx = text.find("dependencies")
                rest = text[idx:]
                if "[" in rest:
                    b = rest.find("[")
                    e = rest.find("]", b)
                    if e != -1:
                        arr = rest[b+1:e]
                        for item in arr.split(","):
                            item = item.strip().strip('"').strip("'").strip()
                            if item:
                                reqs.append(item)
    return reqs

def _name(spec):
    return spec.split("==")[0].split(">=")[0].split("<=")[0].split(">")[0].split("<")[0].split("!")[0].split("[")[0].split(";")[0].strip()

def _version_of(spec):
    for op in ("==", ">=", "<=", ">", "<", "!="):
        if op in spec:
            parts = spec.split(op, 1)
            if len(parts) == 2:
                return op, parts[1].strip()
    return None, None

def _load_packages():
    import sqlite3
    db = _home() / "metadata" / "gpds.db"
    if not db.exists():
        return []
    try:
        conn = sqlite3.connect(str(db))
        rows = conn.execute("SELECT name,version,build,store_path FROM packages").fetchall()
        conn.close()
        return rows
    except Exception:
        return []

def _satisfies(pkg_version, op, want):
    if op is None or want is None:
        return True
    if op == "==":
        return pkg_version == want
    if op == ">=":
        return pkg_version >= want
    if op == ">":
        return pkg_version > want
    if op == "<=":
        return pkg_version <= want
    if op == "<":
        return pkg_version < want
    if op == "!=":
        return pkg_version != want
    return True

def _requires_of(store_path):
    # read METADATA Requires-Dist
    meta = Path(store_path) / "METADATA" if (Path(store_path)/"METADATA").exists() else None
    # METADATA is inside package dir? In our store, package files are at store_path/<package>/... and METADATA at store_path/<name>-version.dist-info/METADATA
    # find dist-info
    reqs = []
    sp = Path(store_path)
    for dist in sp.glob("*.dist-info"):
        m = dist / "METADATA"
        if m.exists():
            for line in m.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("Requires-Dist:"):
                    req = line.split(":",1)[1].strip()
                    # strip environment markers
                    if ";" in req:
                        req = req.split(";")[0].strip()
                    reqs.append(req)
    return reqs

def _resolve_closure(initial_specs, store_pkgs, added_paths):
    by_name = {}
    for (name, version, build, store_path) in store_pkgs:
        by_name.setdefault(name.lower(), []).append((version, build, store_path))

    # queue of (spec or name)
    from collections import deque
    # We'll process package names with optional version constraints
    # Start with initial
    pending = deque()
    for spec in initial_specs:
        pending.append(spec)

    visited = set()
    while pending:
        item = pending.popleft()
        if isinstance(item, str):
            name = _name(item)
            op, want = _version_of(item)
        else:
            name, op, want = item
        key = name.lower()
        if key in visited:
            continue
        visited.add(key)
        cands = by_name.get(key, [])
        sat = [c for c in cands if _satisfies(c[0], op, want)] if want else cands
        if not sat:
            sat = cands
        if not sat:
            continue
        sat.sort(key=lambda c: c[0])
        chosen = sat[-1]
        sp = chosen[2]
        if sp not in added_paths and Path(sp).exists():
            sys.path.insert(0, sp)
            added_paths.add(sp)
        # add dependencies
        for req in _requires_of(sp):
            # req may include version spec
            dep_name = _name(req)
            dep_op, dep_want = _version_of(req)
            pending.append((dep_name, dep_op, dep_want))

def activate():
    import uuid
    home = _home()
    store_pkgs = _load_packages()
    reqs = _scan_requirements()
    # environment-level selected packages
    try:
        import sqlite3
        dbp = home / "metadata" / "gpds.db"
        if dbp.exists():
            conn = sqlite3.connect(str(dbp))
            env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, sys.executable))
            rows = conn.execute("SELECT package,version FROM env_packages WHERE env_id=?", (env_id,)).fetchall()
            conn.close()
            for name, version in rows:
                reqs.append(f"{name}=={version}")
    except Exception:
        pass
    added = set()
    _resolve_closure(reqs, store_pkgs, added)

try:
    activate()
except Exception as e:
    sys.stderr.write("GPDS bootstrap error: %s\n" % e)

# Standalone version embedded for sitecustomize in envs
_STANDALONE = r'''
import os, sys, json
from pathlib import Path

def _home():
    env = os.environ.get("GPDS_HOME")
    if env:
        return Path(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", str(Path.home()))
    else:
        base = str(Path.home())
    return Path(base) / "GPDS"

def _parse_requirements_text(text):
    reqs = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        reqs.append(line)
    return reqs

def _scan_requirements():
    reqs = []
    cwd = Path.cwd()
    candidates = [cwd / "requirements.txt", cwd / "pyproject.toml"]
    p = cwd
    for _ in range(4):
        for name in ("requirements.txt", "pyproject.toml"):
            fp = p / name
            if fp.exists() and fp not in candidates:
                candidates.append(fp)
        p = p.parent
    for fp in candidates:
        if not fp.exists():
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if fp.name == "requirements.txt":
            reqs += _parse_requirements_text(text)
        else:
            if "dependencies" in text:
                idx = text.find("dependencies")
                rest = text[idx:]
                if "[" in rest:
                    b = rest.find("[")
                    e = rest.find("]", b)
                    if e != -1:
                        arr = rest[b+1:e]
                        for item in arr.split(","):
                            item = item.strip().strip('"').strip("'").strip()
                            if item:
                                reqs.append(item)
    return reqs

def _name(spec):
    return spec.split("==")[0].split(">=")[0].split("<=")[0].split(">")[0].split("<")[0].split("!")[0].split("[")[0].split(";")[0].strip()

def _version_of(spec):
    for op in ("==", ">=", "<=", ">", "<", "!="):
        if op in spec:
            parts = spec.split(op, 1)
            if len(parts) == 2:
                return op, parts[1].strip()
    return None, None

def _load_packages():
    import sqlite3
    db = _home() / "metadata" / "gpds.db"
    if not db.exists():
        return []
    try:
        conn = sqlite3.connect(str(db))
        rows = conn.execute("SELECT name,version,build,store_path FROM packages").fetchall()
        conn.close()
        return rows
    except Exception:
        return []

def _satisfies(pkg_version, op, want):
    if op is None or want is None:
        return True
    if op == "==":
        return pkg_version == want
    if op == ">=":
        return pkg_version >= want
    if op == ">":
        return pkg_version > want
    if op == "<=":
        return pkg_version <= want
    if op == "<":
        return pkg_version < want
    if op == "!=":
        return pkg_version != want
    return True

def _requires_of(store_path):
    reqs = []
    sp = Path(store_path)
    for dist in sp.glob("*.dist-info"):
        m = dist / "METADATA"
        if m.exists():
            for line in m.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("Requires-Dist:"):
                    req = line.split(":",1)[1].strip()
                    if ";" in req:
                        req = req.split(";")[0].strip()
                    reqs.append(req)
    return reqs

def _resolve_closure(initial_specs, store_pkgs, added_paths):
    by_name = {}
    for (name, version, build, store_path) in store_pkgs:
        by_name.setdefault(name.lower(), []).append((version, build, store_path))
    from collections import deque
    pending = deque(initial_specs)
    visited = set()
    while pending:
        item = pending.popleft()
        if isinstance(item, tuple):
            name, op, want = item
        else:
            name = _name(item)
            op, want = _version_of(item)
        key = name.lower()
        if key in visited:
            continue
        visited.add(key)
        cands = by_name.get(key, [])
        sat = [c for c in cands if _satisfies(c[0], op, want)] if want else cands
        if not sat:
            sat = cands
        if not sat:
            continue
        sat.sort(key=lambda c: c[0])
        chosen = sat[-1]
        sp = chosen[2]
        if sp not in added_paths and Path(sp).exists():
            sys.path.insert(0, sp)
            added_paths.add(sp)
        for req in _requires_of(sp):
            dep_name = _name(req)
            dep_op, dep_want = _version_of(req)
            pending.append((dep_name, dep_op, dep_want))

def activate():
    import uuid
    store_pkgs = _load_packages()
    reqs = _scan_requirements()
    try:
        import sqlite3
        dbp = _home() / "metadata" / "gpds.db"
        if dbp.exists():
            conn = sqlite3.connect(str(dbp))
            env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, sys.executable))
            rows = conn.execute("SELECT package,version FROM env_packages WHERE env_id=?", (env_id,)).fetchall()
            conn.close()
            for name, version in rows:
                reqs.append("%s==%s" % (name, version))
    except Exception:
        pass
    added = set()
    _resolve_closure(reqs, store_pkgs, added)

try:
    activate()
except Exception as e:
    sys.stderr.write("GPDS bootstrap error: %s\n" % e)
'''

def write_bootstrap(dest):
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    Path(dest).write_text(_STANDALONE, encoding="utf-8")