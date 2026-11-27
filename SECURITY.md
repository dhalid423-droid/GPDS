# GPDS Security & Integrity Policy

## Security Principles

1. **Deterministic Hashing**: Every installed package directory is hashed using SHA-256 upon staging.
2. **Atomic Commits**: Packages are staged to isolated unique temporary folders and committed atomically to avoid partial corruption.
3. **No Execution of Untrusted Code**: Scanning dependency requirements reads only static `.dist-info/METADATA` and text requirements files. No `setup.py` execution occurs during dependency resolution.
4. **Shared Package Protection**: Deleting or uninstalling a library in one environment decrements reference counts and never removes files referenced by other active environments.
5. **No Destructive Replacement**: GPDS never overwrites or patches installed pip executables on disk; integration is strictly dynamic in-memory.
