"""
Global Package Store Engine.
Handles atomic installation, content hashing, verification, garbage collection,
and Python ABI/platform-aware package storage.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from . import paths, db
from .pep440 import canonicalize_name, parse_requirement
from .hardware import get_pytorch_index_url, validate_cuda_build_compatibility

def run_cmd(cmd: List[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)

def hash_directory(d: Path) -> str:
    """Computes a deterministic SHA-256 hash of all files in a directory."""
    h = hashlib.sha256()
    root = Path(d)
    files = sorted([p for p in root.rglob("*") if p.is_file()], key=lambda x: str(x.relative_to(root)).replace("\\", "/"))
    for p in files:
        rel = str(p.relative_to(root)).replace("\\", "/")
        h.update(rel.encode("utf-8"))
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    return h.hexdigest()

def detect_interpreters() -> List[Dict[str, Any]]:
    """Discovers available Python interpreters on the host."""
    res = []
    # 1. uv python list
    try:
        r = run_cmd(["uv", "python", "list"])
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = line.split()
                if not parts:
                    continue
                p = parts[-1]
                if p.lower().endswith(("python.exe", "python", "python3")) and os.path.isfile(p):
                    ver = parts[0] if len(parts) > 1 else ""
                    if not any(x["path"] == p for x in res):
                        res.append({"path": p, "version": ver, "uv": True})
    except Exception:
        pass

    # 2. current sys.executable
    curr = sys.executable
    if curr and not any(x["path"].lower() == curr.lower() for x in res):
        res.insert(0, {"path": curr, "version": sys.version.split()[0], "uv": False})

    # 3. standard system commands
    for cmd in (["python"], ["python3"]):
        try:
            r = run_cmd(cmd + ["-c", "import sys; print(sys.executable, sys.version.split()[0])"])
            if r.returncode == 0:
                p, v = r.stdout.strip().split(None, 1)
                if not any(x["path"].lower() == p.lower() for x in res):
                    res.append({"path": p, "version": v, "uv": False})
        except Exception:
            pass

    return res

def _read_metadata(dist_dir: Path) -> Tuple[str, str, Optional[str]]:
    """Reads package Name, Version, and Requires-Python from .dist-info/METADATA."""
    name = None
    version = None
    py_req = None
    meta = dist_dir / "METADATA"
    if meta.exists():
        for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version:"):
                version = line.split(":", 1)[1].strip()
            elif line.startswith("Requires-Python:"):
                py_req = line.split(":", 1)[1].strip()
            if name and version and py_req:
                break
    if not name or not version:
        stem = dist_dir.name[:-len(".dist-info")] if dist_dir.name.endswith(".dist-info") else dist_dir.name
        if "-" in stem:
            parts = stem.rsplit("-", 1)
            name = name or parts[0]
            version = version or parts[1]
    return name or "unknown", version or "unknown", py_req

def has_native_binaries(d: Path) -> bool:
    """Checks whether a package contains compiled native extensions (.pyd, .so, .dll)."""
    for p in d.rglob("*"):
        if p.is_file() and p.suffix.lower() in (".pyd", ".so", ".dylib", ".dll"):
            return True
    return False

def get_python_abi_tag(python_exe: str) -> str:
    """Returns the Python ABI tag (e.g. cp314, cp312) for native extensions."""
    try:
        r = run_cmd([python_exe, "-c", "import sys; print(f'cp{sys.version_info.major}{sys.version_info.minor}')"])
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return f"cp{sys.version_info.major}{sys.version_info.minor}"

def install(
    spec: str,
    python: Optional[str] = None,
    build: str = "default",
    extra_index_url: Optional[str] = None,
    no_deps: bool = False,
) -> Dict[str, Any]:
    """
    Installs a package specification into the Global Store atomically.
    Supports PyTorch CUDA/CPU builds, binary extension ABI partitioning,
    and returns metadata for the primary requested package.
    """
    paths.ensure_dirs()
    if python is None:
        ints = detect_interpreters()
        if not ints:
            raise RuntimeError("No Python interpreter found on system.")
        python = ints[0]["path"]

    # Target package name for matching primary return
    req_name, _, _, _ = parse_requirement(spec)

    # CUDA build compatibility validation
    if build != "default":
        ok, msg = validate_cuda_build_compatibility(build)
        if not ok:
            raise ValueError(f"Build '{build}' incompatible: {msg}")

    # Index resolution (e.g. for PyTorch)
    idx_url = extra_index_url
    if not idx_url and ("torch" in spec.lower() or build.lower().startswith("cu")):
        idx_url = get_pytorch_index_url(build)

    staging = paths.cache_root() / f"install_{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)

    cmd = ["uv", "pip", "install", "--target", str(staging), "--python", python]
    if idx_url:
        cmd += ["--extra-index-url", idx_url]
    if no_deps:
        cmd += ["--no-deps"]
    cmd.append(spec)

    r = run_cmd(cmd)
    if r.returncode != 0:
        shutil.rmtree(staging, ignore_errors=True)
        raise RuntimeError(f"Package installation failed: {r.stderr.strip() or r.stdout.strip()}")

    abi_tag = get_python_abi_tag(python)
    results = []
    dists = [p for p in staging.iterdir() if p.is_dir() and p.name.endswith(".dist-info")]

    for dist in dists:
        raw_name, version, py_req = _read_metadata(dist)
        norm_name = canonicalize_name(raw_name)

        # Distinguish native vs pure python builds
        # If the dist contains native binaries, tag build with python ABI unless build is already custom
        is_native = has_native_binaries(staging)
        effective_build = build
        if is_native and build == "default":
            effective_build = abi_tag

        final_dir = paths.store_root() / norm_name / version / effective_build
        
        # Check if already installed and valid
        existing = db.get_package(norm_name, version, effective_build)
        if final_dir.exists() and existing:
            results.append({
                "id": existing[0],
                "name": norm_name,
                "version": version,
                "build": effective_build,
                "store_path": str(final_dir),
                "hash": existing[4],
                "python_requires": py_req,
            })
            continue

        # Atomic installation via temporary directory
        temp_dest = final_dir.parent / f".tmp_{uuid.uuid4().hex}"
        temp_dest.mkdir(parents=True, exist_ok=True)

        record_file = dist / "RECORD"
        files_to_move = []
        if record_file.exists():
            for line in record_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line:
                    rel = line.split(",", 1)[0].strip()
                    if rel:
                        files_to_move.append(rel)

        # Ensure dist-info directory files are included
        for p in dist.rglob("*"):
            if p.is_file():
                rel_f = str(p.relative_to(staging)).replace("\\", "/")
                if rel_f not in files_to_move:
                    files_to_move.append(rel_f)

        moved = set()
        for rel in files_to_move:
            rel = rel.replace("\\", "/")
            if rel in moved:
                continue
            src = staging / rel
            dst = temp_dest / rel
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.move(str(src), str(dst))
                except Exception:
                    pass
            moved.add(rel)

        # Calculate SHA-256 hash of installed directory
        pkg_hash = hash_directory(temp_dest)

        # Atomically rename temp_dest to final_dir
        if final_dir.exists():
            shutil.rmtree(final_dir, ignore_errors=True)
        try:
            temp_dest.rename(final_dir)
        except Exception:
            # Fallback for Windows cross-volume or lock
            if final_dir.exists():
                shutil.rmtree(final_dir, ignore_errors=True)
            shutil.move(str(temp_dest), str(final_dir))

        rec = {
            "id": str(uuid.uuid4()),
            "name": norm_name,
            "version": version,
            "build": effective_build,
            "store_path": str(final_dir),
            "hash": pkg_hash,
            "python_requires": py_req,
        }
        db.upsert_package(rec)
        results.append(rec)

    # Clean up staging cache
    shutil.rmtree(staging, ignore_errors=True)

    # Find the primary requested package among results
    primary = None
    if req_name:
        for r in results:
            if r["name"] == req_name:
                primary = r
                break
    if not primary and results:
        primary = results[0]

    return primary or {
        "name": req_name or "unknown",
        "version": "unknown",
        "build": build,
        "store_path": str(paths.store_root()),
    }

def verify_store() -> List[Tuple[str, str, str, str]]:
    """
    Verifies all stored packages against their recorded SHA-256 hashes.
    Returns list of (name, version, build, issue_description).
    """
    rows = db.list_packages()
    issues = []
    for r in rows:
        name, version, build, store_path, stored_hash, _, _ = r
        p = Path(store_path)
        if not p.exists():
            issues.append((name, version, build, "Directory missing from disk"))
            continue
        try:
            actual = hash_directory(p)
            if stored_hash and stored_hash != actual:
                issues.append((name, version, build, f"Hash mismatch (stored: {stored_hash[:10]}..., actual: {actual[:10]}...)"))
        except Exception as e:
            issues.append((name, version, build, f"Error hashing: {e}"))
    return issues

def store_size_bytes() -> int:
    """Calculates total size of all packages in global store."""
    total = 0
    root = paths.store_root()
    if root.exists():
        for p in root.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except Exception:
                    pass
    return total

def prune_unreferenced(dry_run: bool = False) -> List[Tuple[str, str, str, int]]:
    """
    Finds and safely deletes packages from global store that have 0 references across all environments.
    Returns list of (name, version, build, freed_bytes).
    """
    unreferenced = db.get_unreferenced_packages()
    pruned = []
    for name, version, build, store_path in unreferenced:
        p = Path(store_path)
        size = 0
        if p.exists():
            for f in p.rglob("*"):
                if f.is_file():
                    try:
                        size += f.stat().st_size
                    except Exception:
                        pass
            if not dry_run:
                shutil.rmtree(p, ignore_errors=True)
                # Remove parent directory if empty
                try:
                    parent = p.parent
                    if not any(parent.iterdir()):
                        parent.rmdir()
                except Exception:
                    pass
        if not dry_run:
            db.delete_package(name, version, build)
        pruned.append((name, version, build, size))
    return pruned
