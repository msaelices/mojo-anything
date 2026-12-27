"""Print what changed in the package snapshots since the last commit, apart from the fetch date
(nothing when only the date did): used by the weekly job (.github/workflows/packages.yml)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MATRICES = ROOT / "mojo_anything" / "capabilities"


def committed(path: Path) -> dict | None:
    run = subprocess.run(["git", "show", f"HEAD:{path.relative_to(ROOT).as_posix()}"], cwd=ROOT, capture_output=True, text=True)
    return json.loads(run.stdout) if run.returncode == 0 else None


def changes(before: dict | None, after: dict) -> list[str]:
    """What differs between two snapshots (`packages` of a matrix), apart from `fetched`."""
    before = before or {}
    old = {e["name"]: e for e in before.get("entries", [])}
    new = {e["name"]: e for e in after.get("entries", [])}
    out = [f"{name} added ({new[name]['status']})" for name in sorted(new.keys() - old.keys())]
    out += [f"{name} removed" for name in sorted(old.keys() - new.keys())]
    for name in sorted(old.keys() & new.keys()):
        a, b = old[name], new[name]
        if a.get("status") != b.get("status"):
            out.append(f"{name} {a.get('status')} -> {b.get('status')}")
        elif a != b:
            out.append(f"{name} {a.get('latest')} -> {b.get('latest')}" if a.get("latest") != b.get("latest") else f"{name} changed")
    for key in ("channel", "compiler"):
        if before.get(key) != after.get(key):
            out.append(f"{key} {before.get(key)} -> {after.get(key)}")
    return out


def main() -> int:
    found = []
    for path in sorted(MATRICES.glob("mojo-*.json")):
        after = json.loads(path.read_text("utf-8")).get("packages")
        if after is None:
            continue
        before = (committed(path) or {}).get("packages")
        found += [f"{path.stem}: {c}" for c in changes(before, after)]
    print("; ".join(found))
    return 0


if __name__ == "__main__":
    sys.exit(main())
