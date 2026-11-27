"""
GPDS sitecustomize.py hook.
Executed automatically by Python at interpreter startup when on PYTHONPATH.
"""
import os
import sys

# Ensure GPDS package is importable
GPDS_HOME = os.environ.get("GPDS_HOME") or os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "GPDS")
if GPDS_HOME not in sys.path:
    sys.path.insert(0, GPDS_HOME)

# Activate GPDS runtime dependency binding
try:
    import gpds.bootstrap as _b
    _b.activate()
except Exception as _e:
    if os.environ.get("GPDS_DEBUG"):
        sys.stderr.write(f"GPDS activate notice: {_e}\n")

# Lazy Pip Interceptor via sys.meta_path (zero startup overhead, zero exceptions when pip is absent)
try:
    from importlib.abc import MetaPathFinder

    class _GPDSPipFinder(MetaPathFinder):
        _active = False

        def find_spec(self, fullname, path, target=None):
            if (fullname == "pip" or fullname == "pip._internal") and not self._active:
                self._active = True
                try:
                    import pip
                    import gpds.pip_hook as _ph
                    _ph.patch(pip)
                except Exception:
                    pass
                finally:
                    self._active = False
            return None

    if not any(isinstance(f, _GPDSPipFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _GPDSPipFinder())
except Exception:
    pass
