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


def config_path() -> Path:
    return home() / "config.json"


def load_config() -> dict:
    import json
    p = config_path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config(updates: dict) -> Path:
    import json
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = load_config()
    data.update(updates)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def is_global_pip_enabled() -> bool:
    env_val = os.environ.get("GPDS_GLOBAL_PIP")
    if env_val == "1":
        return True
    if env_val == "0":
        return False
    return bool(load_config().get("global_pip", False))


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