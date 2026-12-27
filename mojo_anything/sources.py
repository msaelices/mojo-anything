"""Community packages built from their source, for the ones whose channel build lags (#66).

A matrix's `sources` names, for its compiler, each package that builds from a pinned commit when
its precompiled build cannot be imported:

    {"name": "emberjson", "repo": "https://github.com/bgreni/EmberJson", "commit": "<40 hex>",
     "license": "Apache-2.0", "package": "emberjson", "needs": ["emberserde"],
     "checked": "2026-12-27"}

`package` is the folder, inside the repository, that `mojo package` builds; `needs`, the other
sources it imports (built first, and passed with `-I`); a port imports it by the folder's last
name (`src/regex` is `regex`). Nothing is fetched without the user's yes
(`--yes`): `fetch` clones the pinned commit into the cache, checks that the repository's license
file is the one the entry names, and builds `<cache>/build/<compiler>/<module>.mojoc` with the installed
compiler. A port then builds against that folder (`bridge build`, #66 step 2); the package is
compiled into the extension, so nothing of it ships with the port.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "mojo-anything" / "source"
FIELDS = ("name", "repo", "commit", "license", "package", "needs", "checked")
GIT_TIMEOUT = 300.0
BUILD_TIMEOUT = 900.0
# How a license file starts, by the SPDX identifier an entry names (its first non-blank words).
LICENSE_TEXTS = {
    "MIT": ("MIT License",),
    "Apache-2.0": ("Apache License",),
    "Apache-2.0 WITH LLVM-exception": ("Apache License",),
    "BSD-3-Clause": ("BSD 3-Clause License",),
}
LICENSE_FILES = ("LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE", "COPYING")


class SourceError(Exception):
    pass


def schema_problems(sources: list) -> list[str]:
    """What is wrong with a matrix's `sources`."""
    problems = []
    if type(sources) is not list:
        return ["`sources` is a list"]
    names = {e.get("name") for e in sources if type(e) is dict}
    seen, modules = set(), {}
    for i, entry in enumerate(sources):
        label = f"sources[{i}] {entry.get('name') if type(entry) is dict else entry!r}"
        if type(entry) is not dict or set(entry) != set(FIELDS):
            problems.append(f"{label}: needs exactly {', '.join(FIELDS)}")
            continue
        if entry["name"] in seen:
            problems.append(f"{label}: listed twice")
        seen.add(entry["name"])
        if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", entry["repo"]):
            problems.append(f"{label}: `repo` is a https://github.com/<owner>/<name> URL")
        if not re.fullmatch(r"[0-9a-f]{40}", entry["commit"]):
            problems.append(f"{label}: `commit` is a full 40-character commit id (a pin, not a branch or tag)")
        if entry["license"] not in LICENSE_TEXTS:
            problems.append(f"{label}: license {entry['license']!r} is not one this tool checks ({', '.join(LICENSE_TEXTS)})")
        if not re.fullmatch(r"[\w.-]+(/[\w.-]+)*", entry["package"]) or ".." in entry["package"].split("/"):
            problems.append(f"{label}: `package` is a folder inside the repository")
        elif module(entry) in modules:
            problems.append(f"{label}: imported as `{module(entry)}`, as {modules[module(entry)]} is")
        else:
            modules[module(entry)] = entry["name"]
        if type(entry["needs"]) is not list or any(n not in names or n == entry["name"] for n in entry["needs"]):
            problems.append(f"{label}: `needs` lists other sources of this matrix")
        try:
            date.fromisoformat(entry["checked"])
        except (TypeError, ValueError):
            problems.append(f"{label}: `checked` is a date (YYYY-MM-DD)")
    return problems


def module(entry: dict) -> str:
    """The name a port imports it by: its package folder's (`src/regex` is `regex`)."""
    return entry["package"].rstrip("/").split("/")[-1]


def by_name(matrix: dict) -> dict[str, dict]:
    return {e["name"]: e for e in matrix.get("sources", [])}


def order(matrix: dict, name: str) -> list[dict]:
    """`name`'s source and the ones it needs, each after what it needs."""
    sources = by_name(matrix)
    if name not in sources:
        known = ", ".join(sorted(sources)) or "none"
        raise SourceError(f"no source build of {name!r} for Mojo {matrix['mojo']} (known: {known})")
    out: list[dict] = []

    def visit(n: str, path: tuple[str, ...]) -> None:
        if n in path:
            raise SourceError(f"the sources need each other: {' -> '.join(path + (n,))}")
        if any(e["name"] == n for e in out):
            return
        for dep in sources[n]["needs"]:
            visit(dep, path + (n,))
        out.append(sources[n])

    visit(name, ())
    return out


def plan(matrix: dict, name: str) -> str:
    """What `fetch` would do, for the user to say yes to."""
    lines = [f"{name}: built from source for Mojo {matrix['mojo']}, nothing is fetched without --yes:"]
    for e in order(matrix, name):
        lines.append(f"  {e['name']}: {e['repo']} at {e['commit'][:12]}, license {e['license']}, folder {e['package']} (checked {e['checked']})")
    return "\n".join(lines)


def _git(args: list[str], cwd: Path) -> str:
    run = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=GIT_TIMEOUT,
                         env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if run.returncode != 0:
        raise SourceError(f"git {' '.join(args)}: {(run.stderr or run.stdout).strip()}")
    return run.stdout.strip()


def checkout(entry: dict, cache_dir: Path = CACHE_DIR) -> Path:
    """The pinned commit's files, in the cache (cloned once)."""
    where = cache_dir / f"{entry['name']}-{entry['commit'][:12]}"
    tree = where / "tree"
    if tree.is_dir() and _git(["rev-parse", "HEAD"], tree) == entry["commit"] and not _git(["status", "--porcelain"], tree):
        return tree
    shutil.rmtree(where, ignore_errors=True)
    tree.mkdir(parents=True)
    _git(["init", "-q"], tree)
    _git(["fetch", "-q", "--depth", "1", entry["repo"], entry["commit"]], tree)
    _git(["-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"], tree)
    if _git(["rev-parse", "HEAD"], tree) != entry["commit"]:
        raise SourceError(f"{entry['repo']} did not give commit {entry['commit']}")
    return tree


def check_license(entry: dict, tree: Path) -> Path:
    """The repository's license file, when it is the license the entry names."""
    for name in LICENSE_FILES:
        path = tree / name
        if path.is_file():
            text = " ".join(path.read_text("utf-8", errors="replace").split())
            if any(text.startswith(start) or text.lstrip("= ").startswith(start) for start in LICENSE_TEXTS[entry["license"]]):
                return path
            raise SourceError(f"{entry['name']}: {name} at {entry['commit'][:12]} is not the {entry['license']} license the matrix names")
    raise SourceError(f"{entry['name']}: no license file at {entry['commit'][:12]}: it cannot be used")


def build(entry: dict, tree: Path, out_dir: Path, *, mojo: str = "mojo") -> Path:
    """Build the entry's package into `out_dir/<module>.mojoc` (the file's name is the name it
    is imported by), against what is already there."""
    source = (tree / entry["package"]).resolve()
    if not source.is_relative_to(tree.resolve()) or not (source / "__init__.mojo").is_file():
        raise SourceError(f"{entry['name']}: {entry['package']} is not a Mojo package (no __init__.mojo) at {entry['commit'][:12]}")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{module(entry)}.mojoc"
    run = subprocess.run([mojo, "package", str(source), "-o", str(target), "-I", str(out_dir)],
                         capture_output=True, text=True, timeout=BUILD_TIMEOUT)
    if run.returncode != 0:
        errors = [line for line in (run.stdout + run.stderr).splitlines() if "error:" in line]
        raise SourceError(f"{entry['name']} does not build at {entry['commit'][:12]}: {len(errors)} errors, first: "
                          + (errors[0] if errors else (run.stderr or run.stdout).strip()[:300]))
    return target


def fetch(matrix: dict, name: str, compiler: str, *, cache_dir: Path | None = None, mojo: str = "mojo") -> Path:
    """Fetch, check and build `name` and what it needs; the folder to build a port against.
    Rebuilt only when a source or the compiler changed (`built.json` says what built it)."""
    cache_dir = cache_dir or CACHE_DIR
    out_dir = cache_dir / "build" / compiler
    stamp_path = out_dir / "built.json"
    stamp = json.loads(stamp_path.read_text("utf-8")) if stamp_path.is_file() else {}
    rebuilt: set[str] = set()
    for entry in order(matrix, name):
        tree = checkout(entry, cache_dir)
        check_license(entry, tree)
        fresh = stamp.get(entry["name"]) == entry["commit"] and (out_dir / f"{module(entry)}.mojoc").is_file()
        if fresh and not rebuilt & set(entry["needs"]):  # what it needs was not rebuilt either
            continue
        stamp.pop(entry["name"], None)  # not built until it is
        build(entry, tree, out_dir, mojo=mojo)
        rebuilt.add(entry["name"])
        stamp[entry["name"]] = entry["commit"]
        stamp_path.write_text(json.dumps(stamp, indent=2, sort_keys=True) + "\n", "utf-8")
    return out_dir
