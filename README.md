# GPDS — Global Python Dependency Store

**One global library store. Multiple library versions. Automatic dependency selection. No manual environment management.**

GPDS replaces repetitive virtual environments and duplicate library downloads with a single, content-verified global store. Projects declare their requirements as usual; GPDS selects the matching package versions at Python startup and puts the correct store paths on `sys.path`.

> **Status:** Beta. The Windows implementation is the primary, tested target. POSIX/macOS path handling exists but has not been validated on those operating systems.

---

## Key capabilities

- **Single global storage** — a package version is downloaded and stored once, then reused by every project.
- **Multiple concurrent versions** — NumPy 1.26.4, 2.2.0, and 2.3.0 can coexist and be selected independently.
- **Automatic runtime binding** — `requirements.txt` and `pyproject.toml` are read at interpreter startup; the resolved dependency closure is prepended to `sys.path`.
- **Transitive dependency isolation** — the complete graph is resolved with constraint accumulation and backtracking, not just the top-level names.
- **Normal pip workflow** — `pip install` and `pip uninstall` are intercepted and routed to the global store. `pip list`, `pip show`, `pip freeze`, and `pip check` see the active store packages through normal `sys.path` resolution.
- **Reference protection** — uninstalling from one environment never deletes a package still referenced by another environment.
- **Integrity verification** — every stored package is hashed with SHA-256 and can be checked with `gpds verify`.
- **Hardware awareness** — NVIDIA GPU/driver detection and CPU/CUDA build tags are supported for PyTorch-style packages.

---

## Requirements

- Python 3.10 – 3.14
- Windows 10/11 for the validated integration path
- [`uv`](https://github.com/astral-sh/uv) is recommended for fast installs; GPDS falls back to `python -m pip` when `uv` is unavailable

---

## Installation

GPDS is not yet published to PyPI. Install from a built wheel or from the source tree:

```powershell
# From a checkout
python -m pip install .
gpds setup

# Or install a built wheel
python -m pip install dist\gpds_core-0.2.0-py3-none-any.whl
gpds setup
```

`gpds setup` deploys the runtime hook into `%LOCALAPPDATA%\GPDS`, registers that directory in the persistent user `PYTHONPATH`, and integrates detected Python environments. **Restart your terminal** after setup so the persistent environment change is inherited.

If `gpds` is not on `PATH`, use `python -m gpds.cli`.

---

## Quick start

```powershell
# Initialize a project manifest (gpds.toml)
gpds init

# Install a package version into the global store and bind to project
gpds pip install numpy==1.26.4

# Install PyTorch CUDA 12.4 preserving primary --index-url
gpds pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu124

# Run inside an isolated project runtime (with gpds.lock, isolated __pycache__, and active process leases)
gpds run -- python app.py

# Show store usage, blob deduplication, and reference counts
gpds storage
gpds leases

# Health checks
gpds doctor
gpds check
gpds verify --full
```

Create a project and declare requirements normally:

```text
my-project/
├─ requirements.txt
└─ app.py
```

```text
# requirements.txt
numpy==1.26.4
requests>=2.32
```

```powershell
cd my-project
python app.py
```

At startup GPDS reads `requirements.txt`, resolves the full dependency closure against the store, and binds the selected versions. A second project can use `numpy==2.2.0` at the same time without conflict.

---

## Pip integration

With GPDS active in the interpreter:

```powershell
python -m pip install requests
python -m pip install -r requirements.txt
python -m pip install --upgrade tomli==2.2.1
python -m pip uninstall -y requests
python -m pip list
python -m pip show requests
python -m pip freeze
python -m pip check
```

`install` and `uninstall` are routed through GPDS and update the environment's store bindings. Commands that only read installed distributions (`list`, `show`, `freeze`, `check`) work because the bound store paths are on `sys.path`.

Editable installs, `--target`, `--prefix`, `--root`, `--dry-run`, and local source-directory installs are deliberately delegated to native pip.

---

## How it works

1. **Store layout**

   ```text
   %LOCALAPPDATA%\GPDS\
   ├─ store\<package>\<version>\<build>\
   ├─ metadata\gpds.db
   ├─ cache\
   ├─ envs\
   └─ sitecustomize.py
   ```

   `<build>` is `default` for pure-Python packages and may be an ABI tag such as `cp314` for extension packages, or a tag such as `cpu`/`cu124` for hardware-specific builds.

2. **Startup hook** — `sitecustomize.py` is loaded automatically because `%LOCALAPPDATA%\GPDS` is on `PYTHONPATH`. It activates GPDS, scans the current project requirements, resolves the dependency graph, and prepends store paths to `sys.path`.

3. **Environment bindings** — packages installed with `pip` are recorded in SQLite against the interpreter's stable UUID. Those bindings are used when a project has no manifest of its own.

4. **Integrity** — each store directory is hashed after installation. `gpds verify` recomputes the hash and reports tampering or missing files.

---

## CLI reference

| Command | Purpose |
| :--- | :--- |
| `gpds setup [--refresh]` | Deploy the runtime hook and configure persistent integration; `--refresh` forces a new interpreter scan |
| `gpds status` | Show version, paths, storage use, and integration state |
| `gpds install <spec>` | Install a package/version into the store |
| `gpds update <spec>` | Install/update a package in the store |
| `gpds list [name]` | List stored packages |
| `gpds uninstall <spec>` | Remove a package from the store (refuses while referenced) |
| `gpds uninstall --all [--purge]` | Remove GPDS integration; `--purge` also deletes store data |
| `gpds environments [--refresh]` | List detected Python environments; `--refresh` forces a new scan |
| `gpds integrate <path>` | Add the GPDS `.pth` hook to a venv or interpreter |
| `gpds inspect` | Show project requirements and resolved store paths |
| `gpds storage` | Show store size and reference counts |
| `gpds prune [--dry-run]` | Delete packages with zero references |
| `gpds verify [--full]` | Verify stored packages; incremental by default, `--full` re-hashes every byte |
| `gpds check` | Check database records against directories on disk |
| `gpds doctor [--full]` | Run diagnostics; `--full` also refreshes hardware info and re-hashes the store |
| `gpds repair` | Repair the database, hooks, and integration |
| `gpds disable` | Temporarily remove GPDS from the persistent `PYTHONPATH` |

`gpds uninstall <spec> --force` overrides reference protection. Use it only when you intentionally want to break existing bindings.

---

## Verification and recovery

```powershell
gpds verify      # incremental; non-zero exit if a stored package is missing or modified
gpds verify --full  # re-hash every byte (slower, detects metadata-preserving tampering)
gpds check       # non-zero exit if the database and disk disagree
gpds doctor      # diagnostic report (incremental verification)
gpds repair      # rebuild a corrupt database and restore hooks
```

Corrupt databases are moved aside as `gpds.db.corrupt.<timestamp>` before a fresh database is created.

---

## Development

```powershell
git clone <repository>
cd GPDS
python -m pip install -e ".[dev]"

# Fast unit/regression suite (isolated disposable GPDS homes)
python tests\test_production_suite.py

# Build and validate distribution artifacts
python -m build
python -m twine check dist\*
```

The production suite uses temporary `GPDS_HOME` directories for destructive tests and local synthetic wheels, so it does not modify the real global store.

---

## Limitations

- `pip install` and `pip uninstall` are the only intercepted pip commands via `pip_hook.py` (outside GPDS-managed projects and integrated venvs, native `pip` runs unchanged). Use `gpds pip ...` or add `%LOCALAPPDATA%\GPDS\shims` to `PATH` for project-aware `pip.cmd` shims.
- Editable installs and installs with custom target/prefix/root directories are delegated to native pip.
- On Windows NTFS, shared content-addressed blobs use hardlinks; deleting a hardlink requires temporarily clearing read-only attributes on the unlinked entry before restoring `0o444` on remaining blobs.
- Missing or conflicting project dependencies block silent fallback to system `site-packages` by default; set `GPDS_ALLOW_SYSTEM_FALLBACK=1` to opt in.
- The persistent integration uses the Windows user environment (`HKCU\Environment`). Restart terminals after `setup`, `disable`, or `repair`.
- Publishing to PyPI is intentionally not part of the current release process.
- POSIX/macOS support is architectural only and is not covered by the Windows verification report.

---

## License

MIT License. See [LICENSE](LICENSE) for details.
