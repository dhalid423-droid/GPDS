import subprocess, shutil, os, uuid, hashlib
from pathlib import Path
from . import paths, db

def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)

def detect_interpreters():
    res = []
    # uv python list
    r = run(["uv", "python", "list"])
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            parts = line.split()
            if not parts: continue
            p = parts[-1]
            if p.lower().endswith(("python.exe", "python", "python3")):
                ver = parts[0] if len(parts)>1 else ""
                if not any(x["path"]==p for x in res):
                    res.append({"path": p, "version": ver, "uv": True})
    # fallback
    for cmd in (["python"], ["python3"]):
        r = run(cmd + ["--version"])
        if r.returncode == 0:
            v = (r.stdout or r.stderr).strip()
            if not any(x["path"]==cmd[0] for x in res):
                res.append({"path": cmd[0], "version": v, "uv": False})
    return res

import hashlib as _hashlib

def _normalize(name):
    return name.lower().replace("-", "_").replace(".", "_")

def hash_dir(d):
    h = _hashlib.sha256()
    root = Path(d)
    files = sorted([p for p in root.rglob("*") if p.is_file()], key=lambda x: str(x.relative_to(root)))
    for p in files:
        rel = str(p.relative_to(root)).replace("\\", "/")
        h.update(rel.encode("utf-8"))
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    return h.hexdigest()

def _find_dist_version(d):
    for p in d.iterdir():
        if p.is_dir() and p.name.endswith(".dist-info"):
            stem = p.name[:-len(".dist-info")]
            # name-version
            # split from right once on '-'
            if "-" in stem:
                ver = stem.rsplit("-", 1)[-1]
                return ver
    return None

def _read_metadata(dist_dir):
    name = None
    version = None
    meta = dist_dir / "METADATA"
    if meta.exists():
        for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version:"):
                version = line.split(":", 1)[1].strip()
            if name and version:
                break
    if not name:
        # fallback from dir name: name-version.dist-info
        stem = dist_dir.name[:-len(".dist-info")] if dist_dir.name.endswith(".dist-info") else dist_dir.name
        if "-" in stem:
            name = stem.rsplit("-", 1)[0]
    if not version:
        stem = dist_dir.name[:-len(".dist-info")] if dist_dir.name.endswith(".dist-info") else dist_dir.name
        if "-" in stem:
            version = stem.rsplit("-", 1)[1]
    return name or "unknown", version or "unknown"

def install(spec, python=None, build="default"):
    paths.ensure_dirs()
    if python is None:
        ints = detect_interpreters()
        if not ints:
            raise RuntimeError("No Python interpreter found")
        python = ints[0]["path"]
    staging = paths.cache_root() / f"install_{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)
    r = run(["uv", "pip", "install", "--target", str(staging), "--python", python, spec])
    if r.returncode != 0:
        shutil.rmtree(staging, ignore_errors=True)
        raise RuntimeError(f"uv install failed: {r.stderr}")

    results = []
    dists = [p for p in staging.iterdir() if p.is_dir() and p.name.endswith(".dist-info")]
    for dist in dists:
        name, version = _read_metadata(dist)
        norm = _normalize(name)
        final_dir = paths.store_root() / norm / version / build
        if not final_dir.exists():
            final_dir.mkdir(parents=True, exist_ok=True)
            # move files listed in RECORD
            record = dist / "RECORD"
            files = []
            if record.exists():
                for line in record.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line.strip():
                        continue
                    rel = line.split(",", 1)[0].strip()
                    if rel:
                        files.append(rel)
            # ensure dist-info dir itself included (RECORD usually includes)
            if not any(f.startswith(dist.name) for f in files):
                # add dist-info files
                for p in dist.rglob("*"):
                    if p.is_file():
                        files.append(str(p.relative_to(staging)).replace("\\", "/"))
            moved = set()
            for rel in files:
                rel = rel.replace("\\", "/")
                if rel in moved:
                    continue
                src = staging / rel
                dst = final_dir / rel
                if src.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        if src.is_dir():
                            if not dst.exists():
                                shutil.move(str(src), str(dst))
                        else:
                            shutil.move(str(src), str(dst))
                    except Exception:
                        pass
                moved.add(rel)
        # record
        pkg_hash = hash_dir(final_dir)
        rec = {
            "id": str(uuid.uuid4()),
            "name": name,
            "version": version,
            "build": build,
            "store_path": str(final_dir),
            "hash": pkg_hash,
            "python_requires": None,
        }
        existing = db.get_package(name, version, build)
        if existing:
            results.append({"name": existing[0], "version": existing[1], "build": existing[2], "store_path": existing[3]})
        else:
            db.upsert_package(rec)
            results.append(rec)

    # cleanup staging
    shutil.rmtree(staging, ignore_errors=True)
    # return first/top-level? Return list; CLI expects dict. Keep backward compat: return first result.
    return results[0] if results else {"name": "unknown", "version": "unknown", "build": build, "store_path": str(paths.store_root())}

def list_store():
    return db.list_packages()

def store_size():
    total = 0
    root = paths.store_root()
    if root.exists():
        for p in root.rglob("*"):
            if p.is_file():
                total += p.stat().st_size
    return total

def verify():
    rows = db.list_packages()
    bad = []
    for r in rows:
        name, version, build, store_path, stored_hash, _, _ = r
        if not Path(store_path).exists():
            bad.append((name, version, "missing dir"))
            continue
        actual = hash_dir(Path(store_path))
        if stored_hash and stored_hash != actual:
            bad.append((name, version, "hash mismatch"))
    return bad