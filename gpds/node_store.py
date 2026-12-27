"""
GPDS Node.js dependency store.

Mirror of the Python Global Store for npm packages: tarballs are
downloaded once (resumably, via gpds.resume) into an immutable,
integrity-verified store under ``<GPDS_HOME>/store/node`` and project
``node_modules`` trees are materialized from it, so the same package
version is never downloaded or copied per project.

Materialization modes:
- Flat lock trees (the common case): directory junctions (Windows
  ``mklink /J``, POSIX symlinks) from ``node_modules/<pkg>`` into the
  store entry — one physical copy shared by every project.
- Nested lock trees (conflicting versions): real directories whose
  files are hardlinked from the store (copy fallback across volumes),
  so nested ``node_modules`` resolution keeps working.

Lifecycle scripts (preinstall/install/postinstall) are NOT executed by
GPDS; run ``npm rebuild`` manually for packages that need native builds.
"""
import base64
import hashlib
import json
import os
import platform
import posixpath
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import db, paths
from . import resume as _resume

MARKER_NAME = ".gpds-node.json"
_INTEGRITY_FILE = ".gpds-integrity"


def node_store_root() -> Path:
    return paths.store_root() / "node"


def node_cache_dir() -> Path:
    p = paths.cache_root() / "node"
    p.mkdir(parents=True, exist_ok=True)
    return p


def npm_cache_dir() -> Path:
    p = node_cache_dir() / "_npm"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _norm_path(p: Path) -> str:
    return os.path.normcase(os.path.abspath(str(p))) if os.name == "nt" else os.path.abspath(str(p))


def find_real_npm() -> Optional[str]:
    """Finds the real npm executable on PATH, skipping GPDS shims to avoid recursion."""
    shims_norm = _norm_path(paths.shims_root())
    path_env = os.environ.get("PATH", "")
    candidates: List[str] = []
    if os.name == "nt":
        names = ("npm.cmd", "npm.exe", "npm.bat", "npm")
    else:
        names = ("npm",)
    for raw_dir in path_env.split(os.pathsep):
        d = raw_dir.strip().strip('"')
        if not d:
            continue
        try:
            if _norm_path(Path(d)) == shims_norm:
                continue
        except OSError:
            continue
        for name in names:
            cand = Path(d) / name
            if cand.is_file():
                candidates.append(str(cand))
    if candidates:
        return candidates[0]
    found = shutil.which("npm")
    if found and not _norm_path(Path(found)).startswith(shims_norm + os.sep):
        return found
    return None


def _npm_argv(npm_exe: str, args: List[str]) -> List[str]:
    if os.name == "nt" and npm_exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", npm_exe, *args]
    if os.name == "nt" and npm_exe.lower().endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", npm_exe, *args]
    return [npm_exe, *args]


def _npm_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ)
    env["GPDS_BYPASS_NPM_HOOK"] = "1"
    env["npm_config_cache"] = str(npm_cache_dir())
    if extra:
        env.update(extra)
    return env


def run_real_npm(args: List[str], cwd: Optional[Path] = None, capture: bool = False) -> subprocess.CompletedProcess:
    npm_exe = find_real_npm()
    if not npm_exe:
        raise RuntimeError("npm not found on PATH; install Node.js or add it to PATH")
    argv = _npm_argv(npm_exe, args)
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=_npm_env(),
        capture_output=capture,
        text=capture,
    )


def _entry_dir(name: str, version: str) -> Path:
    root = node_store_root()
    if not name or not version or "\x00" in name or "\x00" in version:
        raise RuntimeError(f"invalid package coordinates: {name!r}@{version!r}")
    parts = [p for p in name.replace("\\", "/").split("/") if p]
    if any(p in (".", "..") for p in parts) or ":" in name or name.startswith(("/", "\\")):
        raise RuntimeError(f"unsafe package name blocked: {name!r}")
    ver_clean = str(version).replace("\\", "/")
    if ".." in ver_clean.split("/") or "/" in ver_clean or ":" in ver_clean:
        raise RuntimeError(f"unsafe package version blocked: {version!r}")
    entry = root.joinpath(*parts, ver_clean)
    abs_root = os.path.abspath(root)
    abs_entry = os.path.abspath(entry)
    if not abs_entry.startswith(abs_root + os.sep):
        raise RuntimeError(f"unsafe store path blocked: {name}@{version}")
    return entry


def _is_link_or_junction(p: Path) -> bool:
    if p.is_symlink():
        return True
    if hasattr(p, "is_junction"):
        try:
            if p.is_junction():
                return True
        except OSError:
            pass
    if os.name == "nt":
        try:
            st = os.lstat(p)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            if getattr(st, "st_file_attributes", 0) & reparse_flag:
                return True
        except OSError:
            pass
    return False


def _rmtree_safe(path: Path) -> None:
    if not path.exists() and not _is_link_or_junction(path):
        return
    if _is_link_or_junction(path):
        try:
            os.rmdir(path)
        except OSError:
            path.unlink(missing_ok=True)
        return

    def _onerr(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_onerr)


def _dir_size_and_hash(entry_dir: Path) -> Tuple[int, str]:
    """Computes total bytes and deterministic SHA-256 digest of a Node store entry."""
    h = hashlib.sha256()
    total_size = 0
    files: List[Tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(entry_dir):
        dirnames.sort()
        for fname in sorted(filenames):
            if fname == _INTEGRITY_FILE:
                continue
            fpath = Path(dirpath) / fname
            rel = os.path.relpath(fpath, entry_dir).replace("\\", "/")
            files.append((rel, fpath))
    files.sort(key=lambda item: item[0])
    for rel, fpath in files:
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        try:
            with open(fpath, "rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    total_size += len(chunk)
                    h.update(chunk)
        except OSError:
            continue
        h.update(b"\x00")
    return total_size, h.hexdigest()


def _verify_integrity(path: Path, integrity: str) -> None:
    if not integrity:
        return
    token = str(integrity).split()[0]
    algo, sep, expected = token.partition("-")
    if not sep or algo not in ("sha512", "sha384", "sha256", "sha1", "md5"):
        return
    expected = expected.split("?")[0]
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    actual = base64.b64encode(h.digest()).decode("ascii")
    if actual != expected:
        raise RuntimeError(f"integrity mismatch for {path.name}: expected {integrity}, got {algo}-{actual}")


def _tarball_cache_name(url: str, integrity: str) -> str:
    from urllib.parse import urlparse

    fname = Path(urlparse(url).path).name or "package.tgz"
    if integrity:
        # Prefix short hash of integrity so two packages sharing a basename
        # (e.g. different registries or versions) never collide in cache.
        tag = hashlib.sha256(integrity.encode("utf-8")).hexdigest()[:12]
        return f"{tag}-{fname}"
    return fname


def _ensure_tarball(url: str, integrity: str) -> Path:
    dest = node_cache_dir() / _tarball_cache_name(url, integrity)
    if integrity and dest.is_file():
        try:
            _verify_integrity(dest, integrity)
        except RuntimeError:
            dest.unlink(missing_ok=True)
            _resume._final_meta_path(dest).unlink(missing_ok=True)
            dest.with_name(dest.name + ".part.json").unlink(missing_ok=True)
    local = _resume.download_resumable(url, dest)
    _verify_integrity(local, integrity)
    return local


def _extract_tarball(tgz: Path, entry_dir: Path) -> None:
    entry_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp = entry_dir.parent / f"{entry_dir.name}.tmp-{uuid.uuid4().hex}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(tgz, "r:gz") as tf:
            for member in tf.getmembers():
                parts = Path(member.name).parts
                if parts and parts[0] == "package":
                    parts = parts[1:]
                if not parts:
                    continue
                target = tmp.joinpath(*parts)
                abs_target = os.path.abspath(target)
                abs_tmp = os.path.abspath(tmp)
                if abs_target != abs_tmp and not abs_target.startswith(abs_tmp + os.sep):
                    raise RuntimeError(f"unsafe tarball path blocked: {member.name}")
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(member)
                    target.write_bytes(src.read() if src is not None else b"")
                    if member.mode & 0o111:
                        try:
                            target.chmod(target.stat().st_mode | 0o111)
                        except OSError:
                            pass
                # Links/devices are skipped for safety.
        for p in tmp.rglob("*"):
            if p.is_file():
                try:
                    p.chmod(stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
        if entry_dir.exists() or _is_link_or_junction(entry_dir):
            _rmtree_safe(entry_dir)
        tmp.rename(entry_dir)
    except BaseException:
        _rmtree_safe(tmp)
        raise


def ensure_store_entry(name: str, version: str, url: str, integrity: str) -> Tuple[Path, bool]:
    """Returns (store_entry_dir, downloaded_now)."""
    entry = _entry_dir(name, version)
    marker = entry / _INTEGRITY_FILE
    if entry.is_dir() and (entry / "package.json").is_file():
        recorded = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
        if not integrity or recorded == integrity:
            existing_row = db.get_node_package(name, version, integrity or recorded)
            if not existing_row:
                sz, digest = _dir_size_and_hash(entry)
                db.upsert_node_package({
                    "name": name,
                    "version": version,
                    "integrity": integrity or recorded,
                    "tarball_url": url,
                    "store_path": str(entry),
                    "size_bytes": sz,
                    "verified_hash": digest,
                    "verified_at": time.time(),
                })
            return entry, False
    if not url:
        raise RuntimeError(f"no resolved tarball URL for {name}@{version} in package-lock.json")
    tgz = _ensure_tarball(url, integrity)
    _extract_tarball(tgz, entry)
    try:
        marker.write_text(integrity or "", encoding="utf-8")
    except OSError:
        pass
    sz, digest = _dir_size_and_hash(entry)
    db.upsert_node_package({
        "name": name,
        "version": version,
        "integrity": integrity,
        "tarball_url": url,
        "store_path": str(entry),
        "size_bytes": sz,
        "verified_hash": digest,
        "verified_at": time.time(),
    })
    return entry, True


def _name_from_lock_path(path: str) -> str:
    rest = path[path.rfind("node_modules/") + len("node_modules/"):]
    parts = rest.split("/")
    if parts and parts[0].startswith("@") and len(parts) >= 2:
        return parts[0] + "/" + parts[1]
    return parts[0] if parts else ""


def _current_npm_os_cpu() -> Tuple[str, str]:
    plat = sys.platform
    if plat.startswith("win"):
        npm_os = "win32"
    elif plat == "darwin":
        npm_os = "darwin"
    else:
        npm_os = "linux"
    mach = platform.machine().lower()
    if mach in ("amd64", "x86_64", "x64"):
        npm_cpu = "x64"
    elif mach in ("arm64", "aarch64"):
        npm_cpu = "arm64"
    elif mach in ("x86", "i386", "i686"):
        npm_cpu = "ia32"
    else:
        npm_cpu = mach
    return npm_os, npm_cpu


def _matches_list(val: str, spec_list) -> bool:
    if not spec_list or not isinstance(spec_list, list):
        return True
    positives = [s for s in spec_list if isinstance(s, str) and not s.startswith("!")]
    negatives = [s[1:] for s in spec_list if isinstance(s, str) and s.startswith("!")]
    if val in negatives:
        return False
    if positives and val not in positives:
        return False
    return True


def _platform_compatible(rec: Dict) -> bool:
    if not rec.get("optional"):
        return True
    npm_os, npm_cpu = _current_npm_os_cpu()
    if not _matches_list(npm_os, rec.get("os")):
        return False
    if not _matches_list(npm_cpu, rec.get("cpu")):
        return False
    return True


def has_unsupported_lock_entries(project: Path) -> Optional[str]:
    """Returns a reason string if package-lock.json contains entries GPDS cannot materialize directly."""
    lock_file = project / "package-lock.json"
    if not lock_file.is_file():
        return None
    lock = json.loads(lock_file.read_text(encoding="utf-8"))
    if isinstance(lock.get("packages"), dict):
        for path, rec in lock["packages"].items():
            if not path or "node_modules/" not in path or not isinstance(rec, dict):
                continue
            if not _platform_compatible(rec):
                continue
            if rec.get("link"):
                return f"workspace/local link entry '{path}'"
            url = rec.get("resolved", "")
            if not url:
                if rec.get("optional"):
                    continue
                return f"missing resolved tarball URL for '{path}'"
            if not (url.startswith("http://") or url.startswith("https://")):
                return f"unsupported resolved URL for '{path}': {url}"
    return None


def load_lock_entries(project: Path) -> List[Dict]:
    lock = json.loads((project / "package-lock.json").read_text(encoding="utf-8"))
    entries: List[Dict] = []
    if isinstance(lock.get("packages"), dict):
        for path, rec in lock["packages"].items():
            if not path or "node_modules/" not in path or not isinstance(rec, dict) or not rec.get("version"):
                continue
            if not _platform_compatible(rec):
                continue
            if rec.get("link"):
                continue
            if rec.get("optional") and not rec.get("resolved"):
                continue
            entries.append({
                "path": path,
                "name": rec.get("name") or _name_from_lock_path(path),
                "version": str(rec["version"]),
                "url": rec.get("resolved", ""),
                "integrity": rec.get("integrity", ""),
            })
    elif isinstance(lock.get("dependencies"), dict):
        def walk(deps, prefix):
            for nm, rec in deps.items():
                if not isinstance(rec, dict) or not _platform_compatible(rec):
                    continue
                p = f"{prefix}node_modules/{nm}"
                entries.append({
                    "path": p,
                    "name": nm,
                    "version": str(rec.get("version", "")),
                    "url": rec.get("resolved", ""),
                    "integrity": rec.get("integrity", ""),
                })
                if isinstance(rec.get("dependencies"), dict):
                    walk(rec["dependencies"], p + "/")
        walk(lock["dependencies"], "")
    return entries


def _remove_managed(project: Path, marker: Dict) -> None:
    nm = project / "node_modules"
    for rel in marker.get("managed", []):
        target = project / rel
        try:
            if _is_link_or_junction(target):
                try:
                    os.rmdir(target)
                except OSError:
                    target.unlink(missing_ok=True)
            elif target.is_dir():
                _rmtree_safe(target)
            elif target.exists():
                target.unlink(missing_ok=True)
            parent = target.parent
            if parent.name.startswith("@") and parent.parent == nm:
                try:
                    if parent.is_dir() and not any(parent.iterdir()):
                        parent.rmdir()
                except OSError:
                    pass
        except OSError:
            pass
    bin_dir = nm / ".bin"
    for b in marker.get("bins", []):
        for cand in (bin_dir / b, bin_dir / f"{b}.cmd", bin_dir / f"{b}.ps1"):
            try:
                cand.unlink(missing_ok=True)
            except OSError:
                pass


def _make_junction(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"mklink /J failed for {link} -> {target}: {(r.stdout + r.stderr).strip()}")
    else:
        os.symlink(str(target), str(link), target_is_directory=True)


def _materialize(project: Path, enriched: List[Dict], mode: str) -> List[str]:
    nm = project / "node_modules"
    nm.mkdir(parents=True, exist_ok=True)
    managed: List[str] = []
    # Materialize shallower paths first so nested hardlink dirs nest cleanly.
    ordered = sorted(enriched, key=lambda e: e["path"].count("node_modules/"))
    for e in ordered:
        target = project / e["path"]
        if mode == "junction":
            if target.exists() or _is_link_or_junction(target):
                continue
            _make_junction(target, e["store_dir"])
        else:
            from . import store as _store_mod

            target.mkdir(parents=True, exist_ok=True)
            _store_mod.materialize_package(str(e["store_dir"]), str(target), mode="hardlink")
        managed.append(e["path"])
    return managed


def _bin_entries(enriched: List[Dict]) -> List[Tuple[str, str]]:
    bins: List[Tuple[str, str]] = []
    seen = set()
    for e in enriched:
        # Only top-level packages expose entries in node_modules/.bin
        if e["path"].count("node_modules/") != 1:
            continue
        try:
            pj = json.loads((e["store_dir"] / "package.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        b = pj.get("bin")
        if not b:
            continue
        items = [(e["name"].split("/")[-1], b)] if isinstance(b, str) else list(b.items())
        for bin_name, rel_target in items:
            if not bin_name or not rel_target or bin_name in seen:
                continue
            seen.add(bin_name)
            rel_norm = posixpath.normpath(f"../{e['rel_from_nm']}/{rel_target}".replace("\\", "/"))
            bins.append((bin_name, rel_norm))
    return bins


def _write_bin_shims(project: Path, bins: List[Tuple[str, str]]) -> List[str]:
    if not bins:
        return []
    bin_dir = project / "node_modules" / ".bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    names: List[str] = []
    for bin_name, rel in bins:
        names.append(bin_name)
        if os.name == "nt":
            rel_win = rel.replace("/", "\\")
            (bin_dir / f"{bin_name}.cmd").write_text(
                "@ECHO off\r\n"
                "SETLOCAL\r\n"
                "IF EXIST \"%~dp0\\node.exe\" (SET \"GPDS_NODE=%~dp0\\node.exe\") ELSE (SET \"GPDS_NODE=node\")\r\n"
                f"\"%GPDS_NODE%\" \"%~dp0\\{rel_win}\" %*\r\n",
                encoding="utf-8",
            )
            (bin_dir / f"{bin_name}.ps1").write_text(
                "#!/usr/bin/env pwsh\r\n"
                "$basedir = Split-Path $MyInvocation.MyCommand.Definition -Parent\r\n"
                "$node = if (Test-Path \"$basedir/node.exe\") { \"$basedir/node.exe\" } else { \"node\" }\r\n"
                f"& $node \"$basedir/{rel}\" $args\r\n"
                "exit $LASTEXITCODE\r\n",
                encoding="utf-8",
            )
        else:
            p = bin_dir / bin_name
            p.write_text(f"#!/bin/sh\nexec node \"$(dirname \"$0\")/{rel}\" \"$@\"\n", encoding="utf-8")
            try:
                p.chmod(p.stat().st_mode | 0o755)
            except OSError:
                pass
    return names


def _ensure_local_package_json(project: Path) -> None:
    pkg_json = project / "package.json"
    if not pkg_json.is_file():
        pkg_json.write_text(
            json.dumps({"name": project.name or "gpds-node-project", "version": "1.0.0", "private": True}, indent=2) + "\n",
            encoding="utf-8",
        )


def _run_npm_lock(project: Path, subcmd: str, specs: List[str], npm_flags: Optional[List[str]] = None) -> None:
    _ensure_local_package_json(project)
    cmd = [subcmd, "--package-lock-only", "--ignore-scripts", f"--prefix={project}", *(npm_flags or []), *specs]
    r = run_real_npm(cmd, cwd=project, capture=True)
    if r.returncode != 0:
        raise RuntimeError(f"npm failed: {(r.stderr or r.stdout).strip()[:2000]}")


def _run_npm(project: Path, specs: List[str], npm_flags: Optional[List[str]] = None) -> None:
    _run_npm_lock(project, "install", specs, npm_flags=npm_flags)


def _clear_managed_project(project: Path) -> None:
    nm = project / "node_modules"
    marker_path = nm / MARKER_NAME
    if marker_path.is_file():
        try:
            _remove_managed(project, json.loads(marker_path.read_text(encoding="utf-8")))
        except Exception:
            pass
        marker_path.unlink(missing_ok=True)
    db.unbind_node_project(str(project))


def install_project(
    project_dir,
    specs: Optional[List[str]] = None,
    npm_flags: Optional[List[str]] = None,
    allow_empty: bool = False,
    fallback_npm: bool = False,
) -> Dict:
    project = Path(project_dir).resolve()
    if not project.is_dir():
        raise RuntimeError(f"project directory does not exist: {project}")

    lock = project / "package-lock.json"
    if specs or not lock.is_file():
        _run_npm(project, specs or [], npm_flags=npm_flags)
    if not lock.is_file():
        raise RuntimeError(f"npm did not write package-lock.json in {project}")

    unsupported = has_unsupported_lock_entries(project)
    if unsupported:
        if fallback_npm:
            print(f"GPDS node: delegating to real npm ({unsupported}); cache remains in {npm_cache_dir()}")
            r = run_real_npm(["install", *(npm_flags or []), *(specs or [])], cwd=project, capture=False)
            if r.returncode != 0:
                raise RuntimeError(f"npm exited with code {r.returncode}")
            return {
                "mode": "npm-fallback",
                "downloaded": [],
                "reused": [],
                "bins": [],
                "project": str(project),
                "reason": unsupported,
            }
        raise RuntimeError(f"unsupported package-lock.json entry: {unsupported}")

    entries = load_lock_entries(project)
    if not entries:
        if allow_empty:
            _clear_managed_project(project)
            return {"mode": "junction", "downloaded": [], "reused": [], "bins": [], "project": str(project)}
        raise RuntimeError("no packages found in package-lock.json")

    flat = all(e["path"].count("node_modules/") == 1 for e in entries)
    mode = "junction" if flat else "hardlink"

    downloaded: List[str] = []
    reused: List[str] = []
    for e in entries:
        e["rel_from_nm"] = e["path"][len("node_modules/"):]
        store_dir, was_downloaded = ensure_store_entry(e["name"], e["version"], e["url"], e["integrity"])
        e["store_dir"] = store_dir
        (downloaded if was_downloaded else reused).append(f"{e['name']}@{e['version']}")

    nm = project / "node_modules"
    marker_path = nm / MARKER_NAME
    if marker_path.is_file():
        try:
            _remove_managed(project, json.loads(marker_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    elif nm.is_dir() and any(nm.iterdir()):
        backup = project / f"node_modules.gpds-backup-{time.strftime('%Y%m%d%H%M%S')}"
        nm.rename(backup)
        print(f"GPDS node: existing node_modules moved aside to {backup.name}")

    managed = _materialize(project, entries, mode)
    bin_names = _write_bin_shims(project, _bin_entries(entries))

    nm.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(
        json.dumps({"mode": mode, "managed": managed, "bins": bin_names}, indent=1),
        encoding="utf-8",
    )
    db.bind_node_project_packages(str(project), entries)
    return {"mode": mode, "downloaded": downloaded, "reused": reused, "bins": bin_names, "project": str(project)}


def uninstall_project(project_dir, specs: List[str], npm_flags: Optional[List[str]] = None) -> Dict:
    """Removes package(s) from a project's manifest/lockfile and re-syncs node_modules and references."""
    project = Path(project_dir).resolve()
    if not project.is_dir():
        raise RuntimeError(f"project directory does not exist: {project}")
    _run_npm_lock(project, "uninstall", specs, npm_flags=npm_flags)
    return install_project(project, specs=None, npm_flags=None, allow_empty=True, fallback_npm=True)


def list_packages(name_filter: Optional[str] = None) -> List[Dict]:
    rows = db.get_node_package_details(name_filter)
    ref_map = db.get_node_reference_counts_map()
    out: List[Dict] = []
    for name, ver, integrity, url, sp, created, sz, vhash, vat in rows:
        out.append({
            "name": name,
            "version": ver,
            "integrity": integrity,
            "tarball_url": url,
            "store_path": sp,
            "created": created,
            "size_bytes": sz,
            "verified_hash": vhash,
            "verified_at": vat,
            "refs": ref_map.get((name, ver, integrity), 0),
        })
    return out


def parse_node_spec(spec: str) -> Tuple[str, Optional[str]]:
    """Parses 'pkg', 'pkg@1.2.3', '@scope/pkg', or '@scope/pkg@1.2.3'."""
    s = spec.strip()
    if not s:
        return "", None
    if s.startswith("@"):
        idx = s.rfind("@")
        if idx > 0 and "/" in s[:idx]:
            return s[:idx], s[idx + 1:]
        return s, None
    if "@" in s:
        name, ver = s.rsplit("@", 1)
        return name, ver
    return s, None


def remove_package_safe(
    name: str,
    version: Optional[str] = None,
    integrity: Optional[str] = None,
    force: bool = False,
) -> Tuple[List[Tuple[str, str, str]], List[Tuple[str, str, str, int]]]:
    """Removes matching Node package(s) from the store, refusing referenced entries unless force=True.
    Returns (removed, refused_with_refcount)."""
    rows = db.get_node_package_details(name)
    targets = [
        r for r in rows
        if (version is None or str(r[1]) == str(version))
        and (integrity is None or (r[2] or "") == (integrity or ""))
    ]
    removed: List[Tuple[str, str, str]] = []
    refused: List[Tuple[str, str, str, int]] = []
    root = node_store_root()
    for p_name, p_ver, p_int, _url, p_path, _created, _sz, _vh, _va in targets:
        rc = db.node_reference_count(p_name, p_ver, p_int)
        if rc > 0 and not force:
            refused.append((p_name, p_ver, p_int, rc))
            continue
        p = Path(p_path)
        if p.exists() or _is_link_or_junction(p):
            _rmtree_safe(p)
            parent = p.parent
            while parent.exists() and parent != root and str(parent).startswith(str(root)):
                try:
                    if any(parent.iterdir()):
                        break
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        db.delete_node_package(p_name, p_ver, p_int)
        if force:
            db.remove_all_node_references_for_package(p_name, p_ver, p_int)
        removed.append((p_name, p_ver, p_int))
    return removed, refused


def prune_unreferenced(dry_run: bool = False) -> List[Tuple[str, str, str, int]]:
    """Deletes stored Node packages with zero project references."""
    unused = db.get_unreferenced_node_packages()
    pruned: List[Tuple[str, str, str, int]] = []
    root = node_store_root()
    for name, ver, integrity, sp, sz in unused:
        p = Path(sp)
        if not sz and p.exists():
            try:
                sz = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            except OSError:
                sz = 0
        if dry_run:
            pruned.append((name, ver, integrity, sz))
            continue
        if p.exists() or _is_link_or_junction(p):
            _rmtree_safe(p)
            parent = p.parent
            while parent.exists() and parent != root and str(parent).startswith(str(root)):
                try:
                    if any(parent.iterdir()):
                        break
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        db.delete_node_package(name, ver, integrity)
        pruned.append((name, ver, integrity, sz))
    return pruned


def verify_store(full: bool = False, stats: Optional[Dict] = None) -> List[Tuple[str, str, str, str]]:
    """Verifies every Node store entry exists and matches its recorded hash/integrity."""
    rows = db.get_node_package_details()
    issues: List[Tuple[str, str, str, str]] = []
    hashed = 0
    reused = 0
    for name, ver, integrity, _url, sp, _created, _sz, vhash, _va in rows:
        p = Path(sp)
        if not p.is_dir() or not (p / "package.json").is_file():
            issues.append((name, ver, integrity or "", f"missing or incomplete directory: {sp}"))
            continue
        marker = p / _INTEGRITY_FILE
        if integrity and marker.is_file():
            rec_int = marker.read_text(encoding="utf-8").strip()
            if rec_int and rec_int != integrity:
                issues.append((name, ver, integrity, f"integrity marker mismatch: {rec_int}"))
                continue
        if full or not vhash:
            sz, digest = _dir_size_and_hash(p)
            hashed += 1
            if vhash and digest != vhash:
                issues.append((name, ver, integrity or "", "directory hash mismatch (modified or corrupted)"))
            elif not vhash:
                db.set_node_verification(name, ver, integrity or "", digest)
                db.upsert_node_package({
                    "name": name,
                    "version": ver,
                    "integrity": integrity or "",
                    "tarball_url": "",
                    "store_path": str(p),
                    "size_bytes": sz,
                    "verified_hash": digest,
                    "verified_at": time.time(),
                })
        else:
            reused += 1
    if stats is not None:
        stats.update({"total": len(rows), "hashed": hashed, "reused": reused, "full": bool(full)})
    return issues


def check_store() -> Tuple[int, int]:
    """Returns (total_records, missing_on_disk)."""
    rows = db.list_node_packages()
    missing = 0
    for r in rows:
        p = Path(r[4])
        if not p.is_dir() or not (p / "package.json").is_file():
            missing += 1
    return len(rows), missing
