# Contributing to GPDS

## Development Setup

1. Clone or inspect the repository:
   ```powershell
   cd C:\Users\dhali\OneDrive\Desktop\AI studio\GPDS
   ```
2. Build and install in editable mode or wheel:
   ```powershell
   uv pip install -e .
   ```
3. Run the automated test suite:
   ```powershell
   python tests/test_pep440.py
   python tests/test_gpds_production.py
   python tests/test_pip_operations.py
   ```

## Development Guidelines

- Keep the core engine lightweight with zero mandatory runtime dependencies.
- Ensure all package directories are committed atomically with SHA-256 verification.
- Always verify changes against multiple Python interpreters (3.10 through 3.14).
