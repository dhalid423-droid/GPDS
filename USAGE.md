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

### Package Operations

- `gpds install <spec>`: Download and store a package version.
- `gpds list [name]`: List all packages and versions in the store.
- `gpds update <spec>`: Fetch and update a package version.
- `gpds uninstall <name==version>`: Unbind and remove a package version.

### Diagnostics & Management

- `gpds status`: Display storage statistics, active Python, and GPU status.
- `gpds doctor [--full]`: Execute comprehensive health checks; `--full` refreshes hardware and re-hashes every package.
- `gpds inspect`: Display resolved dependency closure for current directory.
- `gpds verify [--full]`: Verify stored packages. Incremental by default; `--full` re-hashes every byte.
- `gpds storage`: Show detailed disk space consumption.
- `gpds prune [--dry-run]`: Remove packages with zero active references.
- `gpds cache clean`: Empty temporary download cache.
- `gpds repair`: Recreate broken hooks or registry entries.
- `gpds disable`: Temporarily deactivate global environment hook.
