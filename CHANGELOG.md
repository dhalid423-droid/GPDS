# Changelog

## [0.3.0] - Production Reliability & Native Package Compatibility

### Added
- **Atomic Process Leases & PID Reuse Protection**: `process_leases` now record OS process creation timestamps (`GetProcessTimes` on Windows, `/proc/<pid>/stat` on POSIX) and coordinate with `gpds gc` via `BEGIN IMMEDIATE` transactions (`install_status='deleting'`).
- **Active Install Transaction Tracking**: `cleanup_incomplete()` respects live `install_transactions` so `gpds repair` never deletes active staging/temp directories.
- **Content-Addressed Immutable Blobs**: Shared blobs (`store/blobs/<sha256[:2]>/<sha256>`) remain read-only (`0o444`) across sibling uninstalls and are SHA-256 verified by `gpds verify --full`.
- **Strict Dependency Isolation**: Missing or conflicting project dependencies block silent fallback to system `site-packages` (opt-in via `GPDS_ALLOW_SYSTEM_FALLBACK=1`) and `gpds run` fails cleanly before launching.
- **Project Manifests & Isolated `__pycache__`**: `gpds.toml`, `gpds.lock`, `gpds init`, `gpds run`, `gpds pip`, `gpds leases`, per-runtime `sys.pycache_prefix`, and project-aware Windows `.cmd` shims.
- **Real-World Native & Stress Test Suites**: Added `tests/test_reliability_030.py` and `tests/test_native_integration.py`.

### Fixed
- **Primary `--index-url` Forwarding**: `--index-url` is preserved as the primary index across `pip_hook.py`, `gpds pip`, and `store.install()` (never downgraded to `--extra-index-url`), with multi-spec atomic installation (`torch torchvision torchaudio`).
- **Hardlink & Read-Only Cleanup on Windows**: `_rmtree_safe()` and `_ensure_blobs_readonly()` preserve shared blob immutability during package removal.

## [0.2.0] - Production Release

### Added
- Complete PEP 440 version and specifier parsing module (`gpds.pep440`) with zero external dependencies.
- Hardware and CUDA acceleration detection module (`gpds.hardware`) for NVIDIA GPUs and PyTorch build tagging.
- Lazy `sys.meta_path` pip interceptor eliminating startup latency and `ModuleNotFoundError` tracebacks.
- New CLI commands: `gpds setup`, `gpds status`, `gpds doctor`, `gpds repair`, `gpds update`, `gpds disable`, `gpds prune`.
- Deterministic SHA-256 directory hashing and integrity verification (`gpds verify`).
- SQLite WAL mode and busy timeout for safe concurrent operations.
- Full Windows Registry backup and restore during setup and uninstallation.

### Performance
- `gpds setup` now scans only bounded interpreter roots, probes interpreters in parallel, and caches environment discovery for six hours (`--refresh` forces a rescan).
- `gpds doctor` and `gpds verify` use an incremental verification cache keyed by file names, sizes, and mtimes; unchanged packages no longer re-read gigabytes from disk.
- Full verification re-hashes packages in parallel and records fingerprints for subsequent fast runs.
- Hardware/CUDA detection runs its NVIDIA queries concurrently and caches the profile for six hours.

### Fixed
- Fixed UTF-8 BOM (`\ufeff`) handling that caused requirement lines from PowerShell files to be ignored.
- Fixed string version comparison bug by introducing standard semantic version comparisons.
- Fixed case and delimiter mismatch between `store.py` and `bootstrap.py` using canonical PEP 503 normalization.
- Fixed `pip_hook.py` bug where last listed package version from database was bound rather than installed version.
- Fixed atomic staging to prevent partially written directories on aborted installations.
