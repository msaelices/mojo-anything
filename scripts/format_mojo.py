"""Run `mojo format` on every tracked .mojo file; do nothing when there are none."""

import subprocess
import sys

files = subprocess.run(
    ["git", "ls-files", "-z", "*.mojo"], check=True, capture_output=True, text=True
).stdout.split("\0")
files = [f for f in files if f]
if files:
    sys.exit(subprocess.run(["mojo", "format", "--quiet", *files]).returncode)
