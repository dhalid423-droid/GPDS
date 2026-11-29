# GPDS Compatibility Matrix

## Tested Python Versions

All tested directly on Windows x86_64:

| Python Version | Interpreter Path | Pure Python | C-Extensions | Status |
| :--- | :--- | :--- | :--- | :--- |
| **Python 3.14** | `C:\Python314\python.exe` | Supported | Supported | Verified PASS |
| **Python 3.12** | `%LOCALAPPDATA%\Programs\Python\Python312\python.exe` | Supported | Supported | Verified PASS |
| **Python 3.11** | `C:\Python311\python.exe` | Supported | Supported | Verified PASS |
| **Python 3.10** | `C:\Python310\python.exe` | Supported | Supported | Verified PASS |

---

## Operating Systems

- **Windows 10 / 11 (64-bit)**: Primary target platform with full Registry and fresh terminal integration.
- **Linux (POSIX)**: Architecture-ready using `$HOME/.local/share/GPDS` and shell profile integration.
- **macOS**: Supported via standard POSIX user data directories.

---

## Acceleration & Hardware

- **NVIDIA GPU**: GeForce RTX 4050 Laptop GPU (Driver 617.42, Max CUDA 13.4). Verified.
- **PyTorch Builds**: Compatible with `cpu`, `cu118`, `cu121`, `cu124`, `cu126`.
- **Driver Guard**: GPDS never attempts to downgrade or modify host display drivers.
