import os
from pathlib import Path

def home() -> Path:
    env = os.environ.get("GPDS_HOME")
    if env:
        return Path(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            profile = os.environ.get("USERPROFILE")
            if not profile:
                drive = os.environ.get("HOMEDRIVE")
                homepath = os.environ.get("HOMEPATH")
                if drive and homepath:
                    profile = drive + homepath
            if profile:
                base = str(Path(profile) / "AppData" / "Local")
            else:
                base = str(Path.home())
    else:
        base = str(Path.home())
    return Path(base) / "GPDS"

def store_root() -> Path:
    return home() / "store"


def blobs_root() -> Path:
    return store_root() / "blobs"


def cache_root() -> Path:
    return home() / "cache"


def db_path() -> Path:
    return home() / "metadata" / "gpds.db"


def envs_root() -> Path:
    return home() / "envs"


def runtimes_root() -> Path:
    return home() / "runtimes"


def shims_root() -> Path:
    return home() / "shims"


def manifests_root() -> Path:
    return home() / "manifests"


def bootstrap_path() -> Path:
    return home() / "bootstrap.py"


def ensure_dirs():
    for p in [
        home(),
        store_root(),
        blobs_root(),
        cache_root(),
        db_path().parent,
        envs_root(),
        runtimes_root(),
        shims_root(),
        manifests_root(),
    ]:
        Path(p).mkdir(parents=True, exist_ok=True)