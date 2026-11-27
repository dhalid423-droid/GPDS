import os
from pathlib import Path

def home() -> Path:
    env = os.environ.get("GPDS_HOME")
    if env:
        return Path(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", str(Path.home()))
    else:
        base = str(Path.home())
    return Path(base) / "GPDS"

def store_root() -> Path:
    return home() / "store"

def cache_root() -> Path:
    return home() / "cache"

def db_path() -> Path:
    return home() / "metadata" / "gpds.db"

def envs_root() -> Path:
    return home() / "envs"

def manifests_root() -> Path:
    return home() / "manifests"

def bootstrap_path() -> Path:
    return home() / "bootstrap.py"

def ensure_dirs():
    for p in [home(), store_root(), cache_root(), db_path().parent, envs_root(), manifests_root()]:
        Path(p).mkdir(parents=True, exist_ok=True)