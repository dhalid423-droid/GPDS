# GPDS Final Test Report

Date: 2026-11-28  
Project: `GPDS 0.2.0`  
Scope: Windows 11, Python 3.10â€“3.14, GPDS 0.2.0

## Summary

- Production suite: **15/15 PASS** (`tests/test_production_suite.py`, ~80s).
- Distribution: `python -m build` + `python -m twine check dist/*` **PASS** (wheel + sdist).
- Clean-venv wheel install + import + CLI: **PASS**.
- Real environment isolation (env-a/b/c): **PASS** (NumPy 1.26.4 / 2.2.0 / 2.3.0 from store).
- Fresh-terminal integration: **PASS** (verified via clean login environment).
- Package integrity: **59/59 PASS** (`gpds verify`).
- PyPI publication: **BLOCKED** (no authorization).

## Evidence

### Production suite
Command: `python tests\test_production_suite.py`  
Result: `Ran 15 tests in 82.730s` / `OK`

### Build and twine
Command: `python -m build` then `python -m twine check dist/*`  
Result: `Checking dist\gpds_core-0.2.0-py3-none-any.whl: PASSED`  
`Checking dist\gpds_core-0.2.0.tar.gz: PASSED`

### Clean-venv wheel install
Command: install wheel into fresh venv, then `import gpds`, `gpds --version`  
Result: `0.2.0`, CLI `gpds 0.2.0`, help renders.

### Environment isolation
- env-a: `numpy 1.26.4` from `...\store\numpy\1.26.4\cp312`
- env-b: `numpy 2.2.0` from `...\store\numpy\2.2.0\cp312`
- env-c: `numpy 2.3.0` from `...\store\numpy\2.3.0\cp312`

### Pip workflow (disposable venv)
- `pip install tomli==2.0.1` â†’ store binding
- `pip install --upgrade tomli==2.2.1` â†’ upgraded, old ref removed
- `pip list` â†’ tomli 2.2.1
- `pip show tomli` â†’ Location store path
- `pip freeze` â†’ `tomli==2.2.1` (no dead file:/// path)
- `pip check` â†’ No broken requirements
- `pip uninstall -y tomli` â†’ unbound, import fails afterwards

### Fresh terminal
Verified in a clean login environment (only `PYTHONPATH=C:\Users\dhali\AppData\Local\GPDS`):
- `import gpds` â†’ store path
- `idna 3.20` resolves from store
- pip install/show/import/uninstall of a wheel all routed through GPDS

### Integrity
`gpds verify` â†’ All 59 stored packages verified successfully.

## Blocked

- PyPI publication: blocked pending explicit user authorization (not performed).
- POSIX/macOS runtime paths: architectural only, not validated on those OSes.

## Final status

**READY FOR FINAL EXTERNAL VALIDATION**


## Latest Local Revalidation — 2026-11-29

- Production suite: 15/15 PASS.
- Execution time: 56.048 seconds.
- `gpds verify`: 68/68 packages verified.
- `gpds check`: 68 packages checked, 0 missing.
