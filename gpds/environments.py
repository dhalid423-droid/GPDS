"""
Python Environment Detection & Integration Management.
Discovers virtual environments, system Python installations, and manages .pth integration.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from . import db


def _run(py: str, *args, timeout: int = 10) -> Optional[subprocess.CompletedProcess]:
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


def scan_common() -> List[str]:
    """Scans Windows and POSIX systems for all installed Python interpreters."""
    found: List[str] = []

    def _add(path_str: str):
        if not path_str:
            return
        try:
            p = os.path.abspath(path_str)
        except Exception:
            return
        if not os.path.isfile(p):
            return
        norm = os.path.normcase(p) if os.name == "nt" else p
        if any((os.path.normcase(f) if os.name == "nt" else f) == norm for f in found):
            return
        found.append(p)

    # 1. Windows py launcher (py -0p)
    if os.name == "nt":
        py_launcher = shutil.which("py")
        if py_launcher:
            try:
                r = subprocess.run([py_launcher, "-0p"], capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    for line in r.stdout.splitlines():
                        parts = line.strip().split()
                        if parts and parts[-1].lower().endswith("python.exe"):
                            _add(parts[-1])
            except Exception:
                pass

    # 2. uv python list
    uv = shutil.which("uv")
    if uv:
        try:
            r = subprocess.run([uv, "python", "list"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    parts = line.split()
                    if parts and parts[-1].lower().endswith(("python.exe", "python", "python3")):
                        _add(parts[-1])
        except Exception:
            pass

    # 3. PATH discovery
    for name in ("python", "python3"):
        p = shutil.which(name)
        if p:
            _add(p)

    # 4. Standard Windows & POSIX directory roots
    roots = []
    if os.name == "nt":
        roots += [
            Path("C:/Python310"), Path("C:/Python311"), Path("C:/Python312"),
            Path("C:/Python313"), Path("C:/Python314"),
        ]
        local = os.environ.get("LOCALAPPDATA")
        if local:
            roots.append(Path(local) / "Programs" / "Python")
            roots.append(Path(local) / "Python")
        roaming = os.environ.get("APPDATA")
        if roaming:
            roots.append(Path(roaming) / "uv" / "python")
    else:
        roots += [Path("/usr/bin"), Path("/usr/local/bin"), Path.home() / ".local" / "bin"]

    for root in roots:
        if not root.exists():
            continue
        try:
            for p in root.rglob("python.exe" if os.name == "nt" else "python"):
                if p.is_file():
                    _add(str(p))
        except Exception:
            pass

    return found


def detect_environments() -> List[Dict[str, Any]]:
    """Detects and registers all discovered environments in the GPDS database."""
    envs = []
    seen_exe = set()
    for py in scan_common():
        # Skip virtualenv bootstrap templates that mirror a base interpreter
        if "Lib" + os.sep + "venv" + os.sep in py or "/venv/" in py.replace(os.sep, "/").lower():
            # still probe; dedup by executable handles it
            pass
        info = probe_python(py)
        if not info:
            continue
        exe = info["executable"]
        norm = os.path.normcase(os.path.abspath(exe)) if os.name == "nt" else os.path.abspath(exe)
        if norm in seen_exe:
            continue
        seen_exe.add(norm)
        envs.append(info)
        env_id = db.resolve_env_id(exe)
        db.upsert_env({
            "id": env_id,
            "python": exe,
            "version": info["version"],
            "prefix": info["prefix"],
            "site_packages": info["site_packages"],
        })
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
