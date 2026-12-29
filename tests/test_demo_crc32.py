"""The C demo (demo/crc32) still holds, on this machine's compiler.

A C recording names its compiler, and diff trusts it only on that one. So the test records the
unit again here, from the demo's `inputs.jsonl` (recording is deterministic), requires the very
cases that are committed, and runs diff on the port against them: the committed recording holds
on this compiler too, and the port matches it."""

import shutil
from pathlib import Path

from mojo_anything import diff, isolate
from mojo_anything.c_record import record_c
from mojo_anything.record import _read_inputs

DEMO = Path(__file__).parents[1] / "demo" / "crc32"


def test_the_crc32_demo_recording_holds_here_and_its_port_matches_it(tmp_path):
    demo = tmp_path / "crc32"
    shutil.copytree(DEMO, demo, ignore=shutil.ignore_patterns("recording"))
    fresh = tmp_path / "recording"
    record_c(str(demo / "original" / "crc32.c"), fresh, inputs=_read_inputs(demo / "inputs.jsonl"))
    assert (fresh / "cases.jsonl").read_bytes() == (DEMO / "recording" / "cases.jsonl").read_bytes()
    verdict = diff.diff(fresh, demo / "port", str(demo / "original" / "crc32.c"), isolation=isolate.available())
    assert verdict.matched == verdict.total == 452 and not verdict.groups
