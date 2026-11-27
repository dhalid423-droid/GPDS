# GPDS — Global Python Dependency Store

**One Global Library Store. Multiple Library Versions. Automatic Dependency Selection. No Manual Environment Management.**

GPDS transforms Python package management by replacing repetitive virtual environments and duplicate library downloads with a single, content-verified global store.

---

## Key Capabilities

- **Single Global Storage**: Download and store any package version once. Never download identical wheels repeatedly across projects.
- **Multiple Concurrent Versions**: Store and run multiple versions of the same library (e.g., NumPy 1.26.4, 2.2.0, and 2.3.0) side-by-side without collisions.
- **Automatic Runtime Binding**: Analyzes `requirements.txt` or `pyproject.toml` at startup and dynamically binds the exact compatible versions to `sys.path`.
- **Transitive Dependency Isolation**: Resolves the complete dependency graph and ensures independent transitive resolution across different applications.
- **Normal Pip Workflow**: Works with standard commands (`pip install`, `pip list`, `pip show`, `pip uninstall`) without modifying original binaries.
- **Shared Package Protection**: Reference tracking ensures that uninstalling a library from one project never damages another project relying on that library.
- **Hardware & CUDA Awareness**: Detects NVIDIA GPUs, driver capabilities, and distinguishes CPU vs CUDA acceleration builds.
- **Deterministic Verification**: Every stored package is SHA-256 hashed and verified.

---

## Quick Start

### Installation

```powershell
pip install gpds-core
gpds setup
```

### Basic Commands

```powershell
# Install a package into the global store
gpds install numpy==1.26.4

# List packages in the global store
gpds list

# Check health and diagnostics
gpds doctor

# View storage usage
gpds storage

# Verify integrity of stored packages
gpds verify

# Prune unreferenced packages safely
gpds prune
```

---

## License

MIT License. See [LICENSE](LICENSE) for details.
