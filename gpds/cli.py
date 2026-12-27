"""
GPDS Command Line Interface.
Supports full lifecycle management, dependency inspection,
hardware detection, package operations, and repair/diagnostics.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, db, environments, paths, project, store
from .hardware import get_hardware_profile
from .pep440 import SimpleSpecifierSet, canonicalize_name, parse_requirement

BACKUP_FILE = paths.home() / "backup_env.json"

_PS_HOOK_START = "# >>> GPDS npm shim >>>"
_PS_HOOK_END = "# <<< GPDS npm shim <<<"


def _backup_file() -> Path:
    return paths.home() / "backup_env.json"


def _get_user_env(name: str) -> str:
    """Reads a persistent user environment variable from Windows Registry or env."""
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ)
            try:
                val, _ = winreg.QueryValueEx(key, name)
            finally:
                winreg.CloseKey(key)
            return val or ""
        except Exception:
            return ""
    return os.environ.get(name, "")


def _broadcast_env_change():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 2, 1000, None)
        except Exception:
            pass


def _set_user_env(name: str, new_val: str, expand: bool = True) -> bool:
    """Sets or deletes a persistent user environment variable in Windows Registry."""
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE)
            try:
                if new_val:
                    reg_type = winreg.REG_EXPAND_SZ if expand else winreg.REG_SZ
                    winreg.SetValueEx(key, name, 0, reg_type, new_val)
                else:
                    try:
                        winreg.DeleteValue(key, name)
                    except FileNotFoundError:
                        pass
            finally:
                winreg.CloseKey(key)
            _broadcast_env_change()
            return True
        except Exception as e:
            print(f"Error setting registry {name}: {e}", file=sys.stderr)
            return False
    return True


def _get_user_pythonpath() -> str:
    """Reads current user PYTHONPATH from Windows Registry or environment."""
    return _get_user_env("PYTHONPATH")


def _set_user_pythonpath(new_val: str) -> bool:
    """Sets user PYTHONPATH in Windows Registry."""
    return _set_user_env("PYTHONPATH", new_val, expand=True)


def _get_user_path() -> str:
    return _get_user_env("Path")


def _set_user_path(new_val: str) -> bool:
    return _set_user_env("Path", new_val, expand=True)


def _gpds_npm_cache_path() -> str:
    return str(paths.cache_root() / "node" / "_npm")


def _backup_env_read() -> dict:
    bf = _backup_file()
    if bf.exists():
        try:
            data = json.loads(bf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _backup_env_update(defaults: dict) -> None:
    bf = _backup_file()
    data = _backup_env_read()
    changed = False
    for k, v in defaults.items():
        if k not in data:
            data[k] = v
            changed = True
    if changed or not bf.exists():
        try:
            bf.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"Warning: could not write backup: {e}")


def _ps_profile_paths():
    """Returns Windows PowerShell profile paths (handles OneDrive-redirected Documents)."""
    if os.name != "nt":
        return []
    docs = None
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('MyDocuments')"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            docs = Path(r.stdout.strip())
    except Exception:
        pass
    if not docs:
        docs = Path.home() / "Documents"
    profiles = [docs / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1"]
    pwsh_profile = docs / "PowerShell" / "Microsoft.PowerShell_profile.ps1"
    if pwsh_profile.parent.exists() or shutil.which("pwsh"):
        profiles.append(pwsh_profile)
    return profiles


def _ps_hook_block() -> str:
    return "\n".join([
        _PS_HOOK_START,
        "function npm {",
        "    if ($env:GPDS_DISABLE -eq '1' -or $env:GPDS_BYPASS_NPM_HOOK -eq '1') {",
        "        $realNpm = (Get-Command npm -CommandType Application,ExternalScript -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike '*\\GPDS\\shims\\*' } | Select-Object -First 1)",
        "        if ($realNpm) { & $realNpm.Source @args; return }",
        "    }",
        "    $gpdsHome = if ($env:GPDS_HOME) { $env:GPDS_HOME } elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'GPDS' } else { Join-Path $HOME 'GPDS' }",
        "    $shim = Join-Path $gpdsHome 'shims\\npm.ps1'",
        "    if (Test-Path $shim) {",
        "        & $shim @args",
        "    } else {",
        "        $realNpm = (Get-Command npm -CommandType Application,ExternalScript -ErrorAction SilentlyContinue | Where-Object { $_.Source -notlike '*\\GPDS\\shims\\*' } | Select-Object -First 1)",
        "        if ($realNpm) { & $realNpm.Source @args }",
        "    }",
        "}",
        _PS_HOOK_END,
    ])


def _strip_ps_hook_block(text: str) -> str:
    import re as _re
    pattern = _re.compile(
        r"(?ms)^" + _re.escape(_PS_HOOK_START) + r".*?" + _re.escape(_PS_HOOK_END) + r"[ \t]*\r?\n?"
    )
    return pattern.sub("", text)


def _install_ps_profile_hook(profile_paths=None):
    """Idempotently installs the GPDS npm hook block in PowerShell profile(s)."""
    targets = profile_paths if profile_paths is not None else _ps_profile_paths()
    block = _ps_hook_block()
    updated = []
    for prof in targets:
        try:
            prof = Path(prof)
            prof.parent.mkdir(parents=True, exist_ok=True)
            existing = prof.read_text(encoding="utf-8", errors="ignore") if prof.is_file() else ""
            cleaned = _strip_ps_hook_block(existing).rstrip()
            new_text = f"{cleaned}\n\n{block}\n" if cleaned else f"{block}\n"
            if existing != new_text:
                prof.write_text(new_text, encoding="utf-8")
            updated.append(prof)
        except Exception as e:
            print(f"Warning: could not update PowerShell profile {prof}: {e}")
    return updated


def _remove_ps_profile_hook(profile_paths=None):
    """Removes the GPDS npm hook block from PowerShell profile(s) without touching other content."""
    targets = profile_paths if profile_paths is not None else _ps_profile_paths()
    removed = []
    for prof in targets:
        try:
            prof = Path(prof)
            if not prof.is_file():
                continue
            existing = prof.read_text(encoding="utf-8", errors="ignore")
            if _PS_HOOK_START not in existing:
                continue
            cleaned = _strip_ps_hook_block(existing)
            prof.write_text(cleaned, encoding="utf-8")
            removed.append(prof)
        except Exception:
            pass
    return removed


def _is_ps_profile_hook_installed() -> bool:
    for prof in _ps_profile_paths():
        try:
            if prof.is_file() and _PS_HOOK_START in prof.read_text(encoding="utf-8", errors="ignore"):
                return True
        except Exception:
            continue
    return False


def _deploy_runtime_payload() -> Path:
    """Deploys sitecustomize.py and gpds/*.py into GPDS_HOME so global integration works standalone."""
    home = paths.home()
    pkg_src = Path(__file__).parent.resolve()

    bundled_sc = pkg_src / "sitecustomize.py"
    target_sc = home / "sitecustomize.py"
    if bundled_sc.exists():
        target_sc.write_text(bundled_sc.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        target_sc.write_text(
            "import os, sys\n"
            "h = os.environ.get('GPDS_HOME') or os.path.join(os.environ.get('LOCALAPPDATA', ''), 'GPDS')\n"
            "if h not in sys.path: sys.path.insert(0, h)\n"
            "try:\n    import gpds.bootstrap as _b; _b.activate()\nexcept Exception: pass\n",
            encoding="utf-8",
        )

    pkg_dst = (home / "gpds").resolve()
    if pkg_src != pkg_dst:
        pkg_dst.mkdir(parents=True, exist_ok=True)
        for py_file in pkg_src.glob("*.py"):
            shutil.copy2(str(py_file), str(pkg_dst / py_file.name))

    return target_sc


def _deploy_shims() -> Path:
    """Deploys project-aware pip and npm shims into GPDS_HOME/shims."""
    shims_dir = paths.shims_root()
    shims_dir.mkdir(parents=True, exist_ok=True)
    py_exe = sys.executable

    from . import node_store
    real_npm = node_store.find_real_npm() or "npm"

    if os.name == "nt":
        pip_shim = (
            "@echo off\r\n"
            "setlocal\r\n"
            "if \"%GPDS_DISABLE%\"==\"1\" goto :native_pip\r\n"
            "if \"%GPDS_BYPASS_HOOK%\"==\"1\" goto :native_pip\r\n"
            "if exist \"%CD%\\gpds.toml\" goto :gpds_pip\r\n"
            "if exist \"%CD%\\gpds.lock\" goto :gpds_pip\r\n"
            "if exist \"%CD%\\requirements.txt\" goto :gpds_pip\r\n"
            "if exist \"%CD%\\pyproject.toml\" goto :gpds_pip\r\n"
            f"\"{py_exe}\" -c \"import sys; from gpds.project import find_project_root; from gpds.paths import is_global_pip_enabled; sys.exit(0 if (find_project_root() or is_global_pip_enabled()) else 1)\" >nul 2>&1\r\n"
            "if %ERRORLEVEL%==0 goto :gpds_pip\r\n"
            ":native_pip\r\n"
            "set \"GPDS_BYPASS_HOOK=1\"\r\n"
            f"\"{py_exe}\" -m pip %*\r\n"
            "exit /b %ERRORLEVEL%\r\n"
            ":gpds_pip\r\n"
            f"\"{py_exe}\" -m gpds.cli pip %*\r\n"
            "exit /b %ERRORLEVEL%\r\n"
        )
        (shims_dir / "pip.cmd").write_text(pip_shim, encoding="utf-8")
        (shims_dir / "pip3.cmd").write_text(pip_shim, encoding="utf-8")
        py_shim = (
            "@echo off\r\n"
            f"\"{py_exe}\" -m gpds.cli run -- \"{py_exe}\" %*\r\n"
            "exit /b %ERRORLEVEL%\r\n"
        )
        (shims_dir / "gpds-python.cmd").write_text(py_shim, encoding="utf-8")

        npm_cmd_shim = (
            "@echo off\r\n"
            "setlocal\r\n"
            "if \"%GPDS_DISABLE%\"==\"1\" goto :real_npm\r\n"
            "if \"%GPDS_BYPASS_NPM_HOOK%\"==\"1\" goto :real_npm\r\n"
            "if not defined GPDS_HOME set \"GPDS_HOME=%LOCALAPPDATA%\\GPDS\"\r\n"
            "if defined PYTHONPATH (set \"PYTHONPATH=%GPDS_HOME%;%PYTHONPATH%\") else (set \"PYTHONPATH=%GPDS_HOME%\")\r\n"
            f"\"{py_exe}\" -m gpds.cli node npm %*\r\n"
            "exit /b %ERRORLEVEL%\r\n"
            ":real_npm\r\n"
            "set \"GPDS_BYPASS_NPM_HOOK=1\"\r\n"
            f"call \"{real_npm}\" %*\r\n"
            "exit /b %ERRORLEVEL%\r\n"
        )
        (shims_dir / "npm.cmd").write_text(npm_cmd_shim, encoding="utf-8")

        py_ps = py_exe.replace("'", "''")
        npm_ps = real_npm.replace("'", "''")
        npm_ps1_shim = (
            "if ($env:GPDS_DISABLE -eq '1' -or $env:GPDS_BYPASS_NPM_HOOK -eq '1') {\r\n"
            f"    & '{npm_ps}' @args\r\n"
            "    exit $LASTEXITCODE\r\n"
            "}\r\n"
            "$gpdsHome = if ($env:GPDS_HOME) { $env:GPDS_HOME } elseif ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'GPDS' } else { Join-Path $HOME 'GPDS' }\r\n"
            "$oldPP = $env:PYTHONPATH\r\n"
            "try {\r\n"
            "    $env:PYTHONPATH = if ($oldPP) { \"$gpdsHome;$oldPP\" } else { $gpdsHome }\r\n"
            f"    & '{py_ps}' -m gpds.cli node npm @args\r\n"
            "    $rc = $LASTEXITCODE\r\n"
            "} finally {\r\n"
            "    $env:PYTHONPATH = $oldPP\r\n"
            "}\r\n"
            "exit $rc\r\n"
        )
        (shims_dir / "npm.ps1").write_text(npm_ps1_shim, encoding="utf-8")
    else:
        npm_sh = (
            "#!/bin/sh\n"
            "if [ \"$GPDS_DISABLE\" = \"1\" ] || [ \"$GPDS_BYPASS_NPM_HOOK\" = \"1\" ]; then\n"
            f"  exec \"{real_npm}\" \"$@\"\n"
            "fi\n"
            "GPDS_HOME=\"${GPDS_HOME:-$HOME/GPDS}\"\n"
            "PYTHONPATH=\"$GPDS_HOME${PYTHONPATH:+:$PYTHONPATH}\"\n"
            "export PYTHONPATH\n"
            f"exec \"{py_exe}\" -m gpds.cli node npm \"$@\"\n"
        )
        p = shims_dir / "npm"
        p.write_text(npm_sh, encoding="utf-8")
        try:
            p.chmod(p.stat().st_mode | 0o755)
        except OSError:
            pass
    return shims_dir


def _configure_global_node_and_path(no_shell_hook: bool = False, no_global_pip: bool = False) -> None:
    """Configures user Path (shims), npm_config_cache, global pip mode, and PowerShell npm hook."""
    if os.environ.get("GPDS_NO_GLOBAL_ENV") == "1":
        return
    shims_str = str(paths.shims_root())
    npm_cache_str = _gpds_npm_cache_path()
    Path(npm_cache_str).mkdir(parents=True, exist_ok=True)

    current_path = _get_user_path()
    current_npm_cache = _get_user_env("npm_config_cache")
    _backup_env_update({
        "original_user_path": os.pathsep.join(
            [p.strip() for p in current_path.split(os.pathsep) if p.strip() and p.strip().lower() != shims_str.lower()]
        ),
        "original_npm_config_cache": "" if current_npm_cache.lower() == npm_cache_str.lower() else current_npm_cache,
    })

    if os.name == "nt":
        path_parts = [p.strip() for p in current_path.split(os.pathsep) if p.strip()]
        if not any(p.lower() == shims_str.lower() for p in path_parts):
            path_parts.insert(0, shims_str)
            if _set_user_path(os.pathsep.join(path_parts)):
                print(f"Prepended GPDS shims to user Path: {shims_str}")
        else:
            print(f"User Path already includes GPDS shims: {shims_str}")

        if current_npm_cache.lower() != npm_cache_str.lower():
            if _set_user_env("npm_config_cache", npm_cache_str, expand=False):
                print(f"Configured npm_config_cache -> {npm_cache_str}")
        else:
            print(f"npm_config_cache already configured: {npm_cache_str}")

        if not no_shell_hook:
            updated = _install_ps_profile_hook()
            if updated:
                print(f"Configured PowerShell npm hook: {', '.join(str(p) for p in updated)}")

    if not no_global_pip:
        paths.save_config({"global_pip": True})
        print(f"Enabled zero-init global pip routing in {paths.config_path()}")


def cmd_setup(args):
    """Initializes GPDS directories, installs hooks/shims, and configures persistent env integration."""
    print("=== GPDS Setup ===")
    paths.ensure_dirs()
    gph = str(paths.home())

    current_pp = _get_user_pythonpath()
    # Preserve pre-GPDS PYTHONPATH on repeated setup calls
    clean_parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip() and p.strip().lower() != gph.lower()]
    _backup_env_update({
        "original_pythonpath": os.pathsep.join(clean_parts),
        "gpds_home": gph,
    })

    target_sc = _deploy_runtime_payload()
    print(f"Deployed runtime & sitecustomize hook: {target_sc}")
    shims_dir = _deploy_shims()
    print(f"Deployed project-aware command shims: {shims_dir}")

    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip()]
    if not any(p.lower() == gph.lower() for p in parts):
        parts.append(gph)
        new_pp = os.pathsep.join(parts)
        if _set_user_pythonpath(new_pp):
            print(f"Configured persistent user PYTHONPATH with GPDS_HOME: {gph}")
        else:
            print("Failed to update registry. You can manually set PYTHONPATH to include GPDS_HOME.", file=sys.stderr)
            return 1
    else:
        print(f"PYTHONPATH already includes GPDS_HOME: {gph}")

    _configure_global_node_and_path(
        no_shell_hook=bool(getattr(args, "no_shell_hook", False)),
        no_global_pip=bool(getattr(args, "no_global_pip", False)),
    )

    db.connect().close()
    try:
        if getattr(args, "refresh", False):
            envs = environments.detect_environments(refresh=True)
        else:
            envs = environments.detect_environments()
        print(f"Environment registry ready ({len(envs)} interpreter(s)).")
    except Exception as e:
        print(f"Notice during environment scan: {e}")

    print("\nGPDS setup complete! Restart your terminals to apply global integration.")
    return 0


def cmd_status(args):
    """Displays comprehensive GPDS operational status and health summary."""
    gph = paths.home()
    print("=== GPDS Operational Status ===")
    print(f"GPDS Version:    {__version__}")
    print(f"GPDS Home:       {gph}")
    print(f"Store Path:      {paths.store_root()} (exists: {paths.store_root().exists()})")
    print(f"Database:        {paths.db_path()} (exists: {paths.db_path().exists()})")

    size_bytes = store.store_size_bytes()
    pkgs = db.list_packages()
    node_pkgs = db.list_node_packages()
    envs = db.list_envs()
    print(
        f"Storage Usage:   {size_bytes / (1024 * 1024):.2f} MB "
        f"({len(pkgs)} Python package(s), {len(node_pkgs)} Node package(s), {len(envs)} environment(s))"
    )

    user_pp = _get_user_pythonpath()
    in_reg = str(gph).lower() in [p.strip().lower() for p in user_pp.split(os.pathsep) if p.strip()]
    in_env = str(gph).lower() in [p.strip().lower() for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p.strip()]
    print(f"PYTHONPATH (Registry): {'ACTIVE' if in_reg else 'NOT CONFIGURED'}")
    print(f"PYTHONPATH (Session):  {'ACTIVE' if in_env else 'NOT CONFIGURED'}")
    shims_str = str(paths.shims_root()).lower()
    in_path = any(p.strip().lower() == shims_str for p in _get_user_path().split(os.pathsep) if p.strip())
    npm_cache = _get_user_env("npm_config_cache")
    print(f"Shims (User Path):     {'ACTIVE' if in_path else 'NOT CONFIGURED'}")
    print(f"npm_config_cache:      {npm_cache or 'DEFAULT (not redirected)'}")
    if os.name == "nt":
        print(f"PowerShell npm hook:   {'ACTIVE' if _is_ps_profile_hook_installed() else 'NOT CONFIGURED'}")
    print(f"Global pip routing:    {'ACTIVE (zero-init)' if paths.is_global_pip_enabled() else 'PROJECT-ONLY'}")

    profile = get_hardware_profile()
    gpu = profile["gpu"]
    if gpu["has_gpu"]:
        print(f"GPU Hardware:    {gpu['gpu_name']} (Driver: {gpu['driver_version']}, Max CUDA: {gpu['max_cuda_version']})")
    else:
        print("GPU Hardware:    No NVIDIA GPU detected (CPU mode active)")
    tk = profile["cuda_toolkit"]
    if tk["installed"]:
        print(f"CUDA Toolkit:    Installed ({tk['version'] or 'detected at ' + tk['cuda_path']})")

    print(f"Current Python:  {sys.executable} (version {sys.version.split()[0]})")
    return 0


def cmd_doctor(args):
    """Runs a complete diagnostic suite and outputs a structured health report."""
    print("=== Running GPDS Doctor Diagnostics ===\n")
    all_ok = True
    full = bool(getattr(args, "full", False))

    for name, p in [("Home", paths.home()), ("Store", paths.store_root()), ("Cache", paths.cache_root()), ("Database Dir", paths.db_path().parent)]:
        if p.exists():
            print(f"[PASS] {name} directory exists: {p}")
        else:
            print(f"[FAIL] {name} directory missing: {p}")
            all_ok = False

    try:
        conn = db.connect()
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        if integrity == "ok":
            print("[PASS] SQLite metadata database integrity: OK")
        else:
            print(f"[FAIL] SQLite database corruption: {integrity}")
            all_ok = False
    except Exception as e:
        print(f"[FAIL] SQLite connection error: {e}")
        all_ok = False

    try:
        package_rows = db.list_packages()
        mode = "full re-hash" if full else "incremental"
        print(f"[ .. ] Verifying {len(package_rows)} stored packages ({mode})...", flush=True)
        stats = {}
        started = time.perf_counter()
        issues = store.verify_store(full=full, stats=stats)
        elapsed = time.perf_counter() - started
        if not issues:
            print(
                f"[PASS] All {len(package_rows)} package files verified on disk "
                f"({stats.get('hashed', 0)} hashed, {stats.get('reused', 0)} unchanged, {elapsed:.2f}s)."
            )
        else:
            print(f"[FAIL] Found {len(issues)} package verification problem(s):")
            for iss in issues:
                print(f"       - {iss[0]} {iss[1]} [{iss[2]}]: {iss[3]}")
            all_ok = False
    except Exception as e:
        print(f"[FAIL] Package verification failed: {e}")
        all_ok = False

    sc = paths.home() / "sitecustomize.py"
    rt_init = paths.home() / "gpds" / "__init__.py"
    if sc.exists() and sc.stat().st_size > 0 and rt_init.exists():
        print(f"[PASS] sitecustomize.py & runtime installed: {sc}")
    else:
        print(f"[FAIL] sitecustomize.py or runtime missing under: {paths.home()}")
        all_ok = False

    user_pp = _get_user_pythonpath()
    if str(paths.home()).lower() in [p.strip().lower() for p in user_pp.split(os.pathsep) if p.strip()]:
        print("[PASS] Persistent user PYTHONPATH configured correctly.")
    else:
        print("[WARN] Persistent user PYTHONPATH does not contain GPDS_HOME. Run 'gpds repair'.")

    uv_path = shutil.which("uv")
    if uv_path:
        print(f"[PASS] Fast package backend (uv) found: {uv_path}")
    else:
        print("[WARN] 'uv' not found in PATH. Package installations fall back to python -m pip.")

    from . import node_store
    node_rows = db.list_node_packages()
    if node_rows:
        n_stats = {}
        n_issues = node_store.verify_store(full=full, stats=n_stats)
        if not n_issues:
            print(
                f"[PASS] All {len(node_rows)} Node package(s) verified on disk "
                f"({n_stats.get('hashed', 0)} hashed, {n_stats.get('reused', 0)} unchanged)."
            )
        else:
            print(f"[FAIL] Found {len(n_issues)} Node package verification problem(s):")
            for iss in n_issues:
                print(f"       - {iss[0]}@{iss[1]}: {iss[3]}")
            all_ok = False
    else:
        print("[INFO] Node store is empty (no npm packages stored yet).")

    real_npm = node_store.find_real_npm()
    if real_npm:
        print(f"[PASS] Node/npm found: {real_npm}")
        npm_cache = _get_user_env("npm_config_cache")
        if npm_cache and npm_cache.lower() == _gpds_npm_cache_path().lower():
            print(f"[PASS] npm_config_cache redirected to GPDS: {npm_cache}")
        else:
            print("[WARN] npm_config_cache is not pointed at GPDS. Run 'gpds repair'.")
        if os.name == "nt":
            if (paths.shims_root() / "npm.cmd").is_file() and (paths.shims_root() / "npm.ps1").is_file():
                print(f"[PASS] npm shims deployed in: {paths.shims_root()}")
            else:
                print("[WARN] npm shims missing. Run 'gpds repair'.")
            if _is_ps_profile_hook_installed():
                print("[PASS] PowerShell npm hook installed.")
            else:
                print("[WARN] PowerShell npm hook not installed. Run 'gpds repair'.")
    else:
        print("[INFO] npm not found on PATH (Node.js integration inactive until Node is installed).")

    if paths.is_global_pip_enabled():
        print("[PASS] Zero-init global pip routing: ACTIVE")
    else:
        print("[INFO] Global pip routing: project-only (run 'gpds setup' to enable everywhere)")

    prof = get_hardware_profile(refresh=full)
    if prof["gpu"]["has_gpu"]:
        print(f"[PASS] NVIDIA GPU acceleration: {prof['gpu']['gpu_name']}")
    else:
        print("[INFO] Running in CPU-only mode (No NVIDIA GPU detected).")

    print("\nDoctor check completed.")
    return 0 if all_ok else 1


def cmd_repair(args):
    """Repairs broken directories, corrupt DB, stale temp files, hooks, and persistent PYTHONPATH."""
    print("=== GPDS Repair ===")
    paths.ensure_dirs()
    gph = str(paths.home())

    db.repair_database()
    print("Database integrity validated and repaired.")

    cleaned = store.cleanup_incomplete()
    if cleaned:
        print(f"Cleaned {cleaned} incomplete staging/temp directory(s).")

    target_sc = _deploy_runtime_payload()
    print(f"Repaired runtime & sitecustomize hook: {target_sc}")
    _deploy_shims()

    current_pp = _get_user_pythonpath()
    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip()]
    if not any(p.lower() == gph.lower() for p in parts):
        parts.append(gph)
        new_pp = os.pathsep.join(parts)
        _set_user_pythonpath(new_pp)
        print(f"Repaired user PYTHONPATH in Windows Registry: {new_pp}")
    else:
        print("PYTHONPATH already valid in registry.")

    _configure_global_node_and_path(no_shell_hook=False)

    print("Repair finished successfully.")
    return 0


def cmd_disable(args):
    """Temporarily disables GPDS hooks without deleting store files."""
    print("=== GPDS Disable ===")
    gph = str(paths.home())
    current_pp = _get_user_pythonpath()
    parts = [p.strip() for p in current_pp.split(os.pathsep) if p.strip() and p.strip().lower() != gph.lower()]
    new_pp = os.pathsep.join(parts)
    if not _set_user_pythonpath(new_pp):
        print("Failed to update registry.", file=sys.stderr)
        return 1
    print("Removed GPDS_HOME from user PYTHONPATH.")

    if os.environ.get("GPDS_NO_GLOBAL_ENV") != "1":
        paths.save_config({"global_pip": False})
        shims_str = str(paths.shims_root())
        path_parts = [p.strip() for p in _get_user_path().split(os.pathsep) if p.strip() and p.strip().lower() != shims_str.lower()]
        _set_user_path(os.pathsep.join(path_parts))
        if _get_user_env("npm_config_cache").lower() == _gpds_npm_cache_path().lower():
            _set_user_env("npm_config_cache", "")
        if os.name == "nt":
            _remove_ps_profile_hook()
        print("Disabled GPDS shims, npm_config_cache redirection, and PowerShell npm hook.")

    print("GPDS is now disabled in new terminal sessions. Run 'gpds repair' or 'gpds setup' to re-enable.")
    return 0


def cmd_uninstall(args):
    """Uninstalls packages or performs complete removal of GPDS integration."""
    if args.all:
        print("=== GPDS Complete Uninstallation ===")
        bf = _backup_file()
        if bf.exists():
            try:
                data = _backup_env_read()
                orig = data.get("original_pythonpath", "")
                _set_user_pythonpath(orig)
                print(f"Restored original user PYTHONPATH: '{orig}'")
                if os.environ.get("GPDS_NO_GLOBAL_ENV") != "1":
                    paths.save_config({"global_pip": False})
                    if "original_user_path" in data:
                        _set_user_path(data.get("original_user_path", ""))
                        print("Restored original user Path.")
                    if "original_npm_config_cache" in data:
                        _set_user_env("npm_config_cache", data.get("original_npm_config_cache", ""), expand=False)
                        print("Restored original npm_config_cache.")
                    if os.name == "nt":
                        _remove_ps_profile_hook()
                        print("Removed PowerShell npm hook.")
                bf.unlink(missing_ok=True)
            except Exception as e:
                print(f"Could not restore backup: {e}")
                cmd_disable(args)
        else:
            cmd_disable(args)

        for e in db.list_envs():
            try:
                environments.unintegrate(e[1])
                print(f"Unintegrated from: {e[1]}")
            except Exception:
                pass

        sc = paths.home() / "sitecustomize.py"
        if sc.exists():
            sc.unlink()

        if getattr(args, "purge", False):
            print("Purging all package store files and metadata...")
            shutil.rmtree(paths.home(), ignore_errors=True)
            print("GPDS data completely removed.")
        else:
            print(f"GPDS disabled. Package store files preserved at: {paths.home()} (use --purge to delete files)")
        return 0

    if not args.spec:
        print("Error: Specify a package to uninstall (e.g. 'gpds uninstall numpy==1.26.4') or use '--all'.", file=sys.stderr)
        return 1

    parsed_name, _, spec_set, _ = parse_requirement(args.spec)
    if not parsed_name:
        print(f"Error: Invalid package specification '{args.spec}'.", file=sys.stderr)
        return 1

    build_filter = args.build
    matching = db.list_packages(parsed_name)
    if not matching:
        print(f"Package '{parsed_name}' is not installed in the Global Store.", file=sys.stderr)
        return 1

    target_records = [
        r for r in matching
        if (not spec_set or spec_set.contains(str(r[1])))
        and (build_filter is None or r[2] == build_filter)
    ]
    if not target_records:
        print(f"No stored package found matching '{args.spec}' [build={build_filter or 'any'}].", file=sys.stderr)
        return 1

    had_refusal = False
    for rec in target_records:
        p_name, p_ver, p_build, p_path = rec[0], rec[1], rec[2], rec[3]
        rc = db.reference_count(p_name, p_ver, p_build)
        if rc > 0 and not getattr(args, "force", False):
            print(f"Refused: {p_name} {p_ver} [{p_build}] is referenced by {rc} active environment(s). Use --force to override.", file=sys.stderr)
            had_refusal = True
            continue

        try:
            for e in db.list_envs():
                if e[3]:
                    store.remove_script_shims(p_path, store.scripts_dir_for_prefix(e[3]))
        except Exception:
            pass
        try:
            store.remove_package_safe(p_name, p_ver, p_build, p_path, force=bool(getattr(args, "force", False)))
            print(f"Removed {p_name} {p_ver} [{p_build}] from Global Store.")
        except Exception as exc:
            print(f"Error removing {p_name} {p_ver} [{p_build}]: {exc}", file=sys.stderr)
            had_refusal = True
    return 1 if had_refusal else 0


def _split_npm_args(raw_args):
    """Splits npm subcommand arguments into (flags, positional_specs)."""
    value_flags = {
        "--prefix", "--registry", "--cache", "--loglevel", "--tag",
        "--omit", "--include", "--workspace", "-w", "--userconfig", "--os", "--cpu", "--libc",
    }
    flags = []
    specs = []
    i = 0
    while i < len(raw_args):
        a = raw_args[i]
        if a == "--":
            specs.extend(raw_args[i + 1:])
            break
        if a in value_flags and i + 1 < len(raw_args):
            flags.extend([a, raw_args[i + 1]])
            i += 2
            continue
        if a.startswith("-"):
            flags.append(a)
        else:
            specs.append(a)
        i += 1
    return flags, specs


def _is_unsupported_npm_spec(spec: str) -> bool:
    low = spec.lower()
    if any(low.startswith(p) for p in ("git+", "git:", "http://", "https://", "file:", "github:", "gitlab:", "bitbucket:", "link:")):
        return True
    if spec in (".", "..") or "\\" in spec:
        return True
    if "/" in spec:
        # Scoped package names like @scope/pkg or @scope/pkg@1.0.0 are valid registry specs.
        if spec.startswith("@") and spec.count("/") == 1 and ".." not in spec and ":" not in spec:
            return False
        return True
    return False


def _print_node_install_result(result: dict) -> None:
    if result.get("mode") == "npm-fallback":
        return
    total = len(result["downloaded"]) + len(result["reused"])
    print(f"GPDS node: materialized {total} package(s) in {result['mode']} mode -> {result['project']}")
    for label in ("downloaded", "reused"):
        if result[label]:
            preview = ", ".join(result[label][:20])
            suffix = f" (+{len(result[label]) - 20} more)" if len(result[label]) > 20 else ""
            print(f"  {label} ({len(result[label])}): {preview}{suffix}")
    if result["bins"]:
        print(f"  bins: {', '.join(result['bins'])}")


def cmd_node_install(args):
    """Installs npm dependencies into the GPDS Node store and materializes node_modules."""
    try:
        from . import node_store

        project_dir = Path(args.project) if getattr(args, "project", None) else Path.cwd()
        result = node_store.install_project(
            project_dir,
            specs=args.specs or None,
            fallback_npm=bool(getattr(args, "fallback_npm", False)),
        )
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    _print_node_install_result(result)
    return 0


def cmd_node_npm(args):
    """Transparent npm wrapper invoked by GPDS npm shims."""
    from . import node_store

    npm_args = list(args.npm_args or [])
    if npm_args and npm_args[0] == "--":
        npm_args = npm_args[1:]
    if not npm_args or npm_args[0].startswith("-"):
        try:
            return node_store.run_real_npm(npm_args, cwd=Path.cwd(), capture=False).returncode
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1

    subcmd = npm_args[0].lower()
    rest = npm_args[1:]
    flags, specs = _split_npm_args(rest)

    passthrough_flags = {
        "-g", "--global", "--dry-run", "-w", "--workspace", "--workspaces",
        "--help", "-h", "--version", "-v", "--json", "--parseable",
        "--prefix", "--omit", "--only", "--production", "--include",
    }
    has_passthrough = any(
        f in passthrough_flags or f.startswith(("--workspace=", "--prefix=", "--omit=", "--only=", "--include="))
        for f in flags
    )

    if subcmd in ("install", "i", "add", "ci") and not has_passthrough:
        cwd = Path.cwd()
        has_manifest = (cwd / "package.json").is_file() or (cwd / "package-lock.json").is_file()
        if (specs or has_manifest) and not any(_is_unsupported_npm_spec(s) for s in specs):
            if subcmd == "ci" and not (cwd / "package-lock.json").is_file():
                try:
                    return node_store.run_real_npm(npm_args, cwd=cwd, capture=False).returncode
                except Exception as e:
                    print(f"Error: {e}", file=sys.stderr)
                    return 1
            try:
                result = node_store.install_project(
                    cwd,
                    specs=None if subcmd == "ci" else (specs or None),
                    npm_flags=flags or None,
                    allow_empty=(subcmd != "ci"),
                    fallback_npm=True,
                )
                _print_node_install_result(result)
                return 0
            except Exception as e:
                print(f"GPDS node error: {e}", file=sys.stderr)
                return 1

    if subcmd in ("uninstall", "un", "remove", "rm", "r") and not has_passthrough:
        cwd = Path.cwd()
        marker = cwd / "node_modules" / node_store.MARKER_NAME
        if specs and (cwd / "package-lock.json").is_file() and marker.is_file():
            try:
                result = node_store.uninstall_project(cwd, specs, npm_flags=flags or None)
                _print_node_install_result(result)
                return 0
            except Exception as e:
                print(f"GPDS node uninstall error: {e}", file=sys.stderr)
                return 1

    try:
        return node_store.run_real_npm(npm_args, cwd=Path.cwd(), capture=False).returncode
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_node_list(args):
    """Lists packages stored in the GPDS Node store."""
    from . import node_store

    rows = node_store.list_packages(getattr(args, "name", None))
    if not rows:
        print("No Node packages found in Global Store.")
        return 0
    for item in rows:
        sz_str = f" {item['size_bytes'] / 1024:.1f}KB" if item["size_bytes"] else ""
        print(f"{item['name']}@{item['version']} refs={item['refs']}{sz_str} {item['store_path']}")
    return 0


def cmd_node_uninstall(args):
    """Uninstalls a Node package from a project (--project) or from the global Node store."""
    from . import node_store

    spec = args.spec
    if getattr(args, "project", None):
        try:
            res = node_store.uninstall_project(Path(args.project), [spec])
            _print_node_install_result(res)
            return 0
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1

    name, ver = node_store.parse_node_spec(spec)
    if not name:
        print(f"Error: Invalid Node package spec '{spec}'.", file=sys.stderr)
        return 1
    removed, refused = node_store.remove_package_safe(
        name, version=ver, force=bool(getattr(args, "force", False))
    )
    if not removed and not refused:
        print(f"Node package '{spec}' is not installed in the Global Store.", file=sys.stderr)
        return 1
    for p_name, p_ver, _p_int in removed:
        print(f"Removed {p_name}@{p_ver} from Node store.")
    for p_name, p_ver, _p_int, rc in refused:
        print(f"Refused: {p_name}@{p_ver} is referenced by {rc} project(s). Use --force to override.", file=sys.stderr)
    return 1 if refused else 0


def cmd_node_prune(args):
    """Deletes unreferenced packages from the GPDS Node store."""
    from . import node_store

    pruned = node_store.prune_unreferenced(dry_run=bool(args.dry_run))
    if not pruned:
        print("No unreferenced Node packages to prune.")
        return 0
    total_freed = sum(p[3] for p in pruned)
    for name, ver, _int, sz in pruned:
        status = "Would remove" if args.dry_run else "Removed"
        print(f"{status}: {name}@{ver} ({sz / 1024:.1f} KB)")
    print(f"Total Node space {'reclaimable' if args.dry_run else 'freed'}: {total_freed / (1024 * 1024):.2f} MB")
    return 0


def cmd_node_verify(args):
    """Verifies Node packages in the GPDS store."""
    from . import node_store

    full = bool(getattr(args, "full", False))
    stats = {}
    started = time.perf_counter()
    bad = node_store.verify_store(full=full, stats=stats)
    elapsed = time.perf_counter() - started
    if not bad:
        mode = "full" if full else "incremental"
        print(
            f"All {stats.get('total', 0)} stored Node package(s) verified successfully "
            f"({mode}: {stats.get('hashed', 0)} hashed, {stats.get('reused', 0)} unchanged, {elapsed:.2f}s)."
        )
        return 0
    for b in bad:
        print("NODE INTEGRITY ISSUE:", b)
    return 1


def cmd_node_storage(args):
    """Displays storage usage and sharing analytics for the GPDS Node store."""
    a = db.get_node_storage_analytics()
    mb = 1024 * 1024
    print("=== GPDS Node Store Report ===")
    print(f"Stored Node Packages:          {a['package_count']}")
    print(f"Total Node Store Size:         {a['total_bytes'] / mb:.2f} MB")
    print(f"Unique Package Storage:        {a['unique_bytes'] / mb:.2f} MB")
    print(f"Shared Package Storage:        {a['shared_bytes'] / mb:.2f} MB")
    print(f"Duplicate Storage Avoided:     {a['duplicate_avoided_bytes'] / mb:.2f} MB")
    print(f"Unused Packages:               {len(a['unused_packages'])}")
    print(f"Potential Space Recoverable:   {a['reclaimable_bytes'] / mb:.2f} MB")
    if a["by_version"]:
        print("\nNode Packages:")
        for item in a["by_version"]:
            print(f"  {item['name']}@{item['version']}: {item['size_bytes'] / 1024:.1f} KB (projects={item['project_refs']})")
    if a["projects"]:
        print("\nProjects Referencing Node Store:")
        for _pid, root_p, pname, cnt in a["projects"]:
            print(f"  {pname} ({root_p}): {cnt} package reference(s)")
    return 0


def cmd_node_cache(args):
    """Displays Node tarball and npm cache usage."""
    from . import node_store

    nc = node_store.node_cache_dir()
    files = [p for p in nc.rglob("*") if p.is_file()]
    tarballs = [p for p in files if p.suffix in (".tgz", ".gz")]
    total = sum(p.stat().st_size for p in files)
    print(f"Node Cache Root: {nc}")
    print(f"Total Files:     {len(files)} ({len(tarballs)} tarball(s))")
    print(f"Total Size:      {total / (1024 * 1024):.2f} MB")
    return 0


def cmd_install_repo(args):
    """Auto-detects Python and Node manifests in a repo directory and installs both via GPDS."""
    target = Path(getattr(args, "path", None) or Path.cwd()).resolve()
    if not target.is_dir():
        print(f"Error: directory does not exist: {target}", file=sys.stderr)
        return 1

    py_only = bool(getattr(args, "python_only", False))
    node_only = bool(getattr(args, "node_only", False))
    do_py = not node_only
    do_node = not py_only

    from . import bootstrap, node_store

    py_specs = []
    py_cons = []
    build_pref = None
    has_py_manifest = False

    if do_py:
        toml_data = project.load_gpds_toml(target)
        if toml_data:
            has_py_manifest = True
            t_reqs, t_cons, build_pref = project.toml_dependencies_to_specs(toml_data)
            py_specs.extend(t_reqs)
            py_cons.extend(t_cons)
        for fname in ("requirements.txt", "pyproject.toml"):
            fp = target / fname
            if not fp.is_file():
                continue
            text = bootstrap._clean_text(fp.read_text(encoding="utf-8", errors="ignore"))
            if fname == "requirements.txt":
                has_py_manifest = True
                py_specs.extend(bootstrap.parse_requirements_text(text))
            else:
                parsed = bootstrap._parse_pyproject_dependencies(text)
                if parsed:
                    has_py_manifest = True
                    py_specs.extend(parsed)
        cf = target / "constraints.txt"
        if cf.is_file():
            py_cons.extend(bootstrap.parse_requirements_text(bootstrap._clean_text(cf.read_text(encoding="utf-8", errors="ignore"))))

    has_node_manifest = do_node and ((target / "package-lock.json").is_file() or (target / "package.json").is_file())
    if not has_py_manifest and not has_node_manifest:
        print(f"No Python (requirements.txt/pyproject.toml/gpds.toml) or Node (package.json/package-lock.json) manifests found in {target}.")
        return 0

    rc = 0
    if has_py_manifest:
        if py_specs:
            print(f"=== GPDS Python Install ({len(py_specs)} spec(s)) -> {target} ===")
            import tempfile
            tmp_constraint = None
            try:
                cfiles = None
                cf = target / "constraints.txt"
                if py_cons:
                    tf = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
                    tf.write("\n".join(py_cons) + "\n")
                    tf.close()
                    tmp_constraint = Path(tf.name)
                    cfiles = [str(tmp_constraint)]
                elif cf.is_file():
                    cfiles = [str(cf)]
                rec = store.install(
                    spec=py_specs,
                    python=sys.executable,
                    build=build_pref or "default",
                    constraint_files=cfiles,
                )
                all_items = rec.get("installed_all", [rec])
                mtype = "gpds.toml" if (target / "gpds.toml").is_file() else "requirements"
                db.bind_project_packages_batch(str(target), all_items, manifest_type=mtype)
                env_id = db.resolve_env_id(sys.executable)
                db.upsert_env({
                    "id": env_id,
                    "python": sys.executable,
                    "version": sys.version.split()[0],
                    "prefix": sys.prefix,
                    "site_packages": "",
                })
                scripts_dir = store.scripts_dir_for_prefix(sys.prefix)
                for item in all_items:
                    try:
                        store.install_script_shims(item["store_path"], scripts_dir)
                    except Exception:
                        pass
                print(f"GPDS Python: installed/reused {len(all_items)} package(s) -> {target}")
            except Exception as e:
                print(f"GPDS Python install error: {e}", file=sys.stderr)
                rc = 1
            finally:
                if tmp_constraint is not None:
                    tmp_constraint.unlink(missing_ok=True)
        else:
            print("GPDS Python: manifest found, no dependencies declared.")

    if has_node_manifest:
        print(f"=== GPDS Node Install -> {target} ===")
        try:
            result = node_store.install_project(target, fallback_npm=True, allow_empty=True)
            _print_node_install_result(result)
        except Exception as e:
            print(f"GPDS Node install error: {e}", file=sys.stderr)
            rc = 1

    return rc


def cmd_install(args):
    """Installs a package into the Global Store."""
    try:
        from . import environments as _envs
        # Default to the current interpreter: an explicit `gpds install` is
        # an intentional GPDS action, so it must bind the invoking env.
        # (`_resolve_target_python(None)` already returns sys.executable.)
        _target_python = _envs._resolve_target_python(args.python)
        rec = store.install(
            spec=args.spec,
            python=_target_python,
            build=args.build,
            index_url=getattr(args, "index_url", None),
            extra_index_url=args.extra_index_url,
            constraint_files=getattr(args, "constraint", None),
            no_deps=args.no_deps,
            offline=bool(getattr(args, "offline", False)),
        )
        print(f"Installed {rec['name']} {rec['version']} [{rec.get('build', args.build)}] -> {rec['store_path']}")

        from . import environments, db
        info = environments.probe_python(_target_python)
        if info:
            exe = info["executable"]
            env_id = db.resolve_env_id(exe)
            db.upsert_env({
                "id": env_id,
                "python": exe,
                "version": info["version"],
                "prefix": info["prefix"],
                "site_packages": info["site_packages"],
            })
            db.bind_env_packages_batch(env_id, rec.get("installed_all", [rec]))
            scripts_dir = store.scripts_dir_for_prefix(info["prefix"])
            for item in rec.get("installed_all", [rec]):
                try:
                    store.install_script_shims(item["store_path"], scripts_dir)
                except Exception as exc:
                    print(f"Warning: could not install console scripts for {item['name']}: {exc}", file=sys.stderr)

        proj_root = project.find_project_root() if getattr(args, "project", False) or (Path.cwd() / "gpds.toml").is_file() else None
        if proj_root is not None:
            all_items = rec.get("installed_all", [rec])
            manifest_type = "gpds.toml" if (proj_root / "gpds.toml").is_file() else "requirements"
            db.bind_project_packages_batch(str(proj_root), all_items, manifest_type=manifest_type)
            if (proj_root / "gpds.toml").is_file():
                project.update_toml_dependency(proj_root, rec["name"], f"=={rec['version']}")
        return 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def cmd_update(args):
    """Updates a package or installs newest version into Global Store."""
    print(f"Updating '{args.spec}' in Global Store...")
    try:
        from . import environments as _envs

        _target_python = _envs._resolve_target_python(args.python)
        rec = store.install(spec=args.spec, python=_target_python, build=args.build)
        print(f"Updated {rec['name']} to version {rec['version']} [{rec['build']}] -> {rec['store_path']}")
        info = environments.probe_python(_target_python)
        if info:
            exe = info["executable"]
            env_id = db.resolve_env_id(exe)
            db.upsert_env({
                "id": env_id,
                "python": exe,
                "version": info["version"],
                "prefix": info["prefix"],
                "site_packages": info["site_packages"],
            })
            db.bind_env_packages_batch(env_id, rec.get("installed_all", [rec]))
            scripts_dir = store.scripts_dir_for_prefix(info["prefix"])
            for item in rec.get("installed_all", [rec]):
                try:
                    store.install_script_shims(item["store_path"], scripts_dir)
                except Exception as exc:
                    print(f"Warning: could not install console scripts for {item['name']}: {exc}", file=sys.stderr)
        return 0
    except Exception as e:
        print(f"Error updating '{args.spec}': {e}", file=sys.stderr)
        return 1


def cmd_list(args):
    """Lists packages stored in the Global Store."""
    rows = db.get_package_details(args.name)
    if not rows:
        print("No packages found in Global Store.")
        return 0
    ref_counts = db.get_reference_counts_map()
    for r in rows:
        name, ver, bld, sp = r[0], r[1], r[2], r[3]
        sz = r[10]
        rc = ref_counts.get((name, ver, bld), 0)
        sz_str = f" {sz / 1024:.1f}KB" if sz is not None else ""
        print(f"{name} {ver} [{bld}] refs={rc}{sz_str} {sp}")
    return 0


def cmd_environments(args):
    """Lists detected and registered Python environments."""
    if getattr(args, "refresh", False):
        envs = environments.detect_environments(refresh=True)
    else:
        envs = environments.detect_environments()
    if not envs:
        print("No environments detected.")
        return 0
    for e in envs:
        site_packages = e.get("site_packages") or ""
        integrated = bool(site_packages) and (Path(site_packages) / "gpds.pth").exists()
        status = "Integrated (.pth)" if integrated else "Available"
        print(f"{e['python']}  {e['version']}  [{status}]")
    return 0


def cmd_integrate(args):
    """Integrates GPDS into a target virtual environment or Python installation."""
    try:
        py, sp = environments.integrate(args.target)
        print(f"Integrated GPDS into {py}")
        print(f"site-packages: {sp}")
        if getattr(args, "from_global", False):
            bound, skipped = environments.bind_env_from_global(args.target or py)
            print(f"Bound {bound} compatible global GPDS package(s) into environment (zero downloads).")
            if skipped:
                print(f"Skipped {len(skipped)} incompatible package(s): {', '.join(skipped[:10])}")
        return 0
    except Exception as e:
        print(f"Error integrating environment: {e}", file=sys.stderr)
        return 1


def cmd_venv(args):
    """Creates (if missing) and GPDS-integrates a venv, optionally reusing global GPDS packages."""
    try:
        info = environments.create_integrated_venv(
            args.path,
            python=getattr(args, "python", None),
            from_global=bool(getattr(args, "from_global", False)),
        )
        action = "Created and integrated" if info["created"] else "Integrated existing"
        print(f"{action} GPDS venv: {info['venv']}")
        print(f"  python:        {info['python']}")
        print(f"  site-packages: {info['site_packages']}")
        if getattr(args, "from_global", False):
            print(f"  reused global: {info['bound']} compatible package(s) (zero downloads/copies)")
            if info["skipped"]:
                print(f"  skipped:       {', '.join(info['skipped'][:10])}")
        return 0
    except Exception as e:
        print(f"Error setting up GPDS venv: {e}", file=sys.stderr)
        return 1


def cmd_inspect(args):
    """Inspects active Python interpreter and resolved dependency routing for current directory."""
    print("Python Interpreter: ", sys.executable)
    print("Python Version:     ", sys.version.split()[0])
    from . import bootstrap, resolver
    reqs = bootstrap.scan_project_requirements()
    constraints = bootstrap.scan_project_constraints()
    env_reqs = bootstrap.load_env_bound_packages(sys.executable)
    print("Project Requirements:    ", reqs if reqs else "(None detected in cwd)")
    if constraints:
        print("Project Constraints:     ", constraints)
    print("Environment Bindings:    ", env_reqs if env_reqs else "(None)")

    store_pkgs = bootstrap.load_store_packages()
    res = resolver.resolve(reqs, store_pkgs, fallback_specs=env_reqs, constraint_specs=constraints)
    print(f"Resolved Store Packages ({len(res.resolved_paths)}):")
    for pkg_name, (ver, bld, sp) in res.selected.items():
        print(f"  -> {pkg_name}=={ver} [{bld}] ({sp})")
    if res.cycles:
        print(f"Circular Dependencies ({len(res.cycles)}):")
        for cyc in res.cycles:
            print(f"  ~ {' -> '.join(cyc)}")
    if res.missing:
        print(f"Missing Store Packages ({len(res.missing)}):")
        for m in res.missing:
            print(f"  ? {m}")
    if res.runtime_warnings:
        print(f"Runtime Isolation Warnings ({len(res.runtime_warnings)}):")
        for w in res.runtime_warnings:
            print(f"  ! {w}")
    if res.conflicts:
        print(f"Dependency Conflicts ({len(res.conflicts)}):")
        for c in res.conflicts:
            print(f"  ! {c}")
        return 1
    return 0


def _resolve_for_cli(specs, constraints, build_pref=None):
    from . import bootstrap, resolver
    proj_reqs = list(specs) if specs else bootstrap.scan_project_requirements()
    proj_cons = list(constraints) if constraints else bootstrap.scan_project_constraints()
    env_reqs = [] if specs else bootstrap.load_env_bound_packages(sys.executable)
    store_pkgs = bootstrap.load_store_packages()
    return proj_reqs, resolver.resolve(
        proj_reqs,
        store_pkgs,
        fallback_specs=env_reqs,
        constraint_specs=proj_cons,
        build_preference=build_pref,
    )


def cmd_resolve(args):
    """Dry-run dependency resolution for project or explicit specs."""
    reqs, res = _resolve_for_cli(args.specs, getattr(args, "constraint", None), getattr(args, "build", None))
    if getattr(args, "json", False):
        payload = {
            "requirements": reqs,
            "selected": {k: {"version": str(v[0]), "build": v[1], "store_path": v[2]} for k, v in res.selected.items()},
            "missing": res.missing,
            "conflicts": res.conflicts,
            "cycles": res.cycles,
            "runtime_warnings": res.runtime_warnings,
        }
        print(json.dumps(payload, indent=2))
        return 1 if res.conflicts else 0

    print("=== GPDS Dependency Resolution ===")
    print("Input Specs:", reqs if reqs else "(None)")
    if res.selected:
        print(f"Resolved ({len(res.selected)}):")
        for k, (ver, bld, sp) in res.selected.items():
            print(f"  {k}=={ver} [{bld}] -> {sp}")
    if res.missing:
        print(f"Missing ({len(res.missing)}):")
        for m in res.missing:
            print(f"  ? {m}")
    if res.cycles:
        print(f"Cycles ({len(res.cycles)}):")
        for cyc in res.cycles:
            print(f"  ~ {' -> '.join(cyc)}")
    if res.conflicts:
        print(f"Conflicts ({len(res.conflicts)}):")
        for c in res.conflicts:
            print(f"  ! {c}")
        return 1
    return 0


def cmd_conflicts(args):
    """Checks for dependency conflicts, missing packages, cycles, and runtime isolation issues."""
    _reqs, res = _resolve_for_cli([], None)
    issues = len(res.conflicts) + len(res.runtime_warnings) + (len(res.missing) if getattr(args, "strict", False) else 0)
    if getattr(args, "json", False):
        print(json.dumps({
            "conflicts": res.conflicts,
            "missing": res.missing,
            "cycles": res.cycles,
            "runtime_warnings": res.runtime_warnings,
        }, indent=2))
        return 1 if issues > 0 else 0

    if not res.conflicts and not res.missing and not res.cycles and not res.runtime_warnings:
        print("No dependency conflicts, missing packages, or isolation issues detected.")
        return 0
    if res.conflicts:
        print(f"Conflicts ({len(res.conflicts)}):")
        for c in res.conflicts:
            print(f"  [CONFLICT] {c}")
    if res.missing:
        print(f"Missing Store Dependencies ({len(res.missing)}):")
        for m in res.missing:
            print(f"  [MISSING]  {m}")
    if res.cycles:
        print(f"Circular Dependencies ({len(res.cycles)}):")
        for cyc in res.cycles:
            print(f"  [CYCLE]    {' -> '.join(cyc)}")
    if res.runtime_warnings:
        print(f"Runtime Isolation Warnings ({len(res.runtime_warnings)}):")
        for w in res.runtime_warnings:
            print(f"  [ISOLATION] {w}")
    return 1 if (res.conflicts or res.runtime_warnings) else 0


def cmd_graph(args):
    """Visualizes the resolved dependency graph as ASCII tree, DOT, or JSON."""
    from . import resolver
    specs = [args.package] if getattr(args, "package", None) else []
    _reqs, res = _resolve_for_cli(specs, None)
    fmt = getattr(args, "format", "tree")
    if fmt == "json":
        print(json.dumps({
            "nodes": {k: {"version": str(v[0]), "build": v[1]} for k, v in res.selected.items()},
            "edges": res.edges,
            "cycles": res.cycles,
        }, indent=2))
    elif fmt == "dot":
        print("digraph gpds {")
        for parent, deps in res.edges.items():
            p_ver = res.selected[parent][0] if parent in res.selected else ""
            for d in deps:
                d_name = d.split("==", 1)[0]
                print(f'  "{parent}=={p_ver}" -> "{d}";')
        print("}")
    else:
        print(resolver.format_graph_tree(res))
    return 1 if res.conflicts else 0


def cmd_check(args):
    """Verifies that database records match physical directories on disk and no incomplete dirs exist."""
    from . import node_store

    rows = db.list_packages()
    missing = 0
    for r in rows:
        if not Path(r[3]).exists():
            missing += 1
            print("MISSING ON DISK:", r[0], r[1], r[3])
    n_total, n_missing = node_store.check_store()
    if n_missing:
        for r in db.list_node_packages():
            p = Path(r[4])
            if not p.is_dir() or not (p / "package.json").is_file():
                print("NODE MISSING ON DISK:", r[0], r[1], r[4])
    tmp_dirs = list(paths.store_root().rglob(".tmp_*")) if paths.store_root().exists() else []
    if tmp_dirs:
        print(f"INCOMPLETE TEMP DIRS: {len(tmp_dirs)} (run 'gpds repair')")
    if n_total:
        print(f"Checked {len(rows)} Python packages ({missing} missing), {n_total} Node packages ({n_missing} missing).")
    else:
        print(f"Checked {len(rows)} packages, {missing} missing.")
    return 1 if (missing > 0 or n_missing > 0 or tmp_dirs) else 0


def cmd_init(args):
    """Initializes a GPDS-managed project with gpds.toml."""
    target = Path(getattr(args, "path", None) or Path.cwd()).resolve()
    toml_path = project.init_project(target, name=getattr(args, "name", None))
    print(f"Initialized GPDS project manifest: {toml_path}")
    return 0


def cmd_run(args):
    """Runs a command in an isolated project runtime with process leases and separate __pycache__."""
    cmd = list(args.cmd or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("Error: Specify a command to execute (e.g. 'gpds run -- python main.py').", file=sys.stderr)
        return 1

    from . import bootstrap, resolver
    proj_root, proj_reqs, proj_cons, build_pref = bootstrap.scan_project_context()
    env_reqs = bootstrap.load_env_bound_packages(sys.executable)
    store_pkgs = bootstrap.load_store_packages()
    res = resolver.resolve(
        proj_reqs,
        store_pkgs,
        fallback_specs=env_reqs,
        constraint_specs=proj_cons,
        build_preference=build_pref,
    )
    allow_fallback = os.environ.get("GPDS_ALLOW_SYSTEM_FALLBACK") == "1" or bool(getattr(args, "allow_system_fallback", False))
    if res.conflicts:
        for c in res.conflicts:
            print(f"GPDS dependency conflict: {c}", file=sys.stderr)
        return 1
    if res.missing and not allow_fallback:
        print("GPDS error: Missing required dependencies in Global Store:", file=sys.stderr)
        for m in res.missing:
            print(f"  - {m}", file=sys.stderr)
        print("Install missing dependencies with 'gpds pip install <spec>' or set GPDS_ALLOW_SYSTEM_FALLBACK=1.", file=sys.stderr)
        return 1

    if proj_root is not None and (proj_root / "gpds.toml").is_file() and res.selected:
        project.write_lockfile(proj_root, res.selected)

    child_env = dict(os.environ)
    child_env["GPDS_HOME"] = str(paths.home())
    if proj_root is not None:
        child_env["GPDS_PROJECT_ROOT"] = str(proj_root)
    pycache_dir = project.runtime_pycache_dir(proj_root, fallback_key=sys.executable)
    child_env["PYTHONPYCACHEPREFIX"] = str(pycache_dir)

    gph = str(paths.home())
    existing_pp = child_env.get("PYTHONPATH", "")
    pp_parts = [p for p in existing_pp.split(os.pathsep) if p]
    if not any(p.lower() == gph.lower() for p in pp_parts):
        pp_parts.insert(0, gph)
    child_env["PYTHONPATH"] = os.pathsep.join(pp_parts)

    # Resolve 'python' / 'python3' to sys.executable when appropriate so current interpreter matches
    if cmd[0] in ("python", "python3") and not os.path.isabs(cmd[0]):
        cmd[0] = sys.executable

    proj_id = db.resolve_project_id(str(proj_root)) if proj_root else db.resolve_env_id(sys.executable)
    lease_items = [
        {"name": name, "version": str(info[0]), "build": info[1]}
        for name, info in res.selected.items()
    ]
    # Acquire pre-launch lease on parent PID before Popen to eliminate GC race window
    pre_lease_ids, unavail = db.acquire_leases_checked(os.getpid(), proj_id, lease_items)
    if unavail:
        db.release_leases(lease_ids=pre_lease_ids)
        print(f"GPDS error: Package(s) currently unavailable due to concurrent removal: {unavail}", file=sys.stderr)
        return 1
    child_lease_ids = []
    try:
        proc = subprocess.Popen(cmd, env=child_env)
        child_lease_ids = db.acquire_leases(proc.pid, proj_id, lease_items)
        db.release_leases(lease_ids=pre_lease_ids)
        pre_lease_ids = []
        return proc.wait()
    finally:
        if pre_lease_ids:
            db.release_leases(lease_ids=pre_lease_ids)
        if child_lease_ids:
            db.release_leases(lease_ids=child_lease_ids)


def cmd_pip(args):
    """Project-aware pip integration without monkeypatching pip internals."""
    pip_args = list(args.pip_args or [])
    if not pip_args:
        print("Error: Specify a pip subcommand (e.g. 'gpds pip install numpy==1.26.4').", file=sys.stderr)
        return 1

    subcmd = pip_args[0].lower()
    rest = pip_args[1:]
    proj_root = project.find_project_root()

    if subcmd == "install":
        from . import pip_hook
        # Delegate editables, custom target/prefix/root, dry-run, local source dirs/archives, or pip self-upgrade
        if (
            any(a in ("-e", "--editable", "-t", "--target", "--dry-run", "--prefix", "--root") or a.startswith(("--editable=", "--target=", "--prefix=", "--root=")) for a in rest)
            or pip_hook._should_delegate_to_native_pip(None, rest)
            or (proj_root is None and pip_hook._is_pip_self_upgrade(rest))
        ):
            sub_env = dict(os.environ)
            sub_env["GPDS_BYPASS_HOOK"] = "1"
            return subprocess.run([sys.executable, "-m", "pip", "install", *rest], env=sub_env).returncode

        specs, _rfs = pip_hook.parse_install_arguments(rest)
        if not specs:
            sub_env = dict(os.environ)
            sub_env["GPDS_BYPASS_HOOK"] = "1"
            return subprocess.run([sys.executable, "-m", "pip", "install", *rest], env=sub_env).returncode

        opts = pip_hook.extract_pip_install_options(rest)
        no_deps = "--no-deps" in rest or "--no-dependencies" in rest
        offline = opts["no_index"] or "--offline" in rest

        installed_records = []
        batch_items = []
        try:
            rec = store.install(
                spec=specs,
                python=sys.executable,
                build=opts["inferred_build"],
                index_url=opts["index_url"],
                extra_index_urls=opts["extra_index_urls"],
                find_links=opts["find_links"],
                constraint_files=opts["constraint_files"],
                only_binary=opts["only_binary"],
                no_binary=opts["no_binary"],
                no_deps=no_deps,
                offline=offline,
                pre=opts["pre"],
            )
            all_installed = rec.get("installed_all", [rec])
            batch_items.extend(all_installed)
            req_names = {canonicalize_name(parse_requirement(s)[0] or s) for s in specs}
            for item in all_installed:
                if canonicalize_name(item["name"]) in req_names:
                    installed_records.append(item)
            if not installed_records:
                installed_records.append(rec)
            for r in installed_records:
                print(f"GPDS: Installed {r['name']}-{r['version']} [{r['build']}] -> {r['store_path']}")
        except Exception as exc:
            print(f"GPDS pip install error for '{' '.join(specs)}': {exc}", file=sys.stderr)
            return 1

        if batch_items:
            if proj_root is not None:
                mtype = "gpds.toml" if (proj_root / "gpds.toml").is_file() else "requirements"
                db.bind_project_packages_batch(str(proj_root), batch_items, manifest_type=mtype)
                if (proj_root / "gpds.toml").is_file():
                    for rec in installed_records:
                        project.update_toml_dependency(proj_root, rec["name"], f"=={rec['version']}")
            else:
                env_id = db.resolve_env_id(sys.executable)
                db.upsert_env({
                    "id": env_id,
                    "python": sys.executable,
                    "version": sys.version.split()[0],
                    "prefix": sys.prefix,
                    "site_packages": "",
                })
                db.bind_env_packages_batch(env_id, batch_items)
            scripts_dir = store.scripts_dir_for_prefix(sys.prefix)
            for item in batch_items:
                try:
                    store.install_script_shims(item["store_path"], scripts_dir)
                except Exception:
                    pass

        if installed_records:
            print("Successfully installed " + ", ".join(f"{r['name']}-{r['version']}" for r in installed_records))
        return 0

    if subcmd == "uninstall":
        from . import pip_hook
        pkgs, _ = pip_hook.parse_install_arguments(rest)
        names = [canonicalize_name(parse_requirement(p)[0] or p) for p in pkgs if p]
        if not names:
            return 1
        removed = []
        for cname in names:
            if proj_root is not None:
                unbound = db.unbind_project_package(str(proj_root), cname)
                if unbound:
                    project.remove_toml_dependency(proj_root, cname)
                    ver, bld = unbound[0]
                    rc = db.reference_count(cname, ver, bld)
                    removed.append(f"{cname}-{ver}")
                    print(f"GPDS: Unbound {cname} {ver} from project '{proj_root.name}' (remaining refs: {rc}).")
                    continue
            env_id = db.resolve_env_id(sys.executable)
            env_pkgs = {canonicalize_name(r[0]): (r[1], r[2]) for r in db.get_env_packages(env_id)}
            if cname in env_pkgs:
                ver, bld = env_pkgs[cname]
                db.remove_env_package(env_id, cname)
                db.remove_reference(env_id, cname, ver, bld)
                rc = db.reference_count(cname, ver, bld)
                removed.append(f"{cname}-{ver}")
                print(f"GPDS: Unbound {cname} {ver} from environment (remaining refs: {rc}).")
        if removed:
            print("Successfully uninstalled " + ", ".join(removed))
            return 0
        print("No matching GPDS-bound packages found.", file=sys.stderr)
        return 1

    # Inspection commands (list, show, freeze, check, etc.) run against active resolved store paths
    from . import bootstrap, resolver
    _root, proj_reqs, proj_cons, build_pref = bootstrap.scan_project_context()
    env_reqs = bootstrap.load_env_bound_packages(sys.executable)
    res = resolver.resolve(
        proj_reqs,
        bootstrap.load_store_packages(),
        fallback_specs=env_reqs,
        constraint_specs=proj_cons,
        build_preference=build_pref,
    )
    sub_env = dict(os.environ)
    sub_env["GPDS_BYPASS_HOOK"] = "1"
    existing_pp = [p for p in sub_env.get("PYTHONPATH", "").split(os.pathsep) if p]
    sub_env["PYTHONPATH"] = os.pathsep.join(list(res.resolved_paths) + existing_pp)
    return subprocess.run([sys.executable, "-m", "pip", subcmd, *rest], env=sub_env).returncode


def cmd_leases(args):
    """Lists active process leases protecting in-use store packages."""
    if getattr(args, "clean", False):
        reaped = db.reap_dead_leases()
        print(f"Reaped {reaped} stale process lease(s).")
    leases = db.list_active_leases()
    if not leases:
        print("No active process leases.")
        return 0
    now = time.time()
    print(f"Active Process Leases ({len(leases)}):")
    for _lid, pid, proj_id, pkg, ver, bld, started, _hb in leases:
        age = max(0.0, now - float(started or now))
        print(f"  PID={pid:<7} {pkg}=={ver} [{bld}] project={proj_id[:8]} age={age:.1f}s")
    return 0


def cmd_storage(args):
    """Displays comprehensive storage, deduplication, sharing, and reclaimable space metrics."""
    a = db.get_storage_analytics()
    na = db.get_node_storage_analytics()
    actual_disk = store.store_size_bytes()
    mb = 1024 * 1024
    print("=== GPDS Storage & Deduplication Report ===")
    print(f"Total Global Storage (Disk):   {actual_disk / mb:.2f} MB ({actual_disk} bytes)")
    print(f"Logical Package Storage:       {a['total_logical_bytes'] / mb:.2f} MB")
    print(f"Blob Deduplication Saved:      {a['dedup_saved_bytes'] / mb:.2f} MB")
    print(f"Unique Package Storage:        {a['unique_package_bytes'] / mb:.2f} MB")
    print(f"Shared Package Storage:        {a['shared_package_bytes'] / mb:.2f} MB")
    print(f"Duplicate Storage Avoided:     {a['duplicate_avoided_bytes'] / mb:.2f} MB")
    print(f"Stored Packages:               {a['package_count']}")
    print(f"Registered Environments:       {a['env_count']}")
    print(f"Registered Projects:           {a['project_count']}")
    print(f"Unused Packages:               {len(a['unused_packages'])}")
    print(f"Potential Space Recoverable:   {a['reclaimable_bytes'] / mb:.2f} MB")

    if na["package_count"] or na["projects"]:
        print("\nNode Store:")
        print(f"  Stored Node Packages:        {na['package_count']}")
        print(f"  Node Store Size:             {na['total_bytes'] / mb:.2f} MB")
        print(f"  Shared Node Storage:         {na['shared_bytes'] / mb:.2f} MB")
        print(f"  Duplicate Avoided (Node):    {na['duplicate_avoided_bytes'] / mb:.2f} MB")
        print(f"  Unused Node Packages:        {len(na['unused_packages'])}")
        print(f"  Reclaimable (Node):          {na['reclaimable_bytes'] / mb:.2f} MB")

    if a["by_version"]:
        print("\nPackages by Version:")
        for item in a["by_version"]:
            print(
                f"  {item['name']} {item['version']} [{item['build']}]: "
                f"{item['size_bytes'] / 1024:.1f} KB "
                f"(projects={item['project_refs']}, envs={item['env_refs']}, leases={item['active_leases']})"
            )

    if a["projects"]:
        print("\nProjects Referencing Store:")
        for _pid, root_p, pname, cnt in a["projects"]:
            print(f"  {pname} ({root_p}): {cnt} package reference(s)")
    if na["projects"]:
        print("\nProjects Referencing Node Store:")
        for _pid, root_p, pname, cnt in na["projects"]:
            print(f"  {pname} ({root_p}): {cnt} Node package reference(s)")
    return 0


def cmd_prune(args):
    """Safely deletes packages with 0 active references (Python and/or Node)."""
    from . import node_store

    py_only = bool(getattr(args, "python_only", False))
    node_only = bool(getattr(args, "node_only", False))
    do_py = not node_only
    do_node = not py_only

    pruned = store.prune_unreferenced(dry_run=args.dry_run) if do_py else []
    n_pruned = node_store.prune_unreferenced(dry_run=args.dry_run) if do_node else []

    if not pruned and not n_pruned:
        print("No unreferenced packages to prune.")
        return 0
    total_freed = 0
    for name, ver, bld, sz in pruned:
        total_freed += sz
        status = "Would remove" if args.dry_run else "Removed"
        print(f"{status}: {name} {ver} [{bld}] ({sz / 1024:.1f} KB)")
    for name, ver, _int, sz in n_pruned:
        total_freed += sz
        status = "Would remove" if args.dry_run else "Removed"
        print(f"{status} [node]: {name}@{ver} ({sz / 1024:.1f} KB)")
    print(f"Total space {'reclaimable' if args.dry_run else 'freed'}: {total_freed / (1024 * 1024):.2f} MB")
    return 0


def cmd_cache_clean(args):
    """Cleans temporary download staging cache."""
    cache = paths.cache_root()
    if cache.exists():
        shutil.rmtree(cache, ignore_errors=True)
        cache.mkdir(parents=True, exist_ok=True)
    print("Cache cleaned.")
    return 0


def cmd_cache_list(args):
    """Lists cached wheels, Node tarballs, and temporary staging directories."""
    cache = paths.cache_root()
    if not cache.exists():
        print("Cache is empty.")
        return 0
    files = [p for p in cache.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    wheels = [p for p in files if p.suffix == ".whl"]
    tarballs = [p for p in files if p.suffix in (".tgz", ".gz")]
    print(f"Cache Root:   {cache}")
    print(f"Total Files:  {len(files)} ({len(wheels)} wheel(s), {len(tarballs)} node tarball(s))")
    print(f"Total Size:   {total / (1024 * 1024):.2f} MB")
    return 0


def cmd_verify(args):
    """Verifies SHA-256 hashes of all packages in the store (Python + Node)."""
    from . import node_store

    full = bool(getattr(args, "full", False))
    stats = {}
    started = time.perf_counter()
    bad = store.verify_store(full=full, stats=stats)
    n_stats = {}
    n_bad = node_store.verify_store(full=full, stats=n_stats) if db.list_node_packages() else []
    elapsed = time.perf_counter() - started
    if not bad and not n_bad:
        mode = "full" if full else "incremental"
        msg = (
            f"All {stats.get('total', 0)} stored packages verified successfully "
            f"({mode}: {stats.get('hashed', 0)} hashed, {stats.get('reused', 0)} unchanged, {elapsed:.2f}s)."
        )
        if n_stats.get("total"):
            msg += (
                f" Node: {n_stats['total']} verified "
                f"({n_stats.get('hashed', 0)} hashed, {n_stats.get('reused', 0)} unchanged)."
            )
        print(msg)
        return 0
    for b in bad:
        print("INTEGRITY ISSUE:", b)
    for b in n_bad:
        print("NODE INTEGRITY ISSUE:", b)
    return 1


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Bypass argparse for `gpds node npm ...` so flags like -v, -h, --help,
    # --version, and -D are forwarded verbatim to npm instead of parsed by gpds.
    if len(raw_argv) >= 2 and raw_argv[0] == "node" and raw_argv[1] == "npm":
        paths.ensure_dirs()
        ns = argparse.Namespace(npm_args=raw_argv[2:])
        rc = cmd_node_npm(ns)
        if argv is None:
            sys.exit(rc or 0)
        return rc or 0

    parser = argparse.ArgumentParser(prog="gpds", description="Global Python Dependency Store")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("setup", help="Configure GPDS persistent environment integration")
    p.add_argument("--refresh", action="store_true", help="Force a fresh Python interpreter scan")
    p.add_argument("--no-shell-hook", action="store_true", help="Skip PowerShell npm profile hook")
    p.add_argument("--no-global-pip", action="store_true", help="Keep pip routing limited to managed projects/integrated venvs")
    p.set_defaults(func=cmd_setup)
    sub.add_parser("status", help="Show GPDS operational status").set_defaults(func=cmd_status)
    p = sub.add_parser("doctor", help="Run comprehensive health diagnostics")
    p.add_argument("--full", action="store_true", help="Re-hash every stored package instead of incremental verification")
    p.set_defaults(func=cmd_doctor)
    sub.add_parser("repair", help="Repair broken configuration or hooks").set_defaults(func=cmd_repair)
    sub.add_parser("disable", help="Disable GPDS in terminal sessions").set_defaults(func=cmd_disable)

    p = sub.add_parser("uninstall", help="Uninstall package or GPDS integration")
    p.add_argument("spec", nargs="?", help="Package spec (e.g. numpy==1.26.4)")
    p.add_argument("--build", default=None, help="Specific build tag to remove")
    p.add_argument("--force", action="store_true", help="Force deletion even if referenced")
    p.add_argument("--all", action="store_true", help="Uninstall GPDS system integration completely")
    p.add_argument("--purge", action="store_true", help="Purge all store files during system uninstall")
    p.set_defaults(func=cmd_uninstall)

    p = sub.add_parser("install", help="Install package into Global Store")
    p.add_argument("spec", help="Package specification (e.g. requests>=2.28)")
    p.add_argument("--python", default=None, help="Target Python interpreter")
    p.add_argument("--build", default="default", help="Build tag (default, auto, cpu, cu124, etc.)")
    p.add_argument("-i", "--index-url", default=None, help="Primary package index URL")
    p.add_argument("--extra-index-url", default=None, help="Extra package index URL")
    p.add_argument("-c", "--constraint", action="append", default=None, help="Constraint file path")
    p.add_argument("--no-deps", action="store_true", help="Do not install dependencies")
    p.add_argument("--offline", action="store_true", help="Reuse local store/wheel cache without network")
    p.add_argument("--project", action="store_true", help="Bind installed package to the current project")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("init", help="Initialize gpds.toml in current project")
    p.add_argument("--name", default=None, help="Project name")
    p.add_argument("--path", default=None, help="Project directory")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("run", help="Run a command inside isolated project runtime with process leases")
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute (e.g. -- python main.py)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("pip", help="Run project-aware pip commands against the Global Store")
    p.add_argument("pip_args", nargs=argparse.REMAINDER, help="Arguments passed to pip")
    p.set_defaults(func=cmd_pip)

    p = sub.add_parser("leases", help="Show active Python process leases")
    p.add_argument("--clean", action="store_true", help="Reap leases from exited processes")
    p.set_defaults(func=cmd_leases)

    p = sub.add_parser("update", help="Update package in Global Store")
    p.add_argument("spec", help="Package specification")
    p.add_argument("--python", default=None)
    p.add_argument("--build", default="default")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("list", aliases=["packages"], help="List stored packages")
    p.add_argument("name", nargs="?", help="Filter by package name")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("environments", help="List discovered Python environments")
    p.add_argument("--refresh", action="store_true", help="Force a fresh Python interpreter scan")
    p.set_defaults(func=cmd_environments)

    p = sub.add_parser("integrate", help="Integrate GPDS into target environment")
    p.add_argument("target", nargs="?", help="Target venv or python path")
    p.add_argument("--from-global", action="store_true", help="Bind compatible global GPDS packages into the target environment")
    p.set_defaults(func=cmd_integrate)

    p = sub.add_parser("venv", help="Create/integrate a venv that reuses the global GPDS store")
    p.add_argument("path", nargs="?", default=".venv", help="Virtual environment path (default: .venv)")
    p.add_argument("--python", default=None, help="Base Python interpreter")
    p.add_argument("--from-global", action="store_true", help="Bind compatible global GPDS packages immediately (zero downloads)")
    p.set_defaults(func=cmd_venv)

    sub.add_parser("inspect", help="Inspect runtime dependency resolution for cwd").set_defaults(func=cmd_inspect)

    p = sub.add_parser("resolve", help="Dry-run dependency resolution for project or specs")
    p.add_argument("specs", nargs="*", help="Optional package specifications")
    p.add_argument("-c", "--constraint", action="append", default=None, help="Constraint specification")
    p.add_argument("--build", default=None, help="Preferred CUDA/CPU build tag")
    p.add_argument("--json", action="store_true", help="Output JSON")
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("conflicts", help="Detect dependency conflicts, cycles, and isolation issues")
    p.add_argument("--strict", action="store_true", help="Treat missing store packages as failure")
    p.add_argument("--json", action="store_true", help="Output JSON")
    p.set_defaults(func=cmd_conflicts)

    p = sub.add_parser("graph", help="Visualize dependency graph")
    p.add_argument("package", nargs="?", help="Optional root package spec")
    p.add_argument("--format", choices=["tree", "dot", "json"], default="tree", help="Output format")
    p.set_defaults(func=cmd_graph)

    sub.add_parser("check", help="Check database vs filesystem consistency").set_defaults(func=cmd_check)
    sub.add_parser("storage", help="Display storage statistics").set_defaults(func=cmd_storage)

    p = sub.add_parser("install-repo", help="Detect and install both Python and Node dependencies in a repo")
    p.add_argument("path", nargs="?", default=None, help="Repository directory (default: cwd)")
    p.add_argument("--python-only", action="store_true", help="Only install Python dependencies")
    p.add_argument("--node-only", action="store_true", help="Only install Node dependencies")
    p.set_defaults(func=cmd_install_repo)

    p = sub.add_parser("prune", aliases=["gc"], help="Safely clean unreferenced packages")
    p.add_argument("--dry-run", action="store_true", help="Report reclaimable space without deleting")
    p.add_argument("--python-only", action="store_true", help="Only prune Python packages")
    p.add_argument("--node-only", action="store_true", help="Only prune Node packages")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("cache", help="Cache management")
    csub = p.add_subparsers(dest="cache_cmd", required=True)
    csub.add_parser("clean", help="Clean staging cache").set_defaults(func=cmd_cache_clean)
    csub.add_parser("list", help="Show cache usage and cached wheels").set_defaults(func=cmd_cache_list)

    p = sub.add_parser("node", help="Node.js dependency management via the GPDS store")
    nsub = p.add_subparsers(dest="node_cmd", required=True)
    pi = nsub.add_parser("install", help="Install npm dependencies into the GPDS node store and materialize node_modules")
    pi.add_argument("specs", nargs="*", help="Package specs (e.g. lodash@4.17.21). Omit to install from package-lock.json.")
    pi.add_argument("--project", default=None, help="Project directory (default: cwd)")
    pi.add_argument("--fallback-npm", action="store_true", help="Delegate to real npm if lockfile has git/link/file entries")
    pi.set_defaults(func=cmd_node_install)
    pn = nsub.add_parser("npm", help="Transparent npm wrapper invoked by GPDS npm shims")
    pn.add_argument("npm_args", nargs=argparse.REMAINDER, help="Arguments passed to npm")
    pn.set_defaults(func=cmd_node_npm)
    pl = nsub.add_parser("list", aliases=["packages"], help="List stored Node packages")
    pl.add_argument("name", nargs="?", help="Filter by package name")
    pl.set_defaults(func=cmd_node_list)
    pu = nsub.add_parser("uninstall", help="Uninstall a Node package from a project or from the global Node store")
    pu.add_argument("spec", help="Package spec (e.g. lodash or lodash@4.17.21)")
    pu.add_argument("--project", default=None, help="Unbind and remove from project directory instead of global store")
    pu.add_argument("--force", action="store_true", help="Force removal from store even if referenced")
    pu.set_defaults(func=cmd_node_uninstall)
    pp = nsub.add_parser("prune", aliases=["gc"], help="Clean unreferenced Node packages")
    pp.add_argument("--dry-run", action="store_true", help="Report reclaimable space without deleting")
    pp.set_defaults(func=cmd_node_prune)
    pv = nsub.add_parser("verify", help="Verify stored Node package hashes")
    pv.add_argument("--full", action="store_true", help="Re-hash every stored Node package")
    pv.set_defaults(func=cmd_node_verify)
    nsub.add_parser("storage", help="Display Node store usage and sharing analytics").set_defaults(func=cmd_node_storage)
    nsub.add_parser("cache", help="Display Node tarball and npm cache usage").set_defaults(func=cmd_node_cache)

    p = sub.add_parser("verify", help="Verify package file hashes")
    p.add_argument("--full", action="store_true", help="Re-hash every stored package instead of incremental verification")
    p.set_defaults(func=cmd_verify)

    args = parser.parse_args(argv)
    paths.ensure_dirs()
    rc = args.func(args)
    if argv is None:
        sys.exit(rc or 0)
    return rc or 0


if __name__ == "__main__":
    main()
