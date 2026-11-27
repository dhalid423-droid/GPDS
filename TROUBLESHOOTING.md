# GPDS Troubleshooting Guide

## Common Issues & Solutions

### 1. Doctor reports missing PYTHONPATH

**Symptom**: `gpds doctor` reports that `PYTHONPATH` does not contain `GPDS_HOME`.

**Fix**:
Run the repair command to restore the user registry key:
```powershell
gpds repair
```
Then close and restart your terminal window.

---

### 2. Package Hash Mismatch

**Symptom**: `gpds verify` reports `Hash mismatch` for a package.

**Cause**: Files in the store directory were modified or edited on disk.

**Fix**:
Re-install the package to restore clean files:
```powershell
gpds install <package==version>
```

---

### 3. Virtual Environment Ignores PYTHONPATH

**Symptom**: A virtual environment ignores global `PYTHONPATH`.

**Fix**:
Integrate GPDS directly into that virtual environment:
```powershell
gpds integrate <path_to_venv>
```
This adds a `.pth` file directly into the venv's `site-packages`.

---

### 4. Database Locked Error

**Symptom**: SQLite database busy during high concurrency.

**Fix**:
GPDS uses SQLite WAL mode with a 30-second busy timeout. If a lock persists due to an abnormally terminated process, close competing Python processes or run:
```powershell
gpds repair
```
