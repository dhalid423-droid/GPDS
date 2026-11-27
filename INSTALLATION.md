# GPDS Installation Guide

## Quick Installation via Pip

Install the package wheel or PyPI package:

```powershell
pip install gpds-core
```

Initialize the global storage and environment hook:

```powershell
gpds setup
```

Restart your terminal session to activate global `PYTHONPATH` integration.

---

## Verifying Installation

Run the diagnostics command:

```powershell
gpds doctor
```

All items should report `[PASS]`.

---

## Manual Environment Integration

To integrate GPDS into a specific virtual environment or interpreter without global registration:

```powershell
gpds integrate C:\path\to\venv
```

This writes `gpds.pth` and `gpds_bootstrap.py` into the environment's `site-packages` directory.

---

## Uninstallation

To remove GPDS integration safely:

```powershell
gpds uninstall --all
```

To also delete all stored packages and data from disk:

```powershell
gpds uninstall --all --purge
```
