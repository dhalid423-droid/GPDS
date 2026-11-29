"""
Global Package Store Engine.
Handles atomic installation, cross-process locking, content hashing, verification,
garbage collection, and Python ABI/platform-aware package storage.
"""
import contextlib
import csv
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import hashlib
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from . import paths, db
from .pep440 import canonicalize_name, parse_requirement
from .hardware import get_pytorch_index_url, validate_cuda_build_compatibility


def run_cmd(cmd: List[str], cwd: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env)


def _safe_segment(val: str, label: str) -> str:
    """Validates a store path component to prevent path traversal."""
    cleaned = str(val).strip()
    if not cleaned or cleaned in (".", "..") or re.search(r"[/\\:\x00]", cleaned) or ".." in cleaned:
        raise ValueError(f"Unsafe {label} segment rejected: {val!r}")
    return cleaned


def _safe_relpath(rel: str) -> Optional[Path]:
    """Validates a RECORD relative file path to prevent directory escape."""
    norm = rel.strip().replace("\\", "/")
    if not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return None
    parts = [p for p in norm.split("/") if p]
    if any(p == ".." for p in parts):
        return None
    return Path(*parts) if parts else None


@contextlib.contextmanager
def _package_lock(name: str, version: str, build: str, timeout: float = 120.0):
    """Cross-process exclusive lock for atomic store mutations."""
    paths.ensure_dirs()
    key = hashlib.sha256(f"{name}/{version}/{build}".encode("utf-8")).hexdigest()[:16]
    lock_file = paths.cache_root() / f".lock_{key}.lck"
    fh = open(lock_file, "a+b")
    fh.seek(0)
    if lock_file.stat().st_size == 0:
        fh.write(b"\x00")
        fh.flush()

    acquired = False
    deadline = time.monotonic() + timeout
    try:
        while not acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for store lock on {name} {version} [{build}]")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def hash_directory(d: Path) -> str:
    """Computes a deterministic SHA-256 hash of immutable package files (excluding __pycache__ bytecode)."""
    h = hashlib.sha256()
    root = Path(d)
    files = sorted(
        [
            p for p in root.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and p.suffix.lower() not in (".pyc", ".pyo")
        ],
        key=lambda x: str(x.relative_to(root)).replace("\\", "/"),
    )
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
                    norm = os.path.normcase(os.path.abspath(p)) if os.name == "nt" else os.path.abspath(p)
                    if not any((os.path.normcase(os.path.abspath(x["path"])) if os.name == "nt" else os.path.abspath(x["path"])) == norm for x in res):
                        res.append({"path": p, "version": ver, "uv": True})
    except Exception:
        pass

    curr = sys.executable
    curr_norm = os.path.normcase(os.path.abspath(curr)) if os.name == "nt" else os.path.abspath(curr)
    if curr and not any((os.path.normcase(os.path.abspath(x["path"])) if os.name == "nt" else os.path.abspath(x["path"])) == curr_norm for x in res):
        res.insert(0, {"path": curr, "version": sys.version.split()[0], "uv": False})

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
            if not line.strip():
                break  # End of RFC 822 metadata headers
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version:"):
                version = line.split(":", 1)[1].strip()
            elif line.startswith("Requires-Python:"):
                py_req = line.split(":", 1)[1].strip()
    if not name or not version:
        stem = dist_dir.name[:-len(".dist-info")] if dist_dir.name.endswith(".dist-info") else dist_dir.name
        if "-" in stem:
            parts = stem.rsplit("-", 1)
            name = name or parts[0]
            version = version or parts[1]
    return name or "unknown", version or "unknown", py_req


def _dist_has_native_binaries(dist_dir: Path, rel_paths: List[str]) -> bool:
    """Checks whether this specific distribution has compiled binaries or ABI-specific wheel tags."""
    for rel in rel_paths:
        if os.path.splitext(rel)[1].lower() in (".pyd", ".so", ".dylib", ".dll"):
            return True
    wheel_file = dist_dir / "WHEEL"
    if wheel_file.exists():
        txt = wheel_file.read_text(encoding="utf-8", errors="ignore")
        for line in txt.splitlines():
            if line.startswith("Tag:"):
                tag = line.split(":", 1)[1].strip().lower()
                parts = tag.split("-")
                # Pure python tags look like py3-none-any; abi3 can share across Python >= minor
                if len(parts) >= 3 and parts[1].startswith("cp"):
                    return True
    return False


def has_native_binaries(d: Path) -> bool:
    """Checks whether a directory contains compiled native extensions (.pyd, .so, .dylib, .dll)."""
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


def _read_record_files(dist: Path, staging: Path) -> List[str]:
    files_to_move: List[str] = []
    record_file = dist / "RECORD"
    if record_file.exists():
        text = record_file.read_text(encoding="utf-8", errors="ignore")
        for row in csv.reader(text.splitlines()):
            if row and row[0].strip():
                files_to_move.append(row[0].strip())
    for p in dist.rglob("*"):
        if p.is_file():
            rel_f = str(p.relative_to(staging)).replace("\\", "/")
            if rel_f not in files_to_move:
                files_to_move.append(rel_f)
    return files_to_move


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
    and returns metadata for the primary requested package (with installed_all list).
    """
    if not spec or not spec.strip():
        raise ValueError("Empty package specification.")

    paths.ensure_dirs()
    if python is None:
        ints = detect_interpreters()
        if not ints:
            raise RuntimeError("No Python interpreter found on system.")
        python = ints[0]["path"]

    req_name, _, _, _ = parse_requirement(spec)
    _safe_segment(build, "build")

    if build != "default":
        ok, msg = validate_cuda_build_compatibility(build)
        if not ok:
            raise ValueError(f"Build '{build}' incompatible: {msg}")

    idx_url = extra_index_url
    if not idx_url and ("torch" in (req_name or spec.lower()) or build.lower().startswith("cu")):
        idx_url = get_pytorch_index_url(build)

    staging = paths.cache_root() / f"install_{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)

    uv_exe = shutil.which("uv")
    sub_env = dict(os.environ)
    sub_env["GPDS_BYPASS_HOOK"] = "1"

    try:
        if uv_exe:
            cmd = [uv_exe, "pip", "install", "--target", str(staging), "--python", python]
        else:
            cmd = [python, "-m", "pip", "install", "--target", str(staging), "--no-user", "--disable-pip-version-check"]
        if idx_url:
            cmd += ["--extra-index-url", idx_url]
        if no_deps:
            cmd += ["--no-deps"]
        cmd.append(spec)

        r = run_cmd(cmd, env=sub_env)
        if r.returncode != 0:
            raise RuntimeError(f"Package installation failed: {r.stderr.strip() or r.stdout.strip()}")

        abi_tag = get_python_abi_tag(python)
        results = []
        dists = [p for p in staging.iterdir() if p.is_dir() and p.name.endswith(".dist-info")]
        if not dists:
            raise RuntimeError(f"No package distributions were staged for '{spec}'.")

        staging_resolved = staging.resolve()

        for dist in dists:
            raw_name, version, py_req = _read_metadata(dist)
            norm_name = _safe_segment(canonicalize_name(raw_name), "package name")
            safe_ver = _safe_segment(version, "package version")
            files_to_move = _read_record_files(dist, staging)

            effective_build = build
            if build == "default" and _dist_has_native_binaries(dist, files_to_move):
                effective_build = abi_tag
            _safe_segment(effective_build, "build tag")

            store_root = paths.store_root()
            final_dir = store_root / norm_name / safe_ver / effective_build
            if not final_dir.is_relative_to(store_root):
                raise ValueError(f"Resolved path escapes store root: {final_dir}")

            with _package_lock(norm_name, safe_ver, effective_build):
                existing = db.get_package(norm_name, safe_ver, effective_build)
                if final_dir.exists() and any(final_dir.glob("*.dist-info")) and existing:
                    results.append({
                        "id": existing[0],
                        "name": norm_name,
                        "version": safe_ver,
                        "build": effective_build,
                        "store_path": str(final_dir),
                        "hash": existing[4],
                        "python_requires": py_req,
                    })
                    continue

                final_dir.parent.mkdir(parents=True, exist_ok=True)
                temp_dest = final_dir.parent / f".tmp_{uuid.uuid4().hex}"
                temp_dest.mkdir(parents=True, exist_ok=True)
                temp_resolved = temp_dest.resolve()

                try:
                    moved = set()
                    for rel in files_to_move:
                        safe_rel = _safe_relpath(rel)
                        if safe_rel is None:
                            continue
                        rel_key = safe_rel.as_posix()
                        if rel_key in moved:
                            continue
                        src = staging / safe_rel
                        dst = temp_dest / safe_rel
                        if not src.resolve().is_relative_to(staging_resolved) or not dst.resolve().is_relative_to(temp_resolved):
                            raise ValueError(f"Unsafe path traversal blocked in package archive: {rel}")
                        if src.exists() and src.is_file():
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(src), str(dst))
                        moved.add(rel_key)

                    # Direct-URL metadata refers to the transient build/staging location.
                    # Once a package lives in the Global Store, pip freeze should report
                    # its version (name==version), not a dead file:/// wheel path.
                    for dist_info in temp_dest.glob("*.dist-info"):
                        direct_url = dist_info / "direct_url.json"
                        if direct_url.is_file():
                            direct_url.unlink(missing_ok=True)

                    pkg_hash = hash_directory(temp_dest)

                    if final_dir.exists():
                        trash = final_dir.parent / f".trash_{uuid.uuid4().hex}"
                        try:
                            final_dir.rename(trash)
                            shutil.rmtree(trash, ignore_errors=True)
                        except OSError as exc:
                            raise RuntimeError(f"Target package directory is currently in use: {final_dir} ({exc})")

                    try:
                        temp_dest.rename(final_dir)
                    except OSError:
                        shutil.move(str(temp_dest), str(final_dir))

                    rec = {
                        "id": str(uuid.uuid4()),
                        "name": norm_name,
                        "version": safe_ver,
                        "build": effective_build,
                        "store_path": str(final_dir),
                        "hash": pkg_hash,
                        "python_requires": py_req,
                    }
                    db.upsert_package(rec)
                    results.append(rec)
                except Exception:
                    shutil.rmtree(temp_dest, ignore_errors=True)
                    raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    primary = None
    if req_name:
        for r in results:
            if r["name"] == req_name:
                primary = dict(r)
                break
    if not primary and results:
        primary = dict(results[0])

    if primary:
        primary["installed_all"] = results
        return primary

    raise RuntimeError(f"Failed to install '{spec}' into Global Store.")


def verify_store() -> List[Tuple[str, str, str, str]]:
    """Verifies all stored packages against their recorded SHA-256 hashes."""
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


def cleanup_incomplete() -> int:
    """Removes stale .tmp_* / .trash_* directories in store and stale staging dirs in cache."""
    cleaned = 0
    store_root = paths.store_root()
    if store_root.exists():
        for p in list(store_root.rglob(".tmp_*")) + list(store_root.rglob(".trash_*")):
            if p.is_dir():
                try:
                    shutil.rmtree(p, ignore_errors=True)
                    if not p.exists():
                        cleaned += 1
                except Exception:
                    pass
    cache_root = paths.cache_root()
    if cache_root.exists():
        for p in cache_root.glob("install_*"):
            if p.is_dir():
                try:
                    shutil.rmtree(p, ignore_errors=True)
                    if not p.exists():
                        cleaned += 1
                except Exception:
                    pass
    return cleaned


def prune_unreferenced(dry_run: bool = False) -> List[Tuple[str, str, str, int]]:
    """
    Safely deletes packages with 0 references across all environments.
    Locks each package, re-checks reference count inside the lock, and uses
    atomic rename before deletion so actively-loaded native binaries cannot be half-deleted.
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

        if dry_run:
            pruned.append((name, version, build, size))
            continue

        try:
            with _package_lock(name, version, build, timeout=5.0):
                if db.reference_count(name, version, build) > 0:
                    continue
                if p.exists():
                    trash = p.parent / f".trash_{uuid.uuid4().hex}"
                    try:
                        p.rename(trash)
                    except OSError:
                        # Active process holds locked binary/file handle; skip unsafe deletion
                        continue
                    shutil.rmtree(trash, ignore_errors=True)
                    try:
                        if p.parent.exists() and not any(p.parent.iterdir()):
                            p.parent.rmdir()
                    except Exception:
                        pass
                db.delete_package(name, version, build)
                pruned.append((name, version, build, size))
        except TimeoutError:
            continue
    return pruned
