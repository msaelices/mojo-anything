"""Fixtures several test files share."""

import shutil
from pathlib import Path

import pytest

from mojo_anything import bridge, record

FIXTURES = Path(__file__).parent / "fixtures"
GRAPH_SHARE = FIXTURES / "hierarchies" / "graph_share.py"


@pytest.fixture(scope="session")
def graph_kit(tmp_path_factory):
    """graph_share recorded (recording@4), with its port and a wrong one built: each of the wrong
    port's methods gets the original's sharing wrong (a copy of a shared node, one node for two
    built apart, a node an earlier call built, a copy of the node the call is on)
    (docs/hierarchies.md, part 2)."""
    root = tmp_path_factory.mktemp("graph_share")
    (root / "unit").mkdir()
    target = str(root / "unit" / GRAPH_SHARE.name)
    shutil.copy(GRAPH_SHARE, target)
    record.record(target, root / "rec", count=30)
    for variant in ("port", "wrong"):
        out = root / variant
        bridge.new(target, out)
        shutil.copy(FIXTURES / "hierarchies" / f"graph_share_{variant + '_' if variant == 'wrong' else ''}port.mojo", out / "port.mojo")
        assert bridge.build(out)["compiler_warnings"] == []
    return root, target
