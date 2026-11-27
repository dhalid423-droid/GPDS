"""
Hardware and CUDA/CPU acceleration detection and build resolution.
"""
import os
import re
import shutil
import subprocess
import sys
from typing import Dict, Any, Optional, Tuple

def get_cuda_toolkit_info() -> Dict[str, Any]:
    """Detect local CUDA Toolkit installation (nvcc, CUDA_PATH)."""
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

    return {
        "installed": bool(toolkit_version or cuda_path),
        "cuda_path": cuda_path,
        "nvcc": nvcc,
        "version": toolkit_version,
    }

def get_nvidia_gpu_info() -> Dict[str, Any]:
    """Detect NVIDIA GPU hardware, driver version, and driver-supported maximum CUDA version."""
    smi = shutil.which("nvidia-smi")
    if not smi and os.name == "nt":
        # Check standard System32 location
        cand = r"C:\Windows\System32\nvidia-smi.exe"
        if os.path.isfile(cand):
            smi = cand

    if not smi:
        return {
            "has_gpu": False,
            "gpu_name": None,
            "driver_version": None,
            "max_cuda_version": None,
        }

    gpu_name = None
    driver_version = None
    max_cuda_version = None

    try:
        r = subprocess.run(
            [smi, "--query-gpu=gpu_name,driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            first_line = r.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) >= 2:
                gpu_name = parts[0]
                driver_version = parts[1]
    except Exception:
        pass

    try:
        r_head = subprocess.run([smi], capture_output=True, text=True, timeout=5)
        if r_head.returncode == 0:
            m = re.search(r"CUDA Version:\s*([\d.]+)", r_head.stdout)
            if not m:
                m = re.search(r"CUDA UMD Version:\s*([\d.]+)", r_head.stdout)
            if m:
                max_cuda_version = m.group(1)
    except Exception:
        pass

    return {
        "has_gpu": bool(gpu_name),
        "gpu_name": gpu_name,
        "driver_version": driver_version,
        "max_cuda_version": max_cuda_version,
    }

def get_hardware_profile() -> Dict[str, Any]:
    """Return consolidated CPU/GPU/CUDA hardware profile."""
    gpu = get_nvidia_gpu_info()
    toolkit = get_cuda_toolkit_info()
    return {
        "gpu": gpu,
        "cuda_toolkit": toolkit,
        "recommended_build": "cu124" if gpu.get("has_gpu") else "cpu",
    }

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
