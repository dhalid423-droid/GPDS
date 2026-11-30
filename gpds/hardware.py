"""
Hardware and CUDA/CPU acceleration detection and build resolution.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, Optional, Tuple

from . import paths

_NVIDIA_GPU_CACHE: Optional[Dict[str, Any]] = None
_CUDA_TOOLKIT_CACHE: Optional[Dict[str, Any]] = None
_HARDWARE_CACHE_VERSION = 1
_HARDWARE_CACHE_TTL = 6 * 60 * 60


def _nvidia_smi_path() -> Optional[str]:
    smi = shutil.which("nvidia-smi")
    if not smi and os.name == "nt":
        cand = r"C:\Windows\System32\nvidia-smi.exe"
        if os.path.isfile(cand):
            smi = cand
    return smi


def _hardware_cache_file():
    return paths.home() / "metadata" / "hardware_profile.json"


def _load_cached_hardware() -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(_hardware_cache_file().read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != _HARDWARE_CACHE_VERSION:
            return None
        if time.time() - float(data.get("cached_at", 0)) > _HARDWARE_CACHE_TTL:
            return None

        # Invalidate when the NVIDIA driver tool itself is upgraded.
        smi = _nvidia_smi_path()
        cached_mtime = data.get("smi_mtime")
        if smi and os.path.isfile(smi) and cached_mtime is not None:
            if abs(os.path.getmtime(smi) - float(cached_mtime)) > 1.0:
                return None

        profile = data.get("profile")
        if isinstance(profile, dict) and "gpu" in profile and "cuda_toolkit" in profile:
            return profile
    except Exception:
        pass
    return None


def _write_cached_hardware(profile: Dict[str, Any]) -> None:
    target = _hardware_cache_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        smi = _nvidia_smi_path()
        payload = {
            "version": _HARDWARE_CACHE_VERSION,
            "cached_at": time.time(),
            "smi_mtime": os.path.getmtime(smi) if smi and os.path.isfile(smi) else None,
            "profile": profile,
        }
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    except Exception:
        pass


def get_cuda_toolkit_info(refresh: bool = False) -> Dict[str, Any]:
    """Detect local CUDA Toolkit installation (nvcc, CUDA_PATH)."""
    global _CUDA_TOOLKIT_CACHE
    if _CUDA_TOOLKIT_CACHE is not None and not refresh:
        return dict(_CUDA_TOOLKIT_CACHE)

    cuda_path = os.environ.get("CUDA_PATH", "")
    toolkit_version = None
    
    # Try nvcc
    nvcc = shutil.which("nvcc")
    if not nvcc and cuda_path:
        cand = os.path.join(cuda_path, "bin", "nvcc.exe" if os.name == "nt" else "nvcc")
        if os.path.isfile(cand):
            nvcc = cand

    if nvcc:
        try:
            r = subprocess.run([nvcc, "--version"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                m = re.search(r"release\s+([\d.]+)", r.stdout)
                if m:
                    toolkit_version = m.group(1)
        except Exception:
            pass

    if not toolkit_version and cuda_path:
        m = re.search(r"v(\d+\.\d+)", cuda_path)
        if m:
            toolkit_version = m.group(1)

    result = {
        "installed": bool(toolkit_version or cuda_path),
        "cuda_path": cuda_path,
        "nvcc": nvcc,
        "version": toolkit_version,
    }
    _CUDA_TOOLKIT_CACHE = result
    return dict(result)

def get_nvidia_gpu_info(refresh: bool = False) -> Dict[str, Any]:
    """Detect NVIDIA GPU hardware, driver version, and driver-supported maximum CUDA version."""
    global _NVIDIA_GPU_CACHE
    if _NVIDIA_GPU_CACHE is not None and not refresh:
        return dict(_NVIDIA_GPU_CACHE)

    smi = _nvidia_smi_path()
    if not smi:
        result = {
            "has_gpu": False,
            "gpu_name": None,
            "driver_version": None,
            "max_cuda_version": None,
        }
        _NVIDIA_GPU_CACHE = result
        return dict(result)

    gpu_name = None
    driver_version = None
    max_cuda_version = None

    def _query_gpu():
        try:
            return subprocess.run(
                [smi, "--query-gpu=gpu_name,driver_version", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=3,
            )
        except Exception:
            return None

    def _query_header():
        try:
            return subprocess.run([smi], capture_output=True, text=True, timeout=3)
        except Exception:
            return None

    # Two independent queries; overlap the (sometimes slow) driver startup.
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_gpu = pool.submit(_query_gpu)
        f_header = pool.submit(_query_header)
        r_gpu = f_gpu.result()
        r_head = f_header.result()

    if r_gpu is not None and r_gpu.returncode == 0 and r_gpu.stdout.strip():
        first_line = r_gpu.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) >= 2:
            gpu_name = parts[0]
            driver_version = parts[1]

    if r_head is not None and r_head.returncode == 0:
        m = re.search(r"CUDA Version:\s*([\d.]+)", r_head.stdout)
        if not m:
            m = re.search(r"CUDA UMD Version:\s*([\d.]+)", r_head.stdout)
        if m:
            max_cuda_version = m.group(1)

    result = {
        "has_gpu": bool(gpu_name),
        "gpu_name": gpu_name,
        "driver_version": driver_version,
        "max_cuda_version": max_cuda_version,
    }
    _NVIDIA_GPU_CACHE = result
    return dict(result)

def get_hardware_profile(use_cache: bool = True, refresh: bool = False) -> Dict[str, Any]:
    """Return consolidated CPU/GPU/CUDA hardware profile.

    A six-hour on-disk cache keeps routine CLI commands fast; driver upgrades
    invalidate it automatically. Pass refresh=True (gpds doctor --full) to
    re-query the hardware immediately.
    """
    if use_cache and not refresh:
        cached = _load_cached_hardware()
        if cached is not None:
            return cached

    gpu = get_nvidia_gpu_info(refresh=refresh)
    toolkit = get_cuda_toolkit_info(refresh=refresh)
    profile = {
        "gpu": gpu,
        "cuda_toolkit": toolkit,
        "recommended_build": "cu124" if gpu.get("has_gpu") else "cpu",
    }
    _write_cached_hardware(profile)
    return profile

def get_pytorch_index_url(build: str) -> Optional[str]:
    """
    Returns official PyTorch wheel repository URL for the requested build.
    Builds: 'cpu', 'cu118', 'cu121', 'cu124', 'cu126'
    """
    build = build.lower()
    if build in ("cpu", "default"):
        return "https://download.pytorch.org/whl/cpu"
    if build in ("cu118", "cu121", "cu124", "cu126"):
        return f"https://download.pytorch.org/whl/{build}"
    return None

def validate_cuda_build_compatibility(requested_build: str) -> Tuple[bool, str]:
    """
    Validates whether the requested build (e.g. cu124, cu126) is compatible
    with the installed NVIDIA GPU and driver.
    """
    if requested_build in ("cpu", "default"):
        return True, "CPU build is universally compatible."

    gpu = get_nvidia_gpu_info()
    if not gpu["has_gpu"]:
        return False, "No NVIDIA GPU detected. Please install the CPU build."

    max_cuda = gpu.get("max_cuda_version")
    if not max_cuda:
        return True, "GPU detected, but could not determine max CUDA version from driver."

    # Parse requested CUDA version from e.g. 'cu124' -> 12.4
    m = re.match(r"^cu(\d{2})(\d?)$", requested_build.lower())
    if m:
        major = int(m.group(1))
        minor = int(m.group(2)) if m.group(2) else 0
        req_val = major + minor / 10.0
        try:
            cur_parts = [int(x) for x in max_cuda.split(".")[:2]]
            cur_val = cur_parts[0] + (cur_parts[1] / 10.0 if len(cur_parts) > 1 else 0)
            if cur_val < req_val:
                return False, f"Requested CUDA {req_val} exceeds driver supported CUDA {cur_val}. Update NVIDIA driver."
        except Exception:
            pass

    return True, f"NVIDIA driver supports CUDA {max_cuda}."
