"""Toolchain smoke tests: Mojo runs, and a Mojo extension module imports in Python."""

import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_mojo_test_suite_runs():
    subprocess.run(["mojo", "run", str(ROOT / "smoke" / "test_smoke.mojo")], check=True)


def test_mojo_extension_module_imports(tmp_path):
    so = tmp_path / "hello_ext.so"
    subprocess.run(
        ["mojo", "build", str(ROOT / "smoke" / "hello_ext.mojo"), "--emit", "shared-lib", "-o", str(so)],
        check=True,
    )
    spec = importlib.util.spec_from_file_location("hello_ext", so)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.add(2, 3) == 5
