# Changelog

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
