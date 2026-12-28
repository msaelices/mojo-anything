"""The C demo (demo/crc32) still holds: its port matches every recorded case, on a copy (diff
builds the port; the demo's folders stay as committed)."""

import shutil
from pathlib import Path

from mojo_anything import diff, isolate

DEMO = Path(__file__).parents[1] / "demo" / "crc32"


def test_the_crc32_demo_port_matches_its_recording(tmp_path):
    demo = tmp_path / "crc32"
    shutil.copytree(DEMO, demo)
    verdict = diff.diff(demo / "recording", demo / "port", str(demo / "original" / "crc32.c"), isolation=isolate.available())
    assert verdict.matched == verdict.total == 452 and not verdict.groups
