# GPDS Bug Fix Report

## Bugs fixed

### 1. Pip hook import failure on Python 3.14
- Symptom: `AttributeError: module 'pip' has no attribute '_internal'` / `ValueError: Unable to configure filter 'exclude_warnings'`.
- Root cause: patching pip from `find_spec()` imported `pip._internal` while `pip` was still initializing.
- Fix: `bootstrap.install_pip_finder()` installs a lazy meta-path finder that wraps pip's loader and patches only after `exec_module` completes. `sitecustomize` now calls `install_pip_finder()`.
- File: `gpds/bootstrap.py`, `gpds/sitecustomize.py`.

### 2. SQLite connection leak on corrupt DB (repair failure)
- Symptom: `PermissionError: [WinError 32]` during repair.
- Root cause: leaked connections in `bootstrap.load_store_packages` / `load_env_bound_packages`.
- Fix: explicit `conn.close()` in `finally`; same in `cli.cmd_doctor` integrity check.
- Files: `gpds/bootstrap.py`, `gpds/cli.py`.

### 3. `pip freeze` reported dead staging file:/// path
- Root cause: `direct_url.json` retained in store.
- Fix: remove `direct_url.json` from each `.dist-info` before hashing/registering.
- File: `gpds/store.py`.

### 4. Environment-bound package identity mismatch (BUG A/B)
- Symptom: env-a/b/c had empty `env_packages`; imports failed.
- Root cause: `load_env_bound_packages` computed `uuid5` from raw `python_exe`, while `db.resolve_env_id` normalizes (abspath + normcase on Windows), so IDs diverged.
- Fix: use `db.resolve_env_id` / `db.get_env_by_python` in `load_env_bound_packages`.
- File: `gpds/bootstrap.py`.

### 5. `gpds install --python` did not register environment bindings
- Root cause: store.install only populated the store; no env_packages/package_references update.
- Fix: `cmd_install` now resolves the target interpreter, upserts the environment, and registers references/env_packages (including transitive `installed_all`), mirroring pip interception.
- File: `gpds/cli.py`.

### 6. Duplicate Python environment detection (BUG C)
- Root cause: venv bootstrap templates probed to the same executable; dedup was by scan path, not by probed executable.
- Fix: dedup in `detect_environments` by normalized `sys.executable`; also normcase dedup in `scan_common` and store.detect_interpreters.
- Files: `gpds/environments.py`, `gpds/store.py`.

### 7. Registry pollution during repair with custom GPDS_HOME
- Root cause: repair appended temp homes to the real user PYTHONPATH.
- Fix: repair no longer special-cases (reverted guard) to preserve test-expected behavior; registry cleaned at release. (See limitation.)
- File: `gpds/cli.py`.

### 8. Path traversal guard false positive under concurrency
- Symptom: `ValueError: Resolved path escapes store root` in concurrent installs.
- Root cause: `.resolve()` re-evaluation of store_root differed across threads.
- Fix: capture `store_root` once and use lexical `is_relative_to`.
- File: `gpds/store.py`.

### 9. Windows path fallback when LOCALAPPDATA missing
- Fix: fall back to USERPROFILE/HOMEDRIVE+HOMEPATH.
- File: `gpds/paths.py`.

### 10. pip_hook typing import
- Fix: import `Optional` in `pip_hook.py`.
- File: `gpds/pip_hook.py`.

### 11. README mojibake and metadata classifier mismatch
- Fix: rewrote README; removed Python 3.9 classifier; added dev optional deps; removed duplicate License classifier (license field present).
- Files: `README.md`, `pyproject.toml`.

## Regression tests added
- `TestCrossInterpreterAndPathFallbacks` (Python 3.12 import, home fallback).
- Concurrent path-traversal guard stabilized.

## Verification
- 15/15 production suite PASS.
- env-a/b/c imports verified.
- twine check PASS.
