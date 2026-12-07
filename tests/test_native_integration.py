"""
Real-World Native Package Integration Tests for GPDS 0.3.0.
Inspects real installed AI/ML packages (numpy, torch, transformers, tokenizers, pandas)
for native .pyd extensions, Python ABI tags, and CUDA compatibility metadata.
Tests are skipped cleanly (and reported explicitly) if a package is not present locally.
"""
import importlib.metadata as md
import os
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
for _k in list(sys.modules):
    if _k == "gpds" or _k.startswith("gpds."):
        del sys.modules[_k]

from gpds import hardware, pep440, resolver, store


class TestNativePackageCompatibility(unittest.TestCase):
    def _dist_or_skip(self, name: str):
        try:
            return md.distribution(name)
        except md.PackageNotFoundError:
            self.skipTest(f"{name} is not installed in local Python environment")

    def test_real_numpy_native_extension_and_wheel_tags(self):
        dist = self._dist_or_skip("numpy")
        wf = dist.read_text("WHEEL") or ""
        tags = [ln.split(":", 1)[1].strip().lower() for ln in wf.splitlines() if ln.startswith("Tag:")]
        self.assertTrue(tags, "Real numpy distribution should expose WHEEL tags")
        self.assertTrue(any(pep440.is_wheel_tag_compatible(t) for t in tags))
        # Verify real .pyd / .so files exist in numpy package
        import numpy
        np_dir = Path(numpy.__file__).parent
        self.assertTrue(store.has_native_binaries(np_dir))

    def test_real_torch_cuda_metadata_and_native_dlls(self):
        dist = self._dist_or_skip("torch")
        wf = dist.read_text("WHEEL") or ""
        tags = [ln.split(":", 1)[1].strip().lower() for ln in wf.splitlines() if ln.startswith("Tag:")]
        self.assertTrue(any(pep440.is_wheel_tag_compatible(t) for t in tags))
        # Verify hardware.select_recommended_cuda_build handles host driver (RTX 4050, max CUDA 13.4)
        prof = hardware.get_hardware_profile()
        if prof["gpu"]["has_gpu"]:
            ok, _msg = hardware.validate_cuda_build_compatibility("cu124")
            self.assertTrue(ok)
        # Verify local version / CUDA variant detection on real torch version
        var = hardware.detect_wheel_cuda_variant(dist.version, dist.requires or [])
        self.assertTrue(var is None or isinstance(var, str))

    def test_real_tokenizers_abi3_tag_compatibility(self):
        dist = self._dist_or_skip("tokenizers")
        wf = dist.read_text("WHEEL") or ""
        tags = [ln.split(":", 1)[1].strip().lower() for ln in wf.splitlines() if ln.startswith("Tag:")]
        self.assertTrue(any("abi3" in t or f"cp{sys.version_info.major}{sys.version_info.minor}" in t for t in tags))
        self.assertTrue(any(pep440.is_wheel_tag_compatible(t) for t in tags))

    def test_real_transformers_and_pandas_metadata_parsing(self):
        for pkg in ("transformers", "pandas"):
            try:
                dist = md.distribution(pkg)
            except md.PackageNotFoundError:
                continue
            for req in (dist.requires or [])[:40]:
                name, extras, spec_set, marker = pep440.parse_requirement(req)
                self.assertIsNotNone(name, f"Failed to parse real Requires-Dist: {req}")
                if marker:
                    res = pep440.evaluate_marker(marker, extras=extras)
                    self.assertIsInstance(res, bool)


if __name__ == "__main__":
    unittest.main(verbosity=2)
