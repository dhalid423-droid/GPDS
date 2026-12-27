"""
Python Environment Detection & Integration Management.
Discovers virtual environments, system Python installations, and manages .pth integration.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from . import db, paths

# Bump when the on-disk cache schema changes.
_ENV_CACHE_VERSION = 1
_ENV_CACHE_TTL = 6 * 60 * 60
_MAX_PROBE_WORKERS = 8
_SCAN_MAX_DEPTH = 1

# Directories that never contain an interpreter we want to register.
# Skipping "Lib" also excludes the venv bootstrap templates shipped inside
# every CPython installation (Lib/venv/scripts/nt/python.exe).
_SKIP_SCAN_DIRS = {
    "lib", "lib64", "include", "includes", "doc", "docs", "share",
    "site-packages", "dist-packages", "__pycache__", "node_modules",
    "venv", ".venv", "env", ".git", ".hg", ".svn", "ensurepip",
}


def _run(py: str, *args, timeout: int = 5) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run([py, *args], capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None


def _pick_site_packages(sp_list: List[str], purelib: str, prefix: str) -> str:
    for p in sp_list:
        low = p.lower()
        if "site-packages" in low or "dist-packages" in low:
            return p
    if purelib:
        return purelib
    return str(Path(prefix) / "Lib" / "site-packages")


def probe_python(py: str) -> Optional[Dict[str, Any]]:
    """Probes a python executable to extract executable, version, prefix, and site-packages."""
    code = (
        "import sys, site, sysconfig, json; "
        "sp = site.getsitepackages() if hasattr(site, 'getsitepackages') else []; "
        "pl = sysconfig.get_paths().get('purelib', ''); "
        "print(json.dumps({'version': sys.version.split()[0], 'prefix': sys.prefix, "
        "'executable': sys.executable, 'sp_list': sp, 'purelib': pl}))"
    )
    r = _run(py, "-c", code)
    if not r or r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout.strip())
        sp = _pick_site_packages(data.get("sp_list", []), data.get("purelib", ""), data["prefix"])
        return {
            "python": data["executable"],
            "version": data["version"],
            "prefix": data["prefix"],
            "executable": data["executable"],
            "site_packages": sp,
        }
    except Exception:
        return None


def _iter_python_candidates(root: Path, max_depth: int = _SCAN_MAX_DEPTH):
    """Yields interpreter executables from a bounded directory walk.

    Never descends into Lib/venv templates or large unrelated trees.
    """
    try:
        root = Path(root)
        if root.is_file():
            if root.name.lower() in ("python.exe", "python", "python3"):
                yield str(root)
            return
        if not root.is_dir():
            return
    except OSError:
        return

    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda _e: None):
        depth = len(Path(dirpath).parts) - base_depth
        dirnames[:] = [
            d for d in dirnames
            if d.lower() not in _SKIP_SCAN_DIRS and not d.startswith(".")
        ]
        for name in filenames:
            if name.lower() in ("python.exe", "python", "python3"):
                yield os.path.join(dirpath, name)
        if depth >= max_depth:
            dirnames[:] = []


def _candidate_roots() -> List[Path]:
    roots: List[Path] = []
    if os.name == "nt":
        roots += [Path(f"C:/Python{v}") for v in range(310, 316)]
        local = os.environ.get("LOCALAPPDATA")
        if local:
            roots += [
                Path(local) / "Programs" / "Python",
                Path(local) / "Python",
                Path(local) / "uv" / "python",
            ]
        roaming = os.environ.get("APPDATA")
        if roaming:
            roots.append(Path(roaming) / "uv" / "python")
    else:
        roots += [
            Path("/usr/bin"),
            Path("/usr/local/bin"),
            Path("/opt/homebrew/bin"),
            Path.home() / ".local" / "bin",
            Path.home() / ".local" / "share" / "uv" / "python",
        ]

    uv_dir = os.environ.get("UV_PYTHON_INSTALL_DIR")
    if uv_dir:
        roots.append(Path(uv_dir))
    return roots


def scan_common() -> List[str]:
    """Scans Windows and POSIX systems for installed Python interpreters.

    Uses bounded walks of known install roots instead of unbounded recursion,
    and deduplicates by canonical path before any interpreter is probed.
    """
    found: List[str] = []
    seen = set()

    def _add(path_str: str):
        if not path_str:
            return
        try:
            p = os.path.abspath(path_str)
            if not os.path.isfile(p):
                return
            real = os.path.realpath(p)
            norm = os.path.normcase(real) if os.name == "nt" else real
        except OSError:
            return
        if norm in seen:
            return
        seen.add(norm)
        found.append(p)

    # 1. Windows py launcher (fast: ~30ms)
    if os.name == "nt":
        py_launcher = shutil.which("py")
        if py_launcher:
            r = _run(py_launcher, "-0p", timeout=3)
            if r and r.returncode == 0:
                for line in r.stdout.splitlines():
                    parts = line.strip().split()
                    if parts and parts[-1].lower().endswith("python.exe"):
                        _add(parts[-1])

    # 2. PATH discovery
    for name in ("python", "python3"):
        p = shutil.which(name)
        if p:
            _add(p)

    # 3. Standard install roots (bounded depth, no Lib/venv template walks)
    for root in _candidate_roots():
        for candidate in _iter_python_candidates(root):
            _add(candidate)

    return found


def _scan_cache_file() -> Path:
    return paths.home() / "metadata" / "env_scan.json"


def _load_scan_cache() -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(_scan_cache_file().read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("version") != _ENV_CACHE_VERSION:
        return None
    if not isinstance(data.get("environments"), list):
        return None
    return data


def _cache_is_valid(data: Dict[str, Any]) -> bool:
    try:
        if time.time() - float(data.get("scanned_at", 0)) > _ENV_CACHE_TTL:
            return False
    except (TypeError, ValueError):
        return False

    envs = data.get("environments") or []
    if not envs:
        return False
    for env in envs:
        exe = env.get("executable") or env.get("python")
        try:
            if not exe or not os.path.isfile(exe):
                return False
        except OSError:
            return False
    return True


def _write_scan_cache(envs: List[Dict[str, Any]]) -> None:
    target = _scan_cache_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": _ENV_CACHE_VERSION,
            "scanned_at": time.time(),
            "environments": envs,
        }
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except Exception:
        pass


def _safe_probe(path: str) -> Optional[Dict[str, Any]]:
    try:
        return probe_python(path)
    except Exception:
        return None


def _dedupe_probed(infos: List[Optional[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    seen = set()
    for info in infos:
        if not info:
            continue
        exe = info.get("executable") or info.get("python")
        if not exe:
            continue
        try:
            norm = os.path.normcase(os.path.realpath(os.path.abspath(exe))) if os.name == "nt" else os.path.realpath(os.path.abspath(exe))
        except OSError:
            norm = exe
        if norm in seen:
            continue
        seen.add(norm)
        result.append(info)
    return result


def _register_environments(envs: List[Dict[str, Any]]) -> None:
    for info in envs:
        exe = info["executable"]
        env_id = db.resolve_env_id(exe)
        db.upsert_env({
            "id": env_id,
            "python": exe,
            "version": info["version"],
            "prefix": info["prefix"],
            "site_packages": info.get("site_packages", ""),
        })


def detect_environments(refresh: bool = False) -> List[Dict[str, Any]]:
    """Detects and registers all discovered environments in the GPDS database.

    Results are cached under GPDS_HOME/metadata for six hours so repeated setup
    runs do not spawn one Python subprocess per interpreter. A missing interpreter
    invalidates the cache immediately; pass refresh=True to force a new scan.
    """
    paths.ensure_dirs()

    envs: List[Dict[str, Any]] = []
    use_cache = not refresh and os.environ.get("GPDS_DISABLE_ENV_CACHE") != "1"
    if use_cache:
        cached = _load_scan_cache()
        if cached and _cache_is_valid(cached):
            envs = cached["environments"]

    if not envs:
        candidates = scan_common()
        if candidates:
            workers = min(_MAX_PROBE_WORKERS, len(candidates))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                infos = list(pool.map(_safe_probe, candidates))
            envs = _dedupe_probed(infos)
        _write_scan_cache(envs)

    _register_environments(envs)
    return envs


def _resolve_target_python(python_or_venv: Optional[str]) -> str:
    if python_or_venv is None:
        return sys.executable
    p = Path(python_or_venv)
    if p.is_dir():
        return str(p / "Scripts" / "python.exe" if os.name == "nt" else p / "bin" / "python")
    return python_or_venv


def integrate(python_or_venv: Optional[str] = None) -> Tuple[str, str]:
    """
    Integrates GPDS into a Python environment by writing gpds_bootstrap.py and gpds.pth
    into its site-packages directory.
    """
    python = _resolve_target_python(python_or_venv)
    info = probe_python(python)
    if not info:
        raise RuntimeError(f"Cannot probe python executable: {python}")

    exe = info["executable"]
    sp = Path(info["site_packages"])
    sp.mkdir(parents=True, exist_ok=True)

    from . import bootstrap
    bootstrap.write_bootstrap(sp / "gpds_bootstrap.py")
    (sp / "gpds.pth").write_text("import gpds_bootstrap\n", encoding="utf-8")

    env_id = db.resolve_env_id(exe)
    db.upsert_env({
        "id": env_id,
        "python": exe,
        "version": info["version"],
        "prefix": info["prefix"],
        "site_packages": str(sp),
    })
    return exe, str(sp)


def unintegrate(python_or_venv: Optional[str] = None) -> Tuple[str, str]:
    """Removes GPDS integration (.pth and gpds_bootstrap.py) from target environment."""
    python = _resolve_target_python(python_or_venv)
    info = probe_python(python)
    if not info:
        raise RuntimeError(f"Cannot probe python executable: {python}")

    exe = info["executable"]
    sp = Path(info["site_packages"])
    for fname in ("gpds.pth", "gpds_bootstrap.py"):
        target = sp / fname
        if target.exists():
            target.unlink()

    env_id = db.resolve_env_id(exe)
    db.delete_env(env_id)
    return exe, str(sp)


def is_integrated(python_or_venv: Optional[str] = None) -> bool:
    """Checks if GPDS .pth is present in the target environment."""
    try:
        python = _resolve_target_python(python_or_venv)
        info = probe_python(python)
        if not info:
            return False
        return (Path(info["site_packages"]) / "gpds.pth").exists()
    except Exception:
        return False


def _package_compatible_for_target(store_path: str, target_version: str) -> bool:
    sp = Path(store_path)
    if not sp.is_dir():
        return False
    parts = [int(x) for x in target_version.split(".")[:2] if x.isdigit()]
    if len(parts) < 2:
        return True
    t_major, t_minor = parts[0], parts[1]
    t_abi = f"cp{t_major}{t_minor}"
    from .pep440 import SimpleSpecifierSet, parse_version

    for dist in sp.glob("*.dist-info"):
        meta = dist / "METADATA"
        if meta.is_file():
            try:
                for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line.strip():
                        break
                    if line.startswith("Requires-Python:"):
                        spec = line.split(":", 1)[1].strip()
                        if spec and not SimpleSpecifierSet(spec).contains(parse_version(target_version)):
                            return False
            except Exception:
                pass
        wf = dist / "WHEEL"
        if wf.is_file():
            try:
                tags = [
                    line.split(":", 1)[1].strip().lower()
                    for line in wf.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if line.startswith("Tag:")
                ]
                if tags:
                    ok = False
                    for tag in tags:
                        tparts = tag.split("-")
                        if len(tparts) < 3:
                            ok = True
                            break
                        py_tag, abi_tag = tparts[0], tparts[1]
                        if abi_tag in ("none", t_abi):
                            ok = True
                            break
                        if abi_tag == "abi3" and py_tag.startswith("cp") and len(py_tag) >= 4:
                            try:
                                min_maj = int(py_tag[2])
                                min_min = int(py_tag[3:])
                                if (t_major, t_minor) >= (min_maj, min_min):
                                    ok = True
                                    break
                            except ValueError:
                                pass
                    if not ok:
                        return False
            except Exception:
                pass
    return True


def bind_env_from_global(python_or_venv: str, source_python: Optional[str] = None) -> Tuple[int, List[str]]:
    """Binds compatible GPDS packages from source_python's bindings into target venv/python
    without re-downloading or copying package files."""
    src_exe = _resolve_target_python(source_python)
    dst_exe = _resolve_target_python(python_or_venv)
    src_info = probe_python(src_exe)
    dst_info = probe_python(dst_exe)
    if not dst_info:
        raise RuntimeError(f"Cannot probe target python executable: {dst_exe}")

    src_env_id = db.resolve_env_id(src_info["executable"] if src_info else src_exe)
    dst_env_id = db.resolve_env_id(dst_info["executable"])
    db.upsert_env({
        "id": dst_env_id,
        "python": dst_info["executable"],
        "version": dst_info["version"],
        "prefix": dst_info["prefix"],
        "site_packages": dst_info["site_packages"],
    })

    src_rows = db.get_env_packages(src_env_id)
    compat_items = []
    skipped: List[str] = []
    for pkg_name, ver, bld, sp in src_rows:
        if _package_compatible_for_target(sp, dst_info["version"]):
            compat_items.append({
                "name": pkg_name,
                "version": ver,
                "build": bld,
                "store_path": sp,
            })
        else:
            skipped.append(f"{pkg_name}=={ver} [{bld}]")

    if compat_items:
        from . import store

        db.bind_env_packages_batch(dst_env_id, compat_items)
        scripts_dir = store.scripts_dir_for_prefix(dst_info["prefix"])
        for item in compat_items:
            try:
                store.install_script_shims(item["store_path"], scripts_dir)
            except Exception:
                pass
    return len(compat_items), skipped


def create_integrated_venv(
    venv_dir: str,
    python: Optional[str] = None,
    from_global: bool = False,
) -> Dict[str, Any]:
    """Creates (if missing) and GPDS-integrates a virtual environment, optionally binding
    compatible packages from the base interpreter's GPDS bindings with zero downloads."""
    target = Path(venv_dir).resolve()
    base_py = _resolve_target_python(python)
    venv_py = target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    created = False
    if not venv_py.is_file():
        env = dict(os.environ)
        env["GPDS_BYPASS_HOOK"] = "1"
        r = subprocess.run([base_py, "-m", "venv", str(target)], env=env, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"Failed to create venv at {target}: {(r.stderr or r.stdout).strip()}")
        created = True

    exe, sp = integrate(str(target))
    bound = 0
    skipped: List[str] = []
    if from_global:
        bound, skipped = bind_env_from_global(str(target), source_python=base_py)
    return {
        "venv": str(target),
        "python": exe,
        "site_packages": sp,
        "created": created,
        "bound": bound,
        "skipped": skipped,
    }
