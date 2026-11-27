import subprocess, json, os, uuid, sys
from pathlib import Path
from . import paths, db

def _run(py, *args):
    try:
        r = subprocess.run([py, *args], capture_output=True, text=True, timeout=10)
        return r
    except Exception:
        return None

def probe_python(py):
    r = _run(py, "-c", "import sys,json; print(json.dumps({'version':sys.version,'prefix':sys.prefix,'executable':sys.executable}))")
    if not r or r.returncode != 0:
        return None
    try:
        info = json.loads(r.stdout.strip())
    except Exception:
        return None
    # site-packages
    r2 = _run(py, "-c", "import site,json; print(json.dumps(site.getsitepackages()))")
    sitepkgs = []
    if r2 and r2.returncode == 0:
        try: sitepkgs = json.loads(r2.stdout.strip())
        except Exception: pass
    return {
        "python": py,
        "version": info["version"].split()[0],
        "prefix": info["prefix"],
        "executable": info["executable"],
        "site_packages": sitepkgs[0] if sitepkgs else str(Path(info["prefix"]) / "Lib" / "site-packages"),
    }

def scan_common():
    found = []
    # where python
    r = subprocess.run(["where", "python"], capture_output=True, text=True, shell=True) if os.name=="nt" else subprocess.run(["which", "-a", "python"], capture_output=True, text=True)
    # Actually use shutil
    import shutil
    for name in ("python", "python3"):
        p = shutil.which(name)
        if p and p not in found:
            found.append(p)
    # common roots
    roots = []
    if os.name == "nt":
        roots += [Path("C:/Python310"), Path("C:/Python311"), Path("C:/Python312"), Path("C:/Python313"), Path("C:/Python314")]
        local = Path(os.environ.get("LOCALAPPDATA",""))
        roots += [local/"Programs"/"Python"]
        # venvs in user dirs? scan shallow
    else:
        roots += [Path("/usr/bin"), Path("/usr/local/bin")]
    for root in roots:
        if not root.exists(): continue
        for p in root.rglob("python.exe" if os.name=="nt" else "python"):
            if p.is_file():
                s = str(p)
                if s not in found:
                    found.append(s)
    # uv
    r = subprocess.run(["uv","python","list"], capture_output=True, text=True)
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            parts = line.split()
            if parts:
                p = parts[-1]
                if p not in found:
                    found.append(p)
    return found

def detect_environments():
    envs = []
    for py in scan_common():
        info = probe_python(py)
        if info:
            envs.append(info)
    # register
    for e in envs:
        rec = {
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, e["python"])),
            "python": e["python"],
            "version": e["version"],
            "prefix": e["prefix"],
            "site_packages": e["site_packages"],
        }
        db.upsert_env(rec)
    return envs

def integrate(python_or_venv=None):
    # Determine target python
    if python_or_venv is None:
        python = sys.executable
    else:
        p = Path(python_or_venv)
        if p.is_dir():
            # venv
            if os.name == "nt":
                python = str(p / "Scripts" / "python.exe")
            else:
                python = str(p / "bin" / "python")
        else:
            python = python_or_venv
    info = probe_python(python)
    if not info:
        raise RuntimeError(f"Cannot probe {python}")
    sp = Path(info["site_packages"])
    sp.mkdir(parents=True, exist_ok=True)
    # write bootstrap module into site-packages
    bootstrap_src = paths.bootstrap_path()
    # ensure bootstrap exists
    from . import bootstrap
    bootstrap.write_bootstrap(bootstrap_src)
    # copy bootstrap to site-packages as gpds_bootstrap.py
    target_mod = sp / "gpds_bootstrap.py"
    target_mod.write_text(bootstrap_src.read_text(encoding="utf-8"), encoding="utf-8")
    # write .pth
    pth = sp / "gpds.pth"
    pth.write_text("import gpds_bootstrap\n", encoding="utf-8")
    # register env
    rec = {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, python)),
        "python": python,
        "version": info["version"],
        "prefix": info["prefix"],
        "site_packages": str(sp),
    }
    db.upsert_env(rec)
    return python, str(sp)