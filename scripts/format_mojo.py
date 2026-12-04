"""Run `mojo format` on every tracked .mojo file; do nothing when there are none.

Bindings bridge generates (`_mojo_<module>.mojo` next to a `bridge.json`) are left alone: bridge
check requires them byte for byte as bridge writes them, and gate formats only a port's own files.
"""

import subprocess
import sys
from pathlib import Path

files = subprocess.run(
    ["git", "ls-files", "-z", "*.mojo"], check=True, capture_output=True, text=True
).stdout.split("\0")
files = [
    f for f in files
    if f and not (Path(f).name.startswith("_mojo_") and (Path(f).parent / "bridge.json").exists())
]
if files:
    sys.exit(subprocess.run(["mojo", "format", "--quiet", *files]).returncode)
