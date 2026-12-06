# GPDS Usage Guide

## Daily Workflow

GPDS operates transparently in the background.

When you run Python inside a project containing `requirements.txt` or `pyproject.toml`, GPDS automatically detects the required versions and prepends their paths to `sys.path`.

---

## Standard Pip Commands

With GPDS active, normal `pip` commands route through the global store:

```powershell
# Install a package into the global store
pip install requests==2.32.3

# Install from requirements.txt
pip install -r requirements.txt

# Inspect installed package details
pip show requests

# List active packages
pip list

# Safely unbind from the current project
pip uninstall requests
```

---

## GPDS CLI Reference

### Package & Project Operations

- `gpds init [--name <name>]`: Initialize `gpds.toml` in the current project directory (importing `requirements.txt` if present).
- `gpds run -- <command...>`: Run Python or any command in an isolated project runtime with `gpds.lock`, per-runtime `__pycache__`, and active process leases.
- `gpds pip <subcommand> [args...]`: Run project-aware `pip` (`install`, `uninstall`, `list`, `show`, `freeze`, `check`) directly against the Global Store without monkeypatching `pip` internals.
- `gpds install <spec>`: Download and store a package version (`--build auto|cpu|cu124|...`, `--offline`, `--project`).
- `gpds list [name]` (alias `gpds packages`): List all packages, versions, builds, reference counts, and sizes in the store.
- `gpds update <spec>`: Fetch and update a package version.
- `gpds uninstall <name==version>`: Unbind and safely remove a package version.
- `gpds resolve [specs...]`: Dry-run dependency resolution with constraints (`-c`) and `--json` output.
- `gpds conflicts`: Report dependency conflicts, missing store packages, cycles, and runtime isolation warnings.
- `gpds graph [package]`: Visualize the dependency graph (`--format tree|dot|json`).

### Diagnostics & Management

- `gpds status`: Display storage statistics, active Python, and GPU status.
- `gpds doctor [--full]`: Execute comprehensive health checks; `--full` refreshes hardware and re-hashes every package.
- `gpds inspect`: Display resolved dependency closure, cycles, missing packages, and isolation warnings for current directory.
- `gpds leases [--clean]`: Show active Python process leases protecting in-use store packages (`--clean` reaps exited PIDs).
- `gpds verify [--full]`: Verify stored packages. Incremental by default; `--full` re-hashes every byte.
- `gpds storage`: Show total, unique, shared, deduplicated, and reclaimable storage across projects and versions.
- `gpds prune [--dry-run]` (alias `gpds gc`): Remove packages with zero references and zero active process leases.
- `gpds cache list|clean`: Inspect wheel/staging cache or empty temporary download cache.
- `gpds repair`: Recreate broken hooks or registry entries.
- `gpds disable`: Temporarily deactivate global environment hook.
