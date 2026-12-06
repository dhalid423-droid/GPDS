# GPDS System Architecture

## Architectural Overview

GPDS replaces per-project site-packages copies with a shared immutable store and dynamic runtime path binding.

```
+-----------------------------------------------------------+
|                    Python Process Startup                 |
|   1. Loads sitecustomize.py via PYTHONPATH or gpds.pth    |
|   2. Detects gpds.toml / gpds.lock / requirements.txt     |
|   3. Resolves dependency graph & acquires process leases  |
|   4. Isolates sys.pycache_prefix & binds sys.path         |
+-----------------------------------------------------------+
                               |
                               v
+-----------------------------------------------------------+
|                    Global Package Store                   |
|   %LOCALAPPDATA%\GPDS\store\<package>\<version>\<build>\  |
|   %LOCALAPPDATA%\GPDS\store\blobs\<sha256[:2]>\<sha256>   |
|   - Content-addressed read-only blob deduplication        |
|   - Native ABI / platform / CUDA build partitioning       |
|   - Deterministic SHA-256 & RECORD verification           |
+-----------------------------------------------------------+
                               |
                               v
+-----------------------------------------------------------+
|                   SQLite Metadata DB                      |
|   %LOCALAPPDATA%\GPDS\metadata\gpds.db                    |
|   - packages, environments, projects, project_references  |
|   - process_leases (PID liveness & crash recovery)        |
|   - WAL mode + busy timeout + user_version migrations     |
+-----------------------------------------------------------+
```

---

## Core Components

1. **`gpds.pep440`**: Self-contained PEP 440 semantic version (including local version segments) and specifier parsing, PEP 508 requirement/marker evaluation (with `packaging` delegation when present), and PEP 425 wheel tag compatibility matching.
2. **`gpds.store`**: Manages atomic package staging, `RECORD` SHA-256 verification, content-addressed blob hardlink deduplication, ABI/platform/CUDA-aware build partitioning, wheel caching, Windows hardlink/junction materialization, directory SHA-256 hashing, and lease-safe garbage collection.
3. **`gpds.project`**: Detects active project roots (`gpds.toml`, `gpds.lock`, `requirements.txt`, `pyproject.toml`), manages deterministic lockfiles, and provisions per-runtime isolated `__pycache__` directories.
4. **`gpds.resolver`**: Full PEP 440/508 dependency graph resolver with backtracking, extras propagation, constraint files, hardware/CUDA build ranking, cycle detection, missing-dependency reporting, and `sys.modules` runtime isolation validation.
5. **`gpds.bootstrap`**: Startup hook that scans project manifests, sets `sys.pycache_prefix`, acquires live process leases, loads DB-indexed metadata without disk `.dist-info` scanning, and binds the resolved closure onto `sys.path`.
6. **`gpds.pip_hook`**: Project-aware lazy interceptor via `sys.meta_path` that routes `pip` inside GPDS-managed projects/integrated venvs while leaving native `pip` unchanged outside managed projects.
7. **`gpds.hardware`**: Queries NVIDIA GPU capabilities via SMI, detects CUDA toolkit installations, infers wheel CUDA variants from metadata, and selects compatible official PyTorch builds.
8. **`gpds.db`**: Thread-safe, WAL-enabled SQLite database with `PRAGMA user_version` schema migrations, project/environment reference tracking, live PID process leases, and storage deduplication analytics.
