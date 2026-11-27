# GPDS System Architecture

## Architectural Overview

GPDS replaces per-project site-packages copies with a shared immutable store and dynamic runtime path binding.

```
+-----------------------------------------------------------+
|                    Python Process Startup                 |
|   1. Loads sitecustomize.py via PYTHONPATH or gpds.pth    |
|   2. Scans requirements.txt / pyproject.toml in project   |
|   3. Resolves dependency graph via PEP 440 solver         |
|   4. Prepends matching store paths to sys.path            |
+-----------------------------------------------------------+
                               |
                               v
+-----------------------------------------------------------+
|                    Global Package Store                   |
|   %LOCALAPPDATA%\GPDS\store\<package>\<version>\<build>\  |
|   - Immutable package files                               |
|   - Native ABI partitioning (cp314, cp312, etc.)          |
|   - Deterministic SHA-256 directory verification          |
+-----------------------------------------------------------+
                               |
                               v
+-----------------------------------------------------------+
|                   SQLite Metadata DB                      |
|   %LOCALAPPDATA%\GPDS\metadata\gpds.db                    |
|   - packages (id, name, version, build, hash, path)       |
|   - environments (id, python, version, prefix)            |
|   - package_references (env_id, package, version, build)  |
|   - WAL mode + busy timeout for concurrency               |
+-----------------------------------------------------------+
```

---

## Core Components

1. **`gpds.pep440`**: Self-contained PEP 440 semantic version and specifier parsing with packaging delegation and zero-dependency fallback. Handles BOM stripping and PEP 503 name canonicalization.
2. **`gpds.store`**: Manages atomic package staging, installation, directory SHA-256 hashing, verification, and unreferenced garbage collection.
3. **`gpds.bootstrap`**: Startup hook that scans project files, evaluates environment markers, and resolves the complete dependency closure onto `sys.path`.
4. **`gpds.pip_hook`**: Non-destructive lazy interceptor via `sys.meta_path` that hooks pip's `InstallCommand` and `UninstallCommand` without startup latency.
5. **`gpds.hardware`**: Queries NVIDIA GPU capabilities via SMI/WMI, detects CUDA toolkit installations, and validates compute build compatibility.
6. **`gpds.db`**: Thread-safe, WAL-enabled SQLite database tracking package hashes, environments, and reference counts.
