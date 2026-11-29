"""
GPDS sitecustomize.py hook.
Executed automatically by Python at interpreter startup when on PYTHONPATH.
"""
import os
import sys

if os.environ.get("GPDS_BYPASS_HOOK") != "1" and os.environ.get("GPDS_DISABLE") != "1":
    GPDS_HOME = os.environ.get("GPDS_HOME") or os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "GPDS"
    )
    if GPDS_HOME and GPDS_HOME not in sys.path:
        sys.path.insert(0, GPDS_HOME)

    # Activate GPDS runtime dependency binding
    try:
        import gpds.bootstrap as _b
        _b.activate()
    except Exception as _e:
        if os.environ.get("GPDS_DEBUG"):
            sys.stderr.write(f"GPDS activate notice: {_e}\n")

    # Lazy Pip Interceptor via sys.meta_path (zero startup overhead when pip is absent)
    try:
        import gpds.bootstrap as _b
        _b.install_pip_finder()
    except Exception as _e:
        if os.environ.get("GPDS_DEBUG"):
            sys.stderr.write(f"GPDS pip hook notice: {_e}\n")
