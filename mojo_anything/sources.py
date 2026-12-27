"""Community packages built from their source, for the ones whose channel build lags (#66).

A matrix's `sources` names, for its compiler, each package that builds from a pinned commit when
its precompiled build cannot be imported:

    {"name": "emberjson", "repo": "https://github.com/bgreni/EmberJson", "commit": "<40 hex>",
     "license": "Apache-2.0", "package": "emberjson", "needs": ["emberserde"],
     "reaches": ["read_lines", "write_lines", "to_python_object"], "checked": "2026-12-27"}

`package` is the folder, inside the repository, that `mojo package` builds; `needs`, the other
sources it imports (built first, and passed with `-I`); `reaches`, the names whose calls read or
write files, or reach Python or native code (read in its source, by whoever adds the entry): a
port's call to one is a call no type declares, refused by gate as its own would be; a port imports it by the folder's last
name (`src/regex` is `regex`). Nothing is fetched without the user's yes
(`--yes`): `fetch` clones the pinned commit into the cache, checks that the repository's license
file is the one the entry names, and builds `<cache>/build/<compiler>/<module>.mojoc` with the
installed compiler, against the sources it needs and nothing else. `analyze` proposes one where
the channel's build lags. `bridge build` (and gate's own build) trusts no file built earlier: it
builds the packages a port imports again, from the pinned commit's blobs as git's objects hold
them, verified against their hashes and written unfiltered (`pinned_copy`), not from the
checkout's files. The package is compiled into the
extension, so nothing of it ships with the port.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import date
from pathlib import Path


def _cache_root() -> Path:
    # XDG: an empty or relative XDG_CACHE_HOME is ignored.
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    return (Path(xdg) if os.path.isabs(xdg) else Path.home() / ".cache") / "mojo-anything" / "source"


CACHE_DIR = _cache_root()
FIELDS = ("name", "repo", "commit", "license", "package", "needs", "reaches", "checked")
REPO = r"https://github\.com/[\w.-]+/[\w.-]+"  # what a `repo` may be; the only protocol git may use:
PROTOCOLS = ("https",)
GIT_TIMEOUT = 300.0
BUILD_TIMEOUT = 900.0
LOCK_TIMEOUT = 1800.0
# Sentences a license file must hold, by the SPDX identifier an entry names (whitespace aside).
LICENSE_TEXTS = {
    "MIT": ("Permission is hereby granted, free of charge",),
    "Apache-2.0": ("Apache License", "Version 2.0, January 2004"),
    "Apache-2.0 WITH LLVM-exception": ("Apache License", "Version 2.0, January 2004", "LLVM Exceptions"),
    "BSD-3-Clause": ("Redistribution and use in source and binary forms", "Neither the name"),
}
# Terms no license above has: a copyleft license, or BSD-4-Clause's advertising clause.
OTHER_TERMS = ("GNU GENERAL PUBLIC LICENSE", "GNU LESSER GENERAL PUBLIC LICENSE", "GNU AFFERO GENERAL PUBLIC LICENSE",
               "Mozilla Public License", "All advertising materials mentioning features")
LICENSE_NAMES = r"(LICEN[CS]E|COPYING)([-._].*)?"  # LICENSE, LICENSE.md, LICENSE-GPL, COPYING.txt, ...
RESERVED_MODULES = {"std", "python", "builtin", "port"}  # Mojo's own, and the port's


class SourceError(Exception):
    pass


def schema_problems(sources: list, today: date | None = None) -> list[str]:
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
        if any(type(entry[f]) is not str for f in FIELDS if f not in ("needs", "reaches")) or type(entry["needs"]) is not list \
                or type(entry["reaches"]) is not list:
            problems.append(f"{label}: every field is a string, and `needs` and `reaches` lists of names")
            continue
        if any(type(n) is not str or not re.fullmatch(r"[A-Za-z_]\w*", n) for n in entry["reaches"]):
            problems.append(f"{label}: `reaches` lists the names (functions, methods, types) whose calls read or write files, or reach Python or native code")
        if entry["name"] in seen:
            problems.append(f"{label}: listed twice")
        seen.add(entry["name"])
        if not re.fullmatch(REPO, entry["repo"]):
            problems.append(f"{label}: `repo` is a https://github.com/<owner>/<name> URL")
        if not re.fullmatch(r"[0-9a-f]{40}", entry["commit"]):
            problems.append(f"{label}: `commit` is a full 40-character commit id (a pin, not a branch or tag)")
        if entry["license"] not in LICENSE_TEXTS:
            problems.append(f"{label}: license {entry['license']!r} is not one this tool checks ({', '.join(LICENSE_TEXTS)})")
        parts = entry["package"].split("/")
        if not re.fullmatch(r"[\w.-]+(/[\w.-]+)*", entry["package"]) or any(p in (".", "..") for p in parts):
            problems.append(f"{label}: `package` is a folder inside the repository")
        elif not re.fullmatch(r"[A-Za-z_]\w*", module(entry)) or module(entry) in RESERVED_MODULES:
            problems.append(f"{label}: imported as `{module(entry)}`, which is not a name a port can import")
        elif module(entry) in modules:
            problems.append(f"{label}: imported as `{module(entry)}`, as {modules[module(entry)]} is")
        else:
            modules[module(entry)] = entry["name"]
        if any(type(n) is not str or n not in names or n == entry["name"] for n in entry["needs"]):
            problems.append(f"{label}: `needs` lists other sources of this matrix")
        try:
            if date.fromisoformat(entry["checked"]) > (today or date.today()):
                problems.append(f"{label}: `checked` is in the future")
        except ValueError:
            problems.append(f"{label}: `checked` is a date (YYYY-MM-DD)")
    if not problems:
        for entry in sources:
            try:
                order({"mojo": "?", "sources": sources}, entry["name"])
            except SourceError as e:
                problems.append(str(e))
                break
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


def _run(argv: list[str], *, timeout: float, text: bool = True, **kwargs) -> subprocess.CompletedProcess:
    if "input" not in kwargs:
        kwargs["stdin"] = subprocess.DEVNULL
    try:
        return subprocess.run(argv, capture_output=True, text=text, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise SourceError(f"{argv[0]} {argv[1]} took over {timeout:.0f} s") from None
    except OSError as e:
        raise SourceError(f"cannot run {argv[0]}: {e}") from None


def _git(args: list[str], cwd: Path, *, data: bytes | None = None) -> str | bytes:
    """git's output: text, or with `data` (its input) bytes as they are.
    Nothing from the caller's git: no GIT_* variables (GIT_DIR would point it at another
    repository), no global or system config, no hooks; only the protocols a `repo` may use."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_REPLACE_OBJECTS": "1"}
    # The repository's own config can run programs (fsmonitor) or hide changes: none of it.
    config = ["-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "-c", "protocol.allow=never"]
    for protocol in PROTOCOLS:
        config += ["-c", f"protocol.{protocol}.allow=always"]
    if data is not None:
        run = _run(["git", *config, *args], timeout=GIT_TIMEOUT, cwd=cwd, env=env, text=False, input=data)
        if run.returncode != 0:
            raise SourceError(f"git {' '.join(args)}: {run.stderr.decode('utf-8', 'replace').strip()}")
        return run.stdout
    run = _run(["git", *config, *args], timeout=GIT_TIMEOUT, cwd=cwd, env=env)
    if run.returncode != 0:
        raise SourceError(f"git {' '.join(args)}: {(run.stderr or run.stdout).strip()}")
    return run.stdout.strip()


def checkout(entry: dict, cache_dir: Path | None = None) -> Path:
    """The pinned commit's files, in the cache (fetched once; again when the copy is broken)."""
    where = (cache_dir or CACHE_DIR) / f"{entry['name']}-{entry['commit'][:12]}"
    tree = where / "tree"
    if tree.is_dir():
        with contextlib.suppress(SourceError):  # an interrupted fetch leaves no HEAD: fetch again
            if _git(["rev-parse", "HEAD"], tree) == entry["commit"] and not _git(["status", "--porcelain"], tree):
                return tree
    shutil.rmtree(where, ignore_errors=True)
    tree.mkdir(parents=True)
    _git(["init", "-q"], tree)
    _git(["fetch", "-q", "--depth", "1", "--", entry["repo"], entry["commit"]], tree)
    _git(["-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"], tree)
    if _git(["rev-parse", "HEAD"], tree) != entry["commit"]:
        raise SourceError(f"{entry['repo']} did not give commit {entry['commit']}")
    return tree


def pinned_copy(entry: dict, into: Path, cache_dir: Path | None = None) -> Path:
    """The pinned commit's files, from the fetched repository, written into `into` (nothing is
    fetched here). Read from git's objects, verified against their hashes first, not from the
    checkout's files: an edit there, hidden from `git status` or not, does not count. Each file
    is written as its blob holds it (`git cat-file`, which applies no attributes, filters or
    line-ending conversion the repository's own config could set); links and submodules are not
    written."""
    tree = (cache_dir or CACHE_DIR) / f"{entry['name']}-{entry['commit'][:12]}" / "tree"
    why = f"{entry['name']} is not fetched at the commit the matrix pins ({entry['commit'][:12]})"
    if not (tree / ".git").is_dir():
        raise SourceError(why)
    try:
        _git(["fsck", "--full", "--no-dangling", "--no-progress"], tree)
        if _git(["rev-parse", "--verify", "--quiet", entry["commit"] + "^{commit}"], tree) != entry["commit"]:
            raise SourceError(why)
        listing = _git(["ls-tree", "-r", "-z", "--full-tree", entry["commit"]], tree, data=b"")
        files = []
        for record in listing.split(b"\0"):
            if not record:
                continue
            meta, path = record.split(b"\t", 1)
            mode, kind, sha = meta.split()
            if kind == b"blob" and mode in (b"100644", b"100755"):  # not a link (120000) nor a submodule
                files.append((path.decode("utf-8", "surrogateescape"), sha.decode()))
        blobs = _git(["cat-file", "--batch"], tree, data="".join(f"{sha}\n" for _, sha in files).encode())
    except (SourceError, ValueError) as e:
        raise SourceError(f"{why}, or its repository was changed ({str(e)[:200]})") from None
    pos = 0
    for path, sha in files:
        end = blobs.index(b"\n", pos)
        head = blobs[pos:end].split()
        if len(head) != 3 or head[0].decode() != sha or head[1] != b"blob":
            raise SourceError(f"{why}, or its repository was changed (git cat-file gave {blobs[pos:end][:80]!r})")
        size = int(head[2])
        content = blobs[end + 1:end + 1 + size]
        if hashlib.sha1(b"blob %d\0" % size + content).hexdigest() != sha:  # an object swapped after fsck
            raise SourceError(f"{why}, or its repository was changed ({path} is not the blob its commit names)")
        pos = end + 1 + size + 1
        parts = path.split("/")
        if path.startswith("/") or any(p in ("", ".", "..", ".git") for p in parts):
            raise SourceError(f"{entry['name']}: the commit holds a path {path!r} that is not a plain file of the repository")
        target = into.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return into


def check_license(entry: dict, tree: Path) -> list[Path]:
    """The repository's license files, when every one is the license the entry names."""
    found = sorted(p for p in tree.iterdir() if re.fullmatch(LICENSE_NAMES, p.name, re.IGNORECASE))
    if not found:
        raise SourceError(f"{entry['name']}: no license file at {entry['commit'][:12]}: it cannot be used")
    for path in found:
        where = f"{entry['name']}: {path.name} at {entry['commit'][:12]}"
        if path.is_symlink() or not path.is_file():
            raise SourceError(f"{where} is a link or not a file: the license must be the repository's own file")
        text = " ".join(path.read_text("utf-8", errors="replace").split())
        missing = [s for s in LICENSE_TEXTS[entry["license"]] if s.lower() not in text.lower()]
        other = [s for s in OTHER_TERMS if s.lower() in text.lower()]
        if missing or other:
            why = f"it lacks {missing[0]!r}" if missing else f"it names {other[0]!r}"
            raise SourceError(f"{where} is not the {entry['license']} license the matrix names: {why}")
    return found


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", "utf-8")
    os.replace(tmp, path)


def build(entry: dict, tree: Path, out_dir: Path, needs: list[dict], *, mojo: str = "mojo") -> Path:
    """Build the entry's package into `out_dir/<module>.mojoc` (the file's name is the name it is
    imported by), against the built packages of `needs` only, so a missing `needs` shows."""
    source = (tree / entry["package"]).resolve()
    if not source.is_relative_to(tree.resolve()) or not (source / "__init__.mojo").is_file():
        raise SourceError(f"{entry['name']}: {entry['package']} is not a Mojo package (no __init__.mojo) at {entry['commit'][:12]}")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{module(entry)}.mojoc"
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".build-") as tmp:
        deps = Path(tmp) / "deps"
        deps.mkdir()
        for dep in needs:
            shutil.copy2(out_dir / f"{module(dep)}.mojoc", deps / f"{module(dep)}.mojoc")
        built = Path(tmp) / target.name
        run = _run([mojo, "package", str(source), "-o", str(built), "-I", str(deps)], timeout=BUILD_TIMEOUT)
        if run.returncode != 0 or not built.is_file():
            errors = [line for line in (run.stdout + run.stderr).splitlines() if "error:" in line]
            raise SourceError(f"{entry['name']} does not build at {entry['commit'][:12]}: {len(errors)} errors, first: "
                              + (errors[0] if errors else (run.stderr or run.stdout).strip()[:300]))
        os.replace(built, target)  # whole, or not at all
    return target


def _key(matrix: dict, entry: dict) -> str:
    """What a build of `entry` depends on: its repository, commit and folder, and those of
    everything it needs."""
    parts = [entry["repo"], entry["commit"], entry["package"]] + [_key(matrix, by_name(matrix)[n]) for n in sorted(entry["needs"])]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


@contextlib.contextmanager
def _locked(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + LOCK_TIMEOUT
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SourceError(f"another source build holds {directory / '.lock'}") from None
                time.sleep(0.2)
        yield
    finally:
        os.close(fd)


def fetch(matrix: dict, name: str, compiler: str, *, cache_dir: Path | None = None, mojo: str = "mojo") -> Path:
    """Fetch, check and build `name` and what it needs; the folder to build a port against.
    A package is rebuilt when its commit, or that of anything it needs, changed (`built.json`
    keeps what each build depended on), or when the compiler did (one folder per compiler)."""
    problems = schema_problems(matrix.get("sources"))
    if problems:
        raise SourceError("the matrix's sources are not well formed: " + "; ".join(problems))
    cache_dir = cache_dir or CACHE_DIR
    out_dir = cache_dir / "build" / compiler
    with _locked(cache_dir):
        stamp_path = out_dir / "built.json"
        try:
            stamp = json.loads(stamp_path.read_text("utf-8"))
            stamp = stamp if type(stamp) is dict else {}
        except (OSError, ValueError):
            stamp = {}  # none yet, or unreadable: everything is built again
        steps = order(matrix, name)
        for entry in steps:
            tree = checkout(entry, cache_dir)
            check_license(entry, tree)
            key = _key(matrix, entry)
            if stamp.get(entry["name"]) == key and (out_dir / f"{module(entry)}.mojoc").is_file():
                continue
            # Gone before it is rebuilt: a failed build leaves no older one beside what changed.
            (out_dir / f"{module(entry)}.mojoc").unlink(missing_ok=True)
            if stamp.pop(entry["name"], None) is not None:
                _write_json(stamp_path, stamp)
            needs = order(matrix, entry["name"])[:-1]
            build(entry, tree, out_dir, needs, mojo=mojo)
            stamp[entry["name"]] = key
            _write_json(stamp_path, stamp)
    return out_dir
