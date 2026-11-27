"""
Python Environment Detection & Integration Management.
Discovers virtual environments, system Python installations, and manages .pth integration.
"""
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from . import paths, db

def _run(py: str, *args, timeout: int = 10) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run([py, *args], capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None

def probe_python(py: str) -> Optional[Dict[str, Any]]:
    """Probes a python executable to extract executable, version, prefix, and site-packages."""
    code = (
        "import sys, site, json; "
        "sp = site.getsitepackages() if hasattr(site, 'getsitepackages') else []; "
        "print(json.dumps({'version': sys.version.split()[0], 'prefix': sys.prefix, "
        "'executable': sys.executable, 'site_packages': sp[0] if sp else ''}))"
    )
    r = _run(py, "-c", code)
    if not r or r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout.strip())
        sp = data.get("site_packages")
        if not sp:
            sp = str(Path(data["prefix"]) / "Lib" / "site-packages")
        return {
            "python": py,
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
        p = os.path.abspath(path_str)
        if os.path.isfile(p) and not any(p.lower() == f.lower() for f in found):
            found.append(p)

    # 1. Windows py launcher (py -0p)
    if os.name == "nt":
        py_launcher = shutil.which("py")
        if py_launcher:
            try:
                r = subprocess.run([py_launcher, "-0p"], capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    for line in r.stdout.splitlines():
                        line = line.strip()
                        # Output format: " -V:3.14 *        C:\path\to\python.exe"
                        parts = line.split()
                        if parts:
                            last = parts[-1]
                            if last.lower().endswith("python.exe"):
                                _add(last)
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
                    if parts:
                        last = parts[-1]
                        if last.lower().endswith(("python.exe", "python", "python3")):
                            _add(last)
        except Exception:
            pass

    # 3. PATH discovery (which / where)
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
    for py in scan_common():
        info = probe_python(py)
        if info:
            envs.append(info)
            env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, info["python"]))
            db.upsert_env({
                "id": env_id,
                "python": info["python"],
                "version": info["version"],
                "prefix": info["prefix"],
                "site_packages": info["site_packages"],
            })
    return envs

def integrate(python_or_venv: Optional[str] = None) -> Tuple[str, str]:
    """
    Integrates GPDS into a Python environment by writing gpds_bootstrap.py and gpds.pth
    into its site-packages directory.
    """
    if python_or_venv is None:
        python = sys.executable
    else:
        p = Path(python_or_venv)
        if p.is_dir():
            # Virtual environment folder
            if os.name == "nt":
                python = str(p / "Scripts" / "python.exe")
            else:
                python = str(p / "bin" / "python")
        else:
            python = python_or_venv

    info = probe_python(python)
    if not info:
        raise RuntimeError(f"Cannot probe python executable: {python}")

    sp = Path(info["site_packages"])
    sp.mkdir(parents=True, exist_ok=True)

    # Write bootstrap module and .pth into site-packages
    from . import bootstrap
    bootstrap_target = sp / "gpds_bootstrap.py"
    bootstrap.write_bootstrap(bootstrap_target)

    pth = sp / "gpds.pth"
    pth.write_text("import gpds_bootstrap\n", encoding="utf-8")

    # Register in database
    env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, python))
    db.upsert_env({
        "id": env_id,
        "python": python,
        "version": info["version"],
        "prefix": info["prefix"],
        "site_packages": str(sp),
    })
    return python, str(sp)

def unintegrate(python_or_venv: Optional[str] = None) -> Tuple[str, str]:
    """Removes GPDS integration (.pth and gpds_bootstrap.py) from target environment."""
    if python_or_venv is None:
        python = sys.executable
    else:
        p = Path(python_or_venv)
        if p.is_dir():
            if os.name == "nt":
                python = str(p / "Scripts" / "python.exe")
            else:
                python = str(p / "bin" / "python")
        else:
            python = python_or_venv

    info = probe_python(python)
    if not info:
        raise RuntimeError(f"Cannot probe python executable: {python}")

    sp = Path(info["site_packages"])
    pth = sp / "gpds.pth"
    mod = sp / "gpds_bootstrap.py"
    if pth.exists():
        pth.unlink()
    if mod.exists():
        mod.unlink()

    env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, python))
    db.delete_env(env_id)
    return python, str(sp)

def is_integrated(python_or_venv: Optional[str] = None) -> bool:
    """Checks if GPDS .pth is present in the target environment."""
    try:
        if python_or_venv is None:
            python = sys.executable
        else:
            p = Path(python_or_venv)
            python = str(p / "Scripts" / "python.exe" if os.name == "nt" else p / "bin" / "python") if p.is_dir() else python_or_venv
        info = probe_python(python)
        if not info:
            return False
        pth = Path(info["site_packages"]) / "gpds.pth"
        return pth.exists()
    except Exception:
        return False
