"""CPython's colorsys, ported to Mojo end to end (#16), kept as a regression check.

The port is slower than the original (its calls do less work than crossing the bridge) and is
not used for anything; it is kept because it exercises what was hard to get right: results that
are an int or a float depending on the arguments (`Tuple[PythonObject, ...]`), ints beyond 64
bits, Python's float `%` and `int()`, and float arithmetic that must not be fused into FMAs
(`--fp-mode contract=off`). A change to bridge, to the bindings or to the compiler that breaks
any of them fails here. The write-up is `fixtures/colorsys/WRITEUP.md`.

Both halves count: diff's recorded cases alone catch the exact-int path for ints beyond 2**52;
fuzz (seed 16, hypothesis pinned by pixi.lock) alone catches the `int(h*6) % 6` branch for
values past 9e18 and a truncation that rounds negative hues.

The committed recording carries the time zone and locale of the machine that made it, which diff
rightly refuses elsewhere (CI runs in UTC). So the test records the original again where it runs,
with the same inputs, count and seed, checks that the fresh cases are the committed ones byte for
byte (the original still behaves as recorded; only the committed `cases.jsonl` is used, its
sidecar's hash checked), and compares the port against the fresh recording.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from mojo_anything import bridge
from mojo_anything.diff import diff
from mojo_anything.record import record
from mojo_anything.fuzz import fuzz

FIXTURE = Path(__file__).parent / "fixtures" / "colorsys"


def test_the_colorsys_port_still_matches_its_original(tmp_path):
    root = tmp_path / "colorsys"
    shutil.copytree(FIXTURE, root)  # building writes into the port's folder: not into the repo's
    bridge.build(root / "port")
    target = str(root / "original" / "colorsys.py")
    recording = tmp_path / "recording"
    record(target, recording, inputs=root / "inputs.jsonl", count=200, seed=0)
    committed = (FIXTURE / "recording" / "cases.jsonl").read_bytes()
    sidecar = json.loads((FIXTURE / "recording" / "recording.json").read_text())
    assert sidecar["cases"]["sha256"] == hashlib.sha256(committed).hexdigest()  # the fixture is whole
    assert (recording / "cases.jsonl").read_bytes() == committed  # record's order is seeded
    result = diff(recording, root / "port", target)
    assert result.passed, result.first_line()
    fresh = fuzz(recording, root / "port", target, seed=16, examples=100)
    assert fresh.passed, fresh.first_line()
