"""Runner imports must not override the operator's CUDA device selection."""
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("configured_device", ["", "2", None])
def test_runner_imports_preserve_cuda_visible_devices(configured_device):
    source_root = Path(__file__).resolve().parents[1] / "src"
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(source_root), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    if configured_device is None:
        env.pop("CUDA_VISIBLE_DEVICES", None)
    else:
        env["CUDA_VISIBLE_DEVICES"] = configured_device

    check = """
import os
before = os.environ.get('CUDA_VISIBLE_DEVICES')
import cafcl.native_primary
import cafcl.fedclass_primary
assert os.environ.get('CUDA_VISIBLE_DEVICES') == before, (before, os.environ.get('CUDA_VISIBLE_DEVICES'))
"""
    result = subprocess.run(
        [sys.executable, "-c", check], env=env, text=True,
        capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
