"""Workers leave no core dump: a crash of the code they run is an outcome, often planted. Each
worker is not dumpable (its /proc/<pid>/environ then belongs to root) and has a core limit of 0."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from mojo_anything import c_record, c_unit, diff, isolate, record

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="dumpability and /proc/<pid> are Linux's")
C = Path(__file__).parent / "fixtures" / "c"


def _no_core_dumps(pid: int) -> None:
    assert os.stat(f"/proc/{pid}/environ").st_uid == 0, "dumpable"  # not dumpable: the kernel makes it root's
    assert re.search(r"^Max core file size\s+0\s", Path(f"/proc/{pid}/limits").read_text(), re.M)


def test_the_c_worker(tmp_path):
    library = c_unit.compile_library(C / "checks.c", tmp_path / "libchecks.so")
    with c_record.CLibrary(library, c_unit.read_unit(C / "checks.c").describe()) as lib:
        _no_core_dumps(lib.proc.pid)


def test_record_s_worker(tmp_path):
    unit = tmp_path / "unit.py"
    unit.write_text("def f(x: int) -> int:\n    return x\n")
    original = record.Original(str(unit), 5.0, 60.0)
    original._start()
    try:
        _no_core_dumps(original.proc.pid)
    finally:
        original._stop()


def test_the_port_worker(tmp_path):
    shim = tmp_path / "shim.py"  # any module stands in for a port's shim: the worker is what is checked
    shim.write_text("def f(x):\n    return x\n")
    port = diff.Port(shim, "unit", str(tmp_path / "unit.py"), tmp_path, tmp_path / "rec", None, 5.0, 60.0)
    try:
        port._start()
    except Exception:
        pass  # loading a stand-in may be refused; the worker runs all the same
    try:
        assert port.proc is not None and port.proc.is_alive()
        _no_core_dumps(port.proc.pid)
    finally:
        port._stop()


def test_a_program_gate_or_a_probe_runs_keeps_the_zero_limit():
    run = subprocess.run(["sh", "-c", "ulimit -c"], capture_output=True, text=True, preexec_fn=isolate.no_core_files)
    assert run.stdout.strip() == "0"
