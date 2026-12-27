"""Say what changed in the package snapshots since the last commit, apart from the fetch date:
used by the weekly job (.github/workflows/packages.yml).

Prints nothing when only the date changed. Otherwise the first line is a summary (`3 changes`)
and each following line one change (`mojo-1.3: emberjson lags -> imports`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def committed(root: Path, path: Path) -> dict | None:
    """The file as HEAD has it, or None when HEAD has none."""
    run = subprocess.run(["git", "show", f"HEAD:{path.relative_to(root).as_posix()}"], cwd=root, capture_output=True, text=True)
    return json.loads(run.stdout) if run.returncode == 0 else None


def _one_line(value) -> str:
    # The values come from a third-party channel: no newline may reach the job's outputs.
    return " ".join(str(value).split())


def changes(before: dict | None, after: dict | None) -> list[str]:
    """What differs between two snapshots (`packages` of a matrix), apart from `fetched`."""
    if after is None:
        return ["packages removed"] if before else []
    before = before or {}
    old = {e["name"]: e for e in before.get("entries", [])}
    new = {e["name"]: e for e in after.get("entries", [])}
    out = [f"{name} added ({new[name].get('status')})" for name in sorted(new.keys() - old.keys())]
    out += [f"{name} removed" for name in sorted(old.keys() - new.keys())]
    for name in sorted(old.keys() & new.keys()):
        a, b = old[name], new[name]
        field = next((f for f in ("status", "latest", "imports") if a.get(f) != b.get(f)), None)
        if field:
            out.append(f"{name} {field} {a.get(field)} -> {b.get(field)}" if field != "status" else f"{name} {a.get(field)} -> {b.get(field)}")
        elif a != b:
            out.append(f"{name} changed ({', '.join(sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k)))})")
    for key in ("channel", "compiler"):
        if before.get(key) != after.get(key):
            out.append(f"{key} {before.get(key)} -> {after.get(key)}")
    return [_one_line(c) for c in out]


def found(root: Path = ROOT) -> list[str]:
    out = []
    for path in sorted((root / "mojo_anything" / "capabilities").glob("mojo-*.json")):
        after = json.loads(path.read_text("utf-8")).get("packages")
        before = (committed(root, path) or {}).get("packages")
        out += [f"{path.stem}: {c}" for c in changes(before, after)]
    return out


def main(root: Path = ROOT) -> int:
    lines = found(root)
    if lines:
        print(f"{len(lines)} change{'s' if len(lines) != 1 else ''}")
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
