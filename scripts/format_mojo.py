"""Run `mojo format` on every tracked .mojo file; do nothing when there are none.

Bindings bridge generates (`_mojo_<module>.mojo` next to a `bridge.json`) are left alone: bridge
check requires them byte for byte as bridge writes them, and gate formats only a port's own files.
"""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mojo_anything.bridge import ext_name  # noqa: E402 - the name bridge gives its bindings

files = subprocess.run(
    ["git", "ls-files", "-z", "*.mojo"], check=True, capture_output=True, text=True
).stdout.split("\0")


def generated(path: Path) -> bool:
    """Whether bridge wrote this file: `_mojo_<module>.mojo`, the module named in bridge.json."""
    spec = path.parent / "bridge.json"
    if not spec.exists():
        return False
    try:
        module = json.loads(spec.read_text("utf-8"))["module"]
    except (OSError, ValueError, KeyError):
        return False
    return path.name == f"{ext_name(module)}.mojo"


files = [f for f in files if f and not generated(Path(f))]
if files:
    sys.exit(subprocess.run(["mojo", "format", "--quiet", *files]).returncode)
