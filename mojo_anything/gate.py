"""`gate`: the definition of done. One command that decides whether a port can ship.

    python -m mojo_anything.gate <recording dir> <port dir> --target <unit.py> [--seed N] [--held-out N] [--json]

Every check below must pass; a check that cannot run fails. Each failure says why and what to do.

- `baseline`: `gate.json` (next to the recording) is readable, and not lower than the committed one.
- `recording`: every recorded case matches (`diff`, with its own checks: the recording verifies,
  the build is current, the port is isolated from the original).
- `recording-pinned`: the recording is the one the last pass checked (recorded cases unchanged,
  cases appended by fuzz only ever added), unless `--recording-changed`.
- `recording-rerun`: the original, run again in a fresh process on every recorded call, still
  does what the recording says (a recording rewritten with fresh hashes, or one the clock made
  stale, is caught here).
- `held-out-fresh`: fresh inputs drawn from the original's signature match (`fuzz`, seeded).
- `held-out-near`: each recorded call with one argument changed matches.
- `known-diffs`: no more accepted differences than at the last pass (`--accept-known-diffs N`).
- `format`: `mojo format` leaves the port's Mojo files as they are.
- `build-warnings`: the port, built again in a scratch folder, builds with no warning.
- `tests`, `tests-ratchet`: the port's own Mojo tests (`test_*.mojo` in its folder) pass, and
  there are no fewer tests or assertions than at the last pass.
- `stubs`: no function is left as bridge's stub.
- `arena`: a port of classes whose fields hold instances reaches their nodes only through
  `arena[id]` and `arena.add(node)` (docs/hierarchies.md, part 2).
- `python-calls`: every direct call into Python or native code is declared, with a reason, in
  `python-calls.jsonl` in the port folder.
- `port-files`: the port folder holds only Mojo code, bridge's files and the declarations.
- `literals`: the port does not spell recorded results the original never spells.
- `recording-mention`: the port does not mention the recording's files.
- `original-mention`: the port does not import or name the original.
- `self-contained`, `self-contained-run`: the port runs without mojo-anything: its Mojo code does
  not name it, and its shim imports and runs the recorded calls with nothing but the port folder
  and Python's standard library.

For a C unit (#19), the same checks run on its port.mojo, except python-calls, class-fields,
arena and self-contained-run, which do not apply (docs/gate.md).

On a pass, the baseline (`gate.json`, next to the recording: commit it) is updated: test and
assertion counts and the number of known differences only ever ratchet, and the recording is
pinned. Every loosening is on the verdict's first line.
"""

from __future__ import annotations

from mojo_anything import command

import argparse
import array
import ast
import copy
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mojo_anything import bridge, diff, fuzz
from mojo_anything.isolate import no_core_files
from mojo_anything.cases import (CASES_FILE, NUMPY_DTYPES, SCHEMA_GRAPHS, SIDECAR_FILE, Case, UnencodableValue, _atomic_write, _call_key,
                                 _schema, copy_value, encode_value, is_ndarray, ndarray_dtype, numbered, read_recording,
                                 view_typecode)
from mojo_anything.diff import KNOWN_DIFFS_FILE, Port, _accepted_by, compare, denied_paths, preflight, run_on_port
from mojo_anything.lock import LOCK_FILE
from mojo_anything.verify import rerun_mismatches
from mojo_anything.record import DEFAULT_LOAD_TIMEOUT, DEFAULT_TIMEOUT, Original, RecordFailed, call_original

BASELINE_FILE = "gate.json"
DECLARED_FILE = "python-calls.jsonl"
DEFAULT_HELD_OUT = 50  # fresh inputs per function
TEST_TIMEOUT = 600.0
BUILD_TIMEOUT = 900.0
STUB_MARK = "is not ported yet"
LITERAL_ESCAPE = re.compile(r"#\s*gate:\s*literal\b:?\s*(.*)")
RECORDING_NAMES = ("cases.jsonl", "recording.json", KNOWN_DIFFS_FILE, BASELINE_FILE)
TEST_DEF = re.compile(r"^def\s+(test_\w+)\s*\(", re.M)
OTHER_FILES: tuple[str, ...] = ()  # files a port folder may hold besides Mojo code and bridge's own: none


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""  # what was found
    fix: str = ""  # what to do


@dataclass
class Result:
    checks: list[Check] = field(default_factory=list)
    loosened: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # said on the first line, not loosenings
    seed: int = 0
    baseline: dict | None = None  # the last pass's, if any
    updated: bool = False  # this pass wrote a new baseline

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.ok for c in self.checks)

    @property
    def failed(self) -> list[str]:
        return [c.name for c in self.checks if not c.ok]

    def first_line(self) -> str:
        line = "gate: PASS" if self.passed else f"gate: FAIL ({', '.join(self.failed)})"
        notes = list(self.loosened) + list(self.notes)
        if self.baseline is None:
            notes.append(f"no {BASELINE_FILE} yet: nothing to ratchet against" + ("; this pass sets it" if self.passed else ""))
        return line + f" [{'; '.join(notes)}]"

    def text(self) -> str:
        out = [self.first_line(), ""]
        for c in self.checks:
            out.append(f"  {'ok  ' if c.ok else 'FAIL'}  {c.name}" + (f": {c.detail}" if c.detail else ""))
            if not c.ok and c.fix:
                out.append(f"        fix: {c.fix}")
        return "\n".join(out)

    def to_json(self) -> dict:
        return {"verdict": "pass" if self.passed else "fail", "seed": self.seed, "loosened": self.loosened, "baseline": self.baseline,
                "updated": self.updated, "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail, "fix": c.fix} for c in self.checks]}


# ---------------------------------------------------------------------------------------------
# The port's own Mojo files
# ---------------------------------------------------------------------------------------------


def _read(path: Path) -> str:
    return path.read_text("utf-8", errors="replace")


def generated_files(port_dir: Path) -> set[str]:
    if not (port_dir / bridge.BRIDGE_FILE).is_file():  # a C unit's port (#19): its own files only
        return set()
    spec = json.loads((port_dir / bridge.BRIDGE_FILE).read_text("utf-8"))
    ext = bridge.ext_name(spec["module"])
    return {f"{ext}.mojo", f"{ext}.so", f"{bridge.shim_name(spec['module'])}.py", f"{bridge.runtime_name(spec['module'])}.py",
            bridge.BRIDGE_FILE, bridge.BUILD_FILE, LOCK_FILE}


def own_mojo_files(port_dir: Path) -> list[Path]:
    """The port's Mojo files: everything but bridge's generated bindings."""
    generated = generated_files(port_dir)
    return sorted(p for p in port_dir.rglob("*.mojo") if str(p.relative_to(port_dir)) not in generated and "__mojocache__" not in p.parts)


def is_test(path: Path) -> bool:
    return path.name.startswith("test_")


def without_comments(text: str) -> str:
    """Mojo source with comments blanked out (string literals kept), newlines kept."""
    out, i, n = [], 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "#":
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif ch in "\"'":
            quote = text[i : i + 3] if text[i : i + 3] in ('"""', "'''") else ch
            j = i + len(quote)
            while j < n and text[j : j + len(quote)] != quote:
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + len(quote)])
            i = j + len(quote)
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def string_literals(text: str) -> list[tuple[int, str]]:
    """(line, value) of every string literal in Mojo source, comments skipped."""
    out, i, n, line = [], 0, len(text), 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
        elif ch == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif ch in "\"'":
            quote = text[i : i + 3] if text[i : i + 3] in ('"""', "'''") else ch
            j, start = i + len(quote), line
            while j < n and text[j : j + len(quote)] != quote:
                j += 2 if text[j] == "\\" else 1
            raw = text[i + len(quote) : j]
            try:
                value = json.loads('"' + raw.replace('"', '\\"').replace("\\'", "'") + '"') if len(quote) == 1 else raw
            except json.JSONDecodeError:
                value = raw
            out.append((start, value))
            line += raw.count("\n")
            i = j + len(quote)
        else:
            i += 1
    return out


NUMBER = re.compile(r"(?<![\w.])(0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|0[bB][01_]+|\d[\d_]*\.\d[\d_]*(?:[eE][-+]?\d+)?|\d[\d_]*[eE][-+]?\d+|\d[\d_]*)(?![\w.])")


def numeric_literals(text: str) -> list[tuple[int, str, float | int]]:
    """(line, spelling, value) of every number in Mojo code. Signs are not part of a literal:
    values are compared as magnitudes."""
    code = bridge._code_only(text)
    out = []
    for m in NUMBER.finditer(code):
        spelled = m.group(1)
        try:
            value = float(spelled.replace("_", "")) if re.search(r"[.eE]", spelled) and not spelled.lower().startswith("0x") else int(spelled.replace("_", ""), 0)
        except ValueError:
            continue
        out.append((code.count("\n", 0, m.start()) + 1, spelled, value))
    return out


def _recorded_values(value: Any, out: set):
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, str):
        if len(value.strip()) >= 3:
            out.add(value)
    elif isinstance(value, int):
        if abs(value) >= 100:
            out.add(abs(value))
    elif isinstance(value, float):
        if value == value and value not in (float("inf"), float("-inf")) and value != int(value):
            out.add(abs(value))
    elif isinstance(value, dict):
        for k, v in value.items():
            _recorded_values(k, out)
            _recorded_values(v, out)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for v in value:
            _recorded_values(v, out)


IMPORT = re.compile(r"\b(?:from|import)\s+([.\w]+)")
IMPORT_STATEMENT = re.compile(r"^[ \t]*(?:from|import)\b(?:[^\n(]*\([^)]*\)|(?:[^\n]*\\\n)*[^\n]*)", re.M)


def pasted_literals(port_dir: Path, cases: list[Case], original_text: str, *, after: bool = False,
                    spelled: set | frozenset = frozenset()) -> tuple[list[str], int]:
    """Literals in the port's own Mojo code equal to a recorded result (a return value or a line
    of output; numbers by magnitude) that the original's source never spells; and how many
    escapes were used. A line may opt out with `# gate: literal: <reason>`, which is counted.
    Test files are not read, so the port's code may not import one. A heuristic: the held-out
    checks are what catches a port built on recorded answers. `after`: arguments a call changed
    count as results too (a C unit's out-cells and buffers); `spelled`: numbers the original spells
    that its text, read as Mojo, does not show (a C constant's suffix: `0xFFFFu`)."""
    recorded: set = set()
    for case in cases:
        if case.has_ok:
            _recorded_values(case.ok, recorded)
        if after and case.has_ok:
            for before, now in zip(case.args, case.args_after):
                if now != before:  # a buffer's bytes as the string a literal would spell them
                    _recorded_values(bytes(now).decode("latin-1") if isinstance(now, (bytes, bytearray)) else now, recorded)
        for line in case.stdout.splitlines():
            _recorded_values(line, recorded)
    strings = {v for v in recorded if isinstance(v, str)}
    numbers = {v for v in recorded if not isinstance(v, str)}
    original_numbers = {v for _, _, v in numeric_literals(original_text)} | {abs(v) for v in map(_number, re.findall(r"\d[\d_.eE+-]*", original_text)) if v is not None}
    original_numbers |= set(spelled)
    found, escapes = [], 0
    for path in own_mojo_files(port_dir):
        text = _read(path)
        rel = path.relative_to(port_dir)
        if is_test(path):
            continue  # tests spell expected results; the port may not import them (below)
        code = bridge._code_only(text)
        # Every name in every import statement (`import a, test_b`, `from x import (test_y)`).
        for statement in IMPORT_STATEMENT.finditer(code):
            number = code.count("\n", 0, statement.start()) + 1
            for module in sorted(set(re.findall(r"\btest_\w*", statement.group(0)))):
                found.append(f"{rel}:{number}: imports a test file ({module}), which the literal check does not read")
        escaped = set()
        for number, line in enumerate(text.splitlines(), start=1):
            m = LITERAL_ESCAPE.search(line)
            if m:
                if not m.group(1).strip():
                    found.append(f"{rel}:{number}: `# gate: literal` needs a reason after it")
                else:
                    escaped.add(number)
                    escapes += 1
        for number, value in string_literals(text):
            if value in strings and value not in original_text and number not in escaped:
                found.append(f"{rel}:{number}: {value!r}")
        for number, spelled, value in numeric_literals(text):
            if value in numbers and value not in original_numbers and number not in escaped:
                found.append(f"{rel}:{number}: {spelled}")
    return found, escapes


def _number(text: str) -> float | int | None:
    try:
        return int(text.replace("_", ""))
    except ValueError:
        try:
            return float(text.replace("_", ""))
        except ValueError:
            return None


def mentions(port_dir: Path, words: list[str], patterns: list[re.Pattern]) -> list[str]:
    """Lines of the port's own Mojo code (comments not read) naming any of `words` (as a whole
    name, not inside a longer one) or matching any of `patterns`."""
    regexes = [re.compile(r"(?<![\w.])" + re.escape(w) + r"(?![\w])") for w in words] + patterns
    out = []
    for path in own_mojo_files(port_dir):
        for number, line in enumerate(without_comments(_read(path)).splitlines(), start=1):
            if any(r.search(line) for r in regexes):
                out.append(f"{path.relative_to(port_dir)}:{number}: {line.strip()[:80]}")
    return out


# `Error(` (or a C port's `abort(`: c_bridge's stubs) and the string literals it starts with, adjacent ones joined: mojo format splits a
# long one over lines.
_ERROR_TEXT = re.compile(r'(?:\bError|\babort)\(\s*((?:"(?:[^"\\\n]|\\.)*"\s*)+)')
_LITERAL = re.compile(r'"((?:[^"\\\n]|\\.)*)"')


def _raises_not_implemented(fn: ast.AST) -> bool:
    """Whether `fn`'s own body (not a nested def's or class's) raises NotImplementedError."""
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(n, ast.Raise) and n.exc is not None and ast.unparse(n.exc).split("(")[0] == "NotImplementedError":
            return True
        todo.extend(ast.iter_child_nodes(n))
    return False


def faithful_not_implemented(port_dir: Path, target: str) -> set[tuple[str | None, str]]:
    """The port's definitions that may raise NotImplementedError, as (struct or None, def): those
    whose original raises it (an abstract method, ported as written: docs/hierarchies.md), each
    struct's copy of an inherited one included, and a hierarchy's union methods of those names."""
    from mojo_anything import analyze

    try:
        tree = ast.parse(analyze.resolve_target(target).read_text("utf-8"))
        spec = json.loads(_read(port_dir / bridge.BRIDGE_FILE))
    except Exception:  # noqa: BLE001 - an original or bridge.json that cannot be read: nothing is allowed
        return set()
    defs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    out = {(None, bridge.mojo_name(n)) for n, d in defs.items() if isinstance(d, ast.FunctionDef) and n in spec["functions"] and _raises_not_implemented(d)}
    classes = spec.get("classes", {})
    lay = bridge.class_layout(spec["functions"], classes)

    def raises(owner: str, method: str) -> bool:
        cls = defs.get(owner)
        fn = next((s for s in cls.body if isinstance(s, ast.FunctionDef) and s.name == method), None) if isinstance(cls, ast.ClassDef) else None
        return fn is not None and _raises_not_implemented(fn)

    for name, info in classes.items():
        struct = lay[name]["struct"] if name in lay else bridge.mojo_name(name)
        allowed = {bridge.mojo_name(m) for m in info["methods"] if raises(info.get("defined_in", {}).get(m, name), m)}
        allowed |= {c for c, fn in info.get("copies", {}).items() if raises(fn["owner"], fn["method"])}
        out |= {(struct, m) for m in allowed}
        if name in lay:  # a union method dispatching to one of these may raise it for that case
            out |= {(lay[name]["union"], m) for m in allowed}
    return out


def _owners(text: str) -> list[tuple[str | None, str | None]]:
    """For each line of Mojo source, the (struct or union, def) it is in."""
    out, struct, fn = [], None, None
    for line in text.splitlines():
        if m := re.match(r"(?:struct|union)\s+(\w+)", line):
            struct, fn = m.group(1), None
        elif m := re.match(r"def\s+(\w+)", line):
            struct, fn = None, m.group(1)
        elif m := re.match(r"    def\s+(\w+)", line):
            fn = m.group(1)
        elif line[:1].strip():
            struct = fn = None
        out.append((struct, fn))
    return out


def stub_lines(port_dir: Path, allowed: set[tuple[str | None, str]]) -> list[str]:
    """Where the port's own Mojo code (comments not read) raises bridge's stub, or
    NotImplementedError outside the definitions whose original raises it: a function left
    unported. A message split over lines (as mojo format leaves a long one) is read whole."""
    out = []
    for path in own_mojo_files(port_dir):
        text = without_comments(_read(path))
        owners, lines = _owners(text), text.splitlines()
        for m in _ERROR_TEXT.finditer(text):
            message = "".join(_LITERAL.findall(m.group(1)))
            number = text.count("\n", 0, m.start())
            if STUB_MARK in message or (message.startswith("NotImplementedError") and owners[number] not in allowed):
                out.append(f"{path.relative_to(port_dir)}:{number + 1}: {lines[number].strip()[:80]}")
    return out


# Imports the shim with only the standard library and the port folder on the path (no site
# packages, no PYTHONPATH), runs the given calls through it and writes, to a file named on stdin
# (not stdout, which the port writes to), what each call did (a plain result, or the exception's
# type and message), every lookup of mojo_anything (an import tried and caught counts) and which of
# its modules got loaded. Its state lives in a function, out of __main__.
_ALONE = """
def main():
    import importlib.abc, json, sys
    request = json.loads(sys.stdin.read())
    sought = []

    class Watch(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name == "mojo_anything" or name.startswith("mojo_anything."):
                sought.append(name)
            return None

    def plain(v):
        if v is None or type(v) in (bool, str, int):
            return True
        if type(v) is float:
            return v == v and abs(v) != float("inf")
        if type(v) is list:
            return all(plain(x) for x in v)
        if type(v) is dict:
            return all(type(k) is str and plain(x) for k, x in v.items())
        return False

    sys.meta_path.insert(0, Watch())
    sys.path.insert(0, sys.argv[1])
    shim = __import__(sys.argv[2])
    outcomes = []
    for fn, args, kwargs in request["calls"]:
        try:
            value = getattr(shim, fn)(*args, **kwargs)
            outcomes.append(["ok", value] if plain(value) else ["other", type(value).__name__])
        except BaseException as e:
            cls = type(e)
            name = cls.__qualname__ if cls.__module__ == "builtins" else cls.__module__ + "." + cls.__qualname__
            outcomes.append(["err", name, str(e)[:500]])
    loaded = sorted(m for m in sys.modules if m == "mojo_anything" or m.startswith("mojo_anything."))
    with open(request["answer"], "w") as out:
        out.write(json.dumps({"sought": sorted(set(sought)), "loaded": loaded, "outcomes": outcomes}))


main()
"""
ALONE_CALLS = 200  # recorded calls replayed without mojo-anything, at most


def _plain(value: Any) -> bool:
    """A value JSON carries unchanged (type and value): what the standalone run can be given."""
    if value is None or type(value) in (bool, str):
        return True
    if type(value) is int:
        return abs(value) <= 2**53
    if type(value) is float:
        return value == value and abs(value) != float("inf")
    if type(value) is list:
        return all(_plain(v) for v in value)
    if type(value) is dict:
        return all(type(k) is str and _plain(v) for k, v in value.items())
    return False


def alone_calls(cases: list, known: list | None = None) -> list[Case]:
    """The recorded calls of plain functions whose arguments JSON carries unchanged, but for those a
    known difference accepts: an entry naming the call, or any entry with a condition other than
    int-beyond-i64 (which takes ints beyond 64 bits, never plain here) for its whole function."""
    known = known or []
    calls = {(e.fn, e.call) for e in known if e.call is not None}
    whole = {e.fn for e in known if e.call is None and e.condition != "int-beyond-i64"}
    out = []
    for case in cases:
        if "." in case.fn or case.fn in whole or not (case.has_ok or case.err) or (case.fn, _call_key(case)) in calls:
            continue
        # A recording's cases hold decoded values already (a bytes, a tuple): decoding them again fails.
        if _plain(list(case.args)) and _plain(dict(case.kwargs)):
            out.append(case)
        if len(out) == ALONE_CALLS:
            break
    return out


def _same(expected: Any, got: Any, tolerance: float | None) -> bool:
    if type(expected) is not type(got):
        return False
    if type(expected) is float:
        if expected == got:
            return math.copysign(1, expected) == math.copysign(1, got)  # -0.0 is not 0.0
        return tolerance is not None and abs(expected - got) <= tolerance * max(abs(expected), abs(got))
    if type(expected) is list:
        return len(expected) == len(got) and all(_same(a, b, tolerance) for a, b in zip(expected, got))
    if type(expected) is dict:
        return expected.keys() == got.keys() and all(_same(expected[k], got[k], tolerance) for k in expected)
    return expected == got


def loads_alone(port_dir: Path, cases: list[Case] | None = None, *, compare_messages: bool = False,
                tolerance: float | None = None, timeout: float = 300) -> str | None:
    """Why the port does not run on its own, or None: its shim imported and the `cases` run with
    only the port folder and the standard library, each doing what was recorded, none looking for
    mojo_anything (an import tried and caught counts too)."""
    cases = cases or []
    spec = json.loads(_read(port_dir / bridge.BRIDGE_FILE))
    calls = [[c.fn, list(c.args), dict(c.kwargs)] for c in cases]  # plain values (alone_calls), already decoded
    with tempfile.TemporaryDirectory(prefix="mojo-anything-alone-") as scratch:
        answer = Path(scratch) / "answer.json"
        # Absolute: the child starts in the port folder, where a relative path means another one.
        run = subprocess.run([sys.executable, "-I", "-S", "-c", _ALONE, str(Path(port_dir).resolve()), bridge.shim_name(spec["module"])],
                             input=json.dumps({"calls": calls, "answer": str(answer)}).encode(), stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, cwd=port_dir, timeout=timeout, preexec_fn=no_core_files)
        try:
            got = json.loads(answer.read_text("utf-8"))
        except (OSError, ValueError):
            got = None
    err = run.stderr
    if run.returncode != 0 or got is None or len(got.get("outcomes", ())) != len(calls):
        lines = err.decode("utf-8", "replace").strip().splitlines()
        return f"its shim does not run with only the port folder and the standard library: {lines[-1] if lines else run.returncode}"
    problems = [f"it looks for mojo_anything ({', '.join(got['sought'][:3])})"] if got["sought"] else []
    if got["loaded"]:
        problems.append(f"running it loads {', '.join(got['loaded'])}")
    for case, outcome in zip(cases, got["outcomes"]):
        if case.has_ok:
            expected = case.ok
            if (outcome[0] == "other" and not _plain(expected)) or (outcome[0] == "ok" and _same(expected, outcome[1], tolerance)):
                continue
        elif outcome[0] == "err" and outcome[1] == case.err["type"] and (not compare_messages or outcome[2] == case.err["message"]):
            continue
        shown = (repr(outcome[1]) if outcome[0] == "ok" else repr(": ".join(outcome[1:])) if outcome[0] == "err"
                 else f"a value of another type ({outcome[1]})")
        problems.append(f"{case.fn}({', '.join(map(repr, case.args))}) gives {shown} on its own, "
                        f"not what was recorded")
        break
    return "; ".join(problems) or None


def spec_module(port_dir: Path) -> str:
    return json.loads(_read(port_dir / bridge.BRIDGE_FILE))["module"]


def other_files(port_dir: Path) -> list[str]:
    """Files in the port folder that are neither Mojo code, bridge's own nor the declarations:
    data a port could read at run time, which no check reads (notes included)."""
    generated = generated_files(port_dir) | {DECLARED_FILE}
    out = []
    for p in sorted(port_dir.rglob("*")):
        rel = p.relative_to(port_dir)
        if not p.is_file() or {"__mojocache__", "__pycache__"} & set(rel.parts):
            continue
        if str(rel) in generated or p.suffix == ".mojo" or p.suffix in OTHER_FILES:
            continue
        out.append(str(rel))
    return out


def _call_site(entry: str) -> tuple[str, str]:
    """(file, code) of a build.json python_calls entry, without its line number."""
    m = re.match(r"^([^:]+):(?:\d+:)?\s*(.*)$", entry)
    return (m.group(1), m.group(2).strip()) if m else ("", entry.strip())


def read_declared(port_dir: Path) -> tuple[set[tuple[str, str]], list[str]]:
    """The declared calls into Python ((file, code)) and the problems with the file."""
    path = port_dir / DECLARED_FILE
    declared, problems = set(), []
    if not path.exists():
        return declared, problems
    for number, line in enumerate(_read(path).splitlines(), start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as e:
            problems.append(f"{DECLARED_FILE}:{number}: not JSON: {e}")
            continue
        if type(data) is not dict or set(data) != {"file", "call", "reason"} or not all(type(v) is str for v in data.values()) or not data["reason"].strip():
            problems.append(f'{DECLARED_FILE}:{number}: each line is {{"file", "call", "reason"}}, the reason saying why the port needs Python there')
            continue
        declared.add((data["file"], data["call"].strip()))
    return declared, problems


# ---------------------------------------------------------------------------------------------
# Held-out inputs: recorded calls with one argument changed
# ---------------------------------------------------------------------------------------------


def nudge(value: Any, rng: random.Random) -> tuple[bool, Any]:
    """`value` with one small change of the same type, or (False, value) when there is none."""
    if isinstance(value, bool):
        return True, not value
    if isinstance(value, int):
        return True, value + rng.choice((-1, 1))
    if isinstance(value, float):
        return True, (value + rng.choice((-0.5, 0.5))) if value == value and abs(value) != float("inf") else 1.5
    if is_ndarray(value):  # a new one, nudged as an array of its dtype's typecode
        dtype = ndarray_dtype(value)
        if isinstance(dtype, tuple):
            return False, value
        changed, items = nudge(array.array(NUMPY_DTYPES[dtype], value.tolist()), rng)
        import numpy

        return changed, (numpy.frombuffer(items, dtype=dtype).copy() if items else numpy.zeros(0, dtype=dtype))
    if isinstance(value, memoryview):  # over a new array, nudged as one
        typecode = view_typecode(value)
        if isinstance(typecode, tuple):
            return False, value
        changed, items = nudge(array.array(typecode, value.tolist()), rng)
        return changed, memoryview(items)
    if isinstance(value, array.array):  # an item changed within its typecode's range, or one dropped
        if not value:
            return False, value
        if rng.random() < 0.4:
            return True, value[:-1]
        i, out = rng.randrange(len(value)), array.array(value.typecode, value)
        for candidate in (value[i] + 1, value[i] - 1, 0):
            try:
                out[i] = candidate
            except OverflowError:
                continue
            return out != value, out
        return False, value
    if isinstance(value, (str, bytes)):
        extra = rng.choice(("a", "Z", " ", "é", "0")) if isinstance(value, str) else bytes([rng.randrange(256)])
        return True, (value[:-1] if value and rng.random() < 0.4 else value + extra)
    if isinstance(value, list):
        if not value:
            return False, value
        if rng.random() < 0.4:
            return True, value[:-1]
        if rng.random() < 0.5:
            return True, value + [copy.deepcopy(value[rng.randrange(len(value))])]
        i = rng.randrange(len(value))
        changed, item = nudge(value[i], rng)
        return changed, value[:i] + [item] + value[i + 1 :]
    if isinstance(value, tuple):  # a tuple's shape may be fixed: change an item
        if not value:
            return False, value
        i = rng.randrange(len(value))
        changed, item = nudge(value[i], rng)
        return changed, value[:i] + (item,) + value[i + 1 :]
    if isinstance(value, dict):
        if not value:
            return False, value
        drop = rng.choice(sorted(value, key=repr))
        return True, {k: v for k, v in value.items() if k != drop}
    return False, value


def near_calls(cases: list[Case], seed: int, nudger=None) -> list[tuple]:
    """Each recorded call with one argument changed (fn, encoded args, encoded kwargs, and the
    encoded state of the instance for a method, else None), new calls only. A method's state
    stays the recorded one: a state the original reached, never an invented one."""
    rng = random.Random(seed)
    seen = {_call_key(c) for c in cases}
    out = []
    for case in cases:
        slots = [("a", i) for i in range(len(case.args))] + [("k", k) for k in sorted(case.kwargs)]
        rng.shuffle(slots)
        for kind, key in slots:
            if case.numbered:  # recording@4: copied together, so the nodes self and the arguments share stay shared
                self_, args, kwargs = copy_value((case.self_, case.args, case.kwargs))
            else:
                self_, args, kwargs = case.self_, copy_value(case.args), copy_value(case.kwargs)
            target = args if kind == "a" else kwargs
            changed, target[key] = (nudger or nudge)(target[key], rng)
            if not changed:
                continue
            probe = Case(case.fn, args, kwargs, [], {}, self_=self_, self_after=case.self_after if self_ is not None else None)
            probe.numbered = case.numbered
            if _call_key(probe) in seen:
                continue
            try:
                with numbered(case.numbered):  # one case's walk: self, then the arguments (docs/hierarchies.md, part 2)
                    self_enc = None if self_ is None else {k: encode_value(v) for k, v in self_.items()}
                    out.append((case.fn, [encode_value(a) for a in args], {k: encode_value(v) for k, v in kwargs.items()}, self_enc))
            except UnencodableValue:
                continue
            seen.add(_call_key(probe))
            break
    return out


def run_near(recording_dir: Path, port_dir: Path, target: str, calls: list, *, known: list, isolation: bool,
             load_timeout: float) -> dict:
    """Compare the original and the port on `calls`: counts of compared, not comparable and
    accepted calls, and the confirmed and inconclusive differences."""
    # recording@4 (docs/hierarchies.md, part 2): compared once bridge builds such ports.
    verified, spec, shim = preflight(recording_dir, port_dir, target, isolation=isolation, load_timeout=load_timeout,
                                     graphs_built=bridge.GRAPH_BINDINGS)
    rec = verified.recording
    numbering = _schema(rec.unit) == SCHEMA_GRAPHS
    per_call = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    original = Original(target, per_call, load_timeout)
    port = Port(shim, verified.module, verified.file, port_dir, recording_dir,
                denied_paths(verified.file, rec.fingerprint, recording_dir) if isolation else None, per_call, load_timeout)
    out = {"compared": 0, "undefined": 0, "accepted": 0, "found": [], "unstable": [], "shares": []}
    try:
        registered: set = set()
        for seq, (fn, args, kwargs, self_) in enumerate(calls):
            if not diff.in_port(spec, fn):
                continue
            status, line = call_original(original, fn, args, kwargs, self_, registered, numbering if numbering else None)
            if status == "error":
                raise RecordFailed(f"running the original failed; this is a bug in mojo-anything:\n{line}")
            if status == "ok" and line.get("shares"):  # the original does what no port can match
                out["shares"].append(f"{fn}: {line['dropped']}")
                continue
            if status != "ok" or "dropped" in line:
                out["undefined"] += 1
                continue
            got = run_on_port(port, seq, fn, args, kwargs, self_, numbering)
            out["compared"] += 1
            difference = compare(line, got, compare_messages=rec.settings["compare_messages"], tolerance=rec.settings["float_tolerance"])
            if difference is None:
                continue
            decoded_self, decoded_args, decoded_kwargs = fuzz.decode_call(self_, args, kwargs, numbering)
            probe = Case(fn, decoded_args, decoded_kwargs, [], {}, self_=decoded_self)
            probe.numbered = numbering
            if _accepted_by(known, probe, got):
                out["accepted"] += 1
                continue
            f = fuzz.Found(fn, args, kwargs, *difference, expected=line, self_=self_, numbered=numbering)
            confirm = fuzz.confirm_class if "." in fn else fuzz.confirm
            out["found" if confirm(target, f, rec.settings, per_call, load_timeout) else "unstable"].append(f)
    finally:
        original.close()
        port.close()
    return out


# ---------------------------------------------------------------------------------------------
# Mojo: format, a fresh build's warnings, tests
# ---------------------------------------------------------------------------------------------


def _scratch_copy(port_dir: Path, scratch: Path) -> Path:
    dest = scratch / "port"
    shutil.copytree(port_dir, dest, ignore=shutil.ignore_patterns("__mojocache__", "__pycache__", LOCK_FILE))
    return dest


def unformatted(port_dir: Path, mojo: str = "mojo") -> list[str]:
    """The port's own Mojo files `mojo format` would change (with its default settings)."""
    files = own_mojo_files(port_dir)
    if not files:
        return []
    with tempfile.TemporaryDirectory(prefix="mojo-anything-format-") as scratch:
        copies = []
        for p in files:
            dest = Path(scratch) / p.relative_to(port_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(p, dest)
            copies.append(dest)
        run = subprocess.run([mojo, "format", "--quiet", *map(str, copies)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
        if run.returncode != 0:
            raise RuntimeError(f"mojo format failed: {(run.stdout + run.stderr).strip()[:300]}")
        return [str(p.relative_to(port_dir)) for p, c in zip(files, copies) if p.read_bytes() != c.read_bytes()]


def fresh_build_warnings(port_dir: Path, mojo: str = "mojo") -> list[str]:
    """Build the port's bindings again, in a scratch copy, and return the compiler's warnings
    (build.json's own list could be edited)."""
    spec = json.loads((port_dir / bridge.BRIDGE_FILE).read_text("utf-8"))
    ext = bridge.ext_name(spec["module"])
    packages = bridge.imported_sources(port_dir, {f"{ext}.mojo"}, bridge._compiler_of(mojo))
    with tempfile.TemporaryDirectory(prefix="mojo-anything-build-") as scratch, bridge.source_includes(packages, mojo=mojo) as include:
        copy_dir = bridge.compile_copy(port_dir, Path(scratch) / "port", ext)  # as bridge build compiles it
        run = subprocess.run([mojo, "build", *bridge.FP_MODE, *include, str(copy_dir / f"{ext}.mojo"), "--emit", "shared-lib", "-o", str(Path(scratch) / "check.so")],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=BUILD_TIMEOUT, cwd=scratch)
        output = bridge.from_copy(run.stdout + run.stderr, copy_dir, "", ext)
        if run.returncode != 0:
            raise RuntimeError(f"the port does not build: {output.strip()[:300]}")
        return [line.strip() for line in output.splitlines() if "warning:" in line]


SUMMARY = re.compile(r"(\d+) tests run: (\d+) passed\s*,\s*(\d+) failed\s*,\s*(\d+) skipped")
ASSERTION = re.compile(r"\bassert_\w+\s*\(")


MAIN_DEF = re.compile(r"^def\s+main\s*\(.*?(?=^\S|\Z)", re.S | re.M)
GATE_MAIN = "\n\ndef main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n    print(\"{nonce}\")\n"
PASSED = re.compile(r"^\s*PASS\s*\[[^\]]*\]\s*(\w+)\s*$", re.M | re.I)  # "PASS" on 1.2, "pass" on nightly
FAILED = re.compile(r"^\s*FAIL\s*\[[^\]]*\]\s*(\w+)\s*$", re.M | re.I)


def _test_env(port_dir: Path) -> dict[str, str]:
    """The environment for a port's own tests: the port folder importable, so a port importing its
    runtime (`_mojo_<module>_rt`, for python_call) runs the same in its tests as from its shim; and
    mojo-anything not importable, so a test cannot lean on it (the port ships without it)."""

    def holds_mojo_anything(entry: str) -> bool:
        return (Path(entry) / "mojo_anything" / "__init__.py").is_file()

    # Only absolute inherited entries: an empty or relative one is the folder the tests run in.
    inherited = [e for e in os.environ.get("PYTHONPATH", "").split(os.pathsep) if os.path.isabs(e) and not holds_mojo_anything(e)]
    return {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(port_dir).resolve()), *inherited])}


def run_tests(port_dir: Path, mojo: str = "mojo", timeout: float = TEST_TIMEOUT) -> dict:
    """Run every `test_*.mojo` in the port folder, not trusting its own `main`: each runs from a
    scratch copy where its `main` is replaced by TestSuite's discover-and-run. Each must report
    exactly one summary and a PASS for every test it defines. Returns tests, passed, failed,
    skipped, assertions (counted in the source) and the failures."""
    total = {"files": 0, "tests": 0, "passed": 0, "failed": 0, "skipped": 0, "assertions": 0, "failures": []}
    files = [p for p in sorted(port_dir.rglob("test_*.mojo")) if "__mojocache__" not in p.parts]
    if not files:
        return total
    try:
        ext = bridge.ext_name(json.loads((port_dir / bridge.BRIDGE_FILE).read_text("utf-8"))["module"])
    except (OSError, ValueError, KeyError):
        ext = None
    # The packages built from source the port or its tests import.
    packages = bridge.imported_sources(port_dir, {f"{ext}.mojo"} if ext else set(), bridge._compiler_of(mojo), tests=True)
    with tempfile.TemporaryDirectory(prefix="mojo-anything-tests-") as scratch, bridge.source_includes(packages, mojo=mojo) as include:
        copy_dir = _scratch_copy(port_dir, Path(scratch))
        for path in files:
            total["files"] += 1
            text = _read(path)
            code = bridge._code_only(text)
            defined = TEST_DEF.findall(code)
            total["tests"] += len(defined)  # what the file defines; a file that does not run them fails below
            total["assertions"] += len(ASSERTION.findall(code))
            runnable = copy_dir / path.relative_to(port_dir)
            body = MAIN_DEF.sub("", text).rstrip("\n")
            # Printed after the real run returns: a test that prints a fake run and exits never reaches it.
            nonce = f"gate-tests-done-{random.SystemRandom().getrandbits(64):016x}"
            runnable.write_text("from std.testing import TestSuite\n" + body + GATE_MAIN.format(nonce=nonce))
            try:
                run = subprocess.run([mojo, "run", *bridge.FP_MODE, "-I", str(copy_dir), *include, str(runnable)], capture_output=True, text=True,
                                     stdin=subprocess.DEVNULL, timeout=timeout, cwd=copy_dir, env=_test_env(copy_dir), preexec_fn=no_core_files)
            except subprocess.TimeoutExpired:
                total["failures"].append(f"{path.name}: took longer than {timeout}s")
                continue
            output = run.stdout + run.stderr
            if run.stdout.strip().splitlines()[-1:] != [nonce]:
                summaries = SUMMARY.findall(output)
                passing, failing = PASSED.findall(output), FAILED.findall(output)
                counts = tuple(map(int, summaries[0])) if len(summaries) == 1 else None
                # TestSuite ends the run with an error when a test fails, before gate's marker:
                # report its counts and the failing tests, but only when they are the file's own
                # tests, each passing or failing once (a test could print a fake failing run).
                # Still a failure either way.
                if counts and counts[2] and counts[0] == len(defined) and set(passing) | set(failing) <= set(defined) \
                        and (counts[1], counts[2]) == (len(set(passing)), len(set(failing))) and not set(passing) & set(failing):
                    tests, passed, failed, skipped = counts
                    total["passed"] += passed
                    total["failed"] += failed
                    total["skipped"] += skipped
                    why = next((line.strip() for line in output.splitlines() if "AssertionError" in line or "Error:" in line), "")
                    total["failures"].append(f"{path.name}: {failed} of {tests} failed: {', '.join(failing)}" + (f" ({why[-160:]})" if why else ""))
                else:
                    total["failures"].append(f"{path.name}: the test run did not finish (a test exited, or the run failed): {output.strip()[-200:]}")
                continue
            summaries = SUMMARY.findall(output)
            if len(summaries) != 1:
                total["failures"].append(f"{path.name}: {len(summaries)} test summaries, one expected: {output.strip()[-200:]}")
                continue
            tests, passed, failed, skipped = map(int, summaries[0])
            missing = sorted(set(defined) - set(PASSED.findall(output)))
            if tests != len(defined) or missing:
                total["failures"].append(f"{path.name}: {tests} tests reported, {len(defined)} defined" + (f"; not passed: {', '.join(missing)}" if missing else ""))
            total["passed"] += passed
            total["failed"] += failed
            total["skipped"] += skipped
            if failed or skipped or run.returncode != 0:
                failing = [line.strip() for line in output.splitlines() if line.strip().upper().startswith(("FAIL", "SKIP"))]
                total["failures"].append(f"{path.name}: " + ("; ".join(failing) or output.strip()[-300:]))
    return total


# ---------------------------------------------------------------------------------------------
# The recording and the baseline
# ---------------------------------------------------------------------------------------------


def recording_pins(recording_dir: Path) -> dict:
    """What pins a recording: the hash and count of its recorded cases, and of the cases fuzz
    appended."""
    sidecar = json.loads((recording_dir / SIDECAR_FILE).read_text("utf-8"))
    lines = (recording_dir / CASES_FILE).read_bytes().splitlines(keepends=True)
    appended = lines[sidecar["cases"]["count"]:]
    return {"recorded_sha256": sidecar["cases"]["sha256"], "recorded": sidecar["cases"]["count"], "appended": len(appended),
            "appended_sha256": hashlib.sha256(b"".join(appended)).hexdigest()}


def _appended_prefix_sha(recording_dir: Path, count: int) -> str:
    sidecar = json.loads((recording_dir / SIDECAR_FILE).read_text("utf-8"))
    lines = (recording_dir / CASES_FILE).read_bytes().splitlines(keepends=True)
    start = sidecar["cases"]["count"]
    return hashlib.sha256(b"".join(lines[start : start + count])).hexdigest()


def _valid_baseline(data) -> bool:
    return type(data) is dict and all(type(data.get(k)) is int for k in ("tests", "assertions", "known_diffs"))


def committed_baseline(recording_dir: Path) -> dict | None:
    """The baseline as committed in git (HEAD), if the recording is in a repository and it is."""
    try:
        run = subprocess.run(["git", "-C", str(recording_dir), "show", f"HEAD:./{BASELINE_FILE}"], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode != 0:
        return None
    try:
        data = json.loads(run.stdout)
    except json.JSONDecodeError:
        return None
    return data if _valid_baseline(data) else None


def read_baseline(recording_dir: Path) -> tuple[dict | None, list[str]]:
    """The baseline to ratchet against, and why it cannot be trusted (if so): the file must be
    readable, and not lower than (or missing against) the committed one."""
    path = recording_dir / BASELINE_FILE
    current = None
    if path.exists():
        try:
            current = json.loads(path.read_text("utf-8"))
        except json.JSONDecodeError:
            current = "broken"
        if not _valid_baseline(current):
            return None, [f"{path} is not a gate baseline; restore it from version control"]
    committed = committed_baseline(recording_dir)
    problems = []
    if committed is not None:
        if current is None:
            problems.append(f"{BASELINE_FILE} is committed but missing here")
        else:
            lower = [k for k in ("tests", "assertions") if current[k] < committed[k]]
            if lower:
                problems.append(f"{BASELINE_FILE} is lower than the committed one ({', '.join(lower)})")
            if current["known_diffs"] > committed["known_diffs"]:
                problems.append(f"{BASELINE_FILE} allows more known differences than the committed one")
            old, new = committed.get("recording"), current.get("recording")
            if old and (not new or new["recorded_sha256"] != old["recorded_sha256"] or new["appended"] < old["appended"]):
                problems.append(f"{BASELINE_FILE} pins another recording than the committed one")
    return (committed if problems else current), problems


# ---------------------------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------------------------


def loose_fields(port_dir: Path) -> list[str] | None:
    """The bridged structs' fields typed PythonObject; None when the port has no class."""
    from mojo_anything import bridge_classes

    spec = json.loads(_read(port_dir / bridge.BRIDGE_FILE))
    if not spec.get("classes"):
        return None
    structs = bridge_classes.parse_structs(bridge._code_only(_read(port_dir / bridge.PORT_FILE)), lambda text: bridge.parse_port(text))
    lay = bridge.class_layout(spec["functions"], spec["classes"])  # a hierarchy's root struct is renamed
    return [f"{name}.{f}" for name in spec["classes"] for f, t in structs.get(lay[name]["struct"] if name in lay else bridge.mojo_name(name), {}).get("fields", [])
            if re.search(r"\bPythonObject\b", t)]


# What takes a pointer, reinterprets a value or casts an origin: from an arena or a reference
# into it, the storage itself (docs/hierarchies.md, part 2).
_UNSAFE = re.compile(r"\b(\w*Pointer|\w*[Pp]tr|unsafe_\w+|rebind|\w*bitcast|\w*origin_cast|as_\w*any_origin|address_of)\b")


def _logical_lines(code: str) -> list[tuple[int, str]]:
    """(first line number, text) of each statement: lines inside brackets joined to the line that
    opens them, as `mojo format` splits a long call over lines."""
    out, depth, start, current = [], 0, 1, []
    for number, line in enumerate(code.split("\n"), start=1):
        if depth == 0:
            start, current = number, []
        current.append(line)
        depth = max(0, depth + sum(line.count(c) for c in "([{") - sum(line.count(c) for c in ")]}"))
        if depth == 0:
            out.append((start, " ".join(current)))
    if current and depth:
        out.append((start, " ".join(current)))
    return out


def _arena_names(spec: dict) -> tuple[list[str], set[str]]:
    """The id types of a port's hierarchies whose fields hold instances, and its node structs: each
    such hierarchy's union and the struct of each class in it (bridge_classes.layout)."""
    classes = spec.get("classes", {})
    ids = sorted({info["node"] for info in classes.values() if info.get("node")})
    lay = bridge.class_layout(spec.get("functions", {}), classes) if ids else {}
    nodes = set()
    for name, info in classes.items():
        if info.get("node"):
            nodes |= {lay[name]["union"], lay[name]["struct"]} if name in lay else {bridge.mojo_name(name)}
    return ids, nodes


# A parameter's name and its type's name, in a signature: `mut arena: Arena`, `ref n: Expr`,
# `ref[o] n: Expr`, `x: Some[T]`.
_PARAM = re.compile(r"\b(\w+)\s*:\s*(?:Some\[\s*)?(\w+)")


def arena_misuse(port_dir: Path) -> list[str] | None:
    """Where the port's own Mojo code, outside the block bridge generates (the id structs and the
    `Arena`), reaches past `arena[id]` and `arena.add(node)` (docs/hierarchies.md, part 2): the
    arena's storage fields; an id built by hand or its index read (`.i`); another name for an id
    type or for `Arena` (an import `as`, a `comptime`), which the rules below could not follow; a
    pointer, `rebind`, `bitcast` or origin cast in a statement naming an arena, a reference bound
    to one in the same function, or an id type; any of those in a function given a node (a
    parameter typed with a node struct, `self` in a node struct's method), which may be a reference
    into the arena. None when the port has no class whose fields hold instances. A syntactic
    check: it reads names, not types, so an id written out (`String(me)`, `write_to`) gives its
    index back unseen (docs/gate.md)."""
    from mojo_anything import bridge_classes

    spec = json.loads(_read(port_dir / bridge.BRIDGE_FILE))
    ids, nodes = _arena_names(spec)
    if not ids:
        return None
    arena = bridge_classes.ARENA
    named = "|".join(re.escape(n) for n in [*ids, arena])
    alias = re.compile(rf"\bimport\b.*\b(?:{named})\s+as\s+\w+|\b(?:comptime|alias)\s+\w+\s*(?::[^=]*)?=\s*(?:{named})\b")
    out = []
    for path in own_mojo_files(port_dir):
        code = bridge._code_only(_read(path))
        if path.name == bridge.PORT_FILE:  # the generated block, as refresh checks it: blanked, lines kept
            for name in [*ids, arena]:
                for m in re.finditer(rf"(?m)^struct\s+{name}\b", code):
                    block = bridge_classes._top_level(code, m.start())
                    at = code.index(block)
                    code = code[:at] + re.sub(r"[^\n]", " ", block) + code[at + len(block):]
        rel = path.relative_to(port_dir)
        # The scopes the statement is in, innermost last: (indent, the names holding an arena or a
        # reference into it, given a node?, a node struct?).
        scopes = [(-1, {"arena"}, False, False)]
        for number, line in _logical_lines(code):
            text = line.strip()
            if not text:
                continue
            indent = len(line) - len(line.lstrip(" "))
            while scopes[-1][0] >= indent:
                scopes.pop()
            _, held, given_node, in_node_struct = scopes[-1]
            signature = re.match(r"(?:def|fn)\s+\w+", text) is not None
            if signature:
                params = _PARAM.findall(text.split("->")[0])
                held = held | {"arena"} | {n for n, t in params if t == arena}
                given_node = any(t in nodes for _, t in params) or (in_node_struct and re.search(r"\(\s*(?:\w+\s+)?self\b", text) is not None)
                scopes.append((indent, held, given_node, False))
            elif (m := re.match(r"struct\s+(\w+)", text)):
                scopes.append((indent, set(held), False, m.group(1) in nodes))
            else:
                held.update(n for n, t in _PARAM.findall(text) if t == arena)  # `var a: Arena`
                if (m := re.match(r"ref\s+(\w+)\s*=\s*(.*)", text)) and \
                        any(re.search(rf"\b{re.escape(h)}\b", m.group(2)) for h in held | {arena}):
                    held.add(m.group(1))
            holders = re.compile(r"\b(?:" + "|".join(re.escape(h) for h in sorted(held)) + rf"|{arena}|{'|'.join(ids)})\b")
            why = []
            if re.search(r"\b_nodes_\w+", line):
                why.append("reads the arena's storage")
            if alias.search(line):
                why.append("names an id type or the arena otherwise: gate follows them by name, so use them as bridge names them")
            for node in ids:
                if re.search(rf"\b{node}\s*[(.]", line):
                    why.append(f"builds an id ({node}) by hand")
            if re.search(r"\.\s*i\b(?!\s*\()", line):
                why.append("reads an id's index (`.i`; a field of its own named `i` reads the same: rename it)")
            if not signature and _UNSAFE.search(line):
                if holders.search(line):
                    why.append("takes a pointer, reinterprets or casts an origin from the arena or a reference into it")
                elif given_node:
                    why.append("takes a pointer, reinterprets or casts an origin in a function given a node, which may be in the arena")
            if why:
                out.append(f"{rel}:{number}: {'; '.join(dict.fromkeys(why))}: {' '.join(line.split())[:80]}")
    return out


def unrecorded_names(port_dir: Path, unit: dict) -> list[str]:
    """The functions and classes bridge.json binds that the recording has none of: nothing would
    run them (diff replays recorded calls, fuzz draws for recorded names)."""
    spec = json.loads(_read(port_dir / bridge.BRIDGE_FILE))
    return sorted(set(spec["functions"]) - set(unit.get("functions", {}))) + \
        sorted(set(spec.get("classes", {})) - set(unit.get("classes", {})))


def _unrecorded_detail(names: list[str], unit: dict, c: bool) -> str:
    if not names:
        return ""
    skipped = unit.get("skipped", {})
    shown = [f"{n} (record left it out: {skipped[n]})" if n in skipped else n for n in names[:8]]
    more = f", and {len(names) - 8} more" if len(names) > 8 else ""
    return ("exported but not recorded: " if c else "bridged but not recorded: ") + ", ".join(shown) + more


def _unrecorded_fix(names: list[str], unit: dict, c: bool) -> str:
    if c:
        return f"record them too (record without --fn), or do not export them from {bridge.PORT_FILE}: nothing checks them, and bridge build would put them in the header"
    if any(n in unit.get("skipped", {}) for n in names):
        return "what record leaves out cannot be checked: bridge without it (bridge new --fn, naming what was recorded)"
    return "record them too (record without --fn, or with --fn naming each), or bridge only what was recorded (bridge new --fn)"


def _checked(result: Result, name: str, fix_on_error: str, fn) -> Any:
    """Run one check; a check that cannot run fails, with what went wrong."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - a check that cannot run fails the gate
        result.checks.append(Check(name, False, f"could not run: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}", fix_on_error))
        return None


def _add(result: Result, check: Check | None) -> None:
    if check is not None:
        result.checks.append(check)


def gate(
    recording_dir: Path,
    port_dir: Path,
    target: str,
    *,
    seed: int | None = None,
    held_out: int = DEFAULT_HELD_OUT,
    known_diffs: Path | None = None,
    accept_known_diffs: int | None = None,
    recording_changed: bool = False,
    isolation: bool = True,
    load_timeout: float = DEFAULT_LOAD_TIMEOUT,
    mojo: str = "mojo",
    update_baseline: bool = True,
) -> Result:
    recording_dir, port_dir = Path(recording_dir), Path(port_dir)
    chosen = seed is not None
    result = Result(seed=seed if chosen else random.SystemRandom().randrange(2**32))
    seed = result.seed
    # A seed the caller picks could be tried until one passes: say so.
    result.loosened.append(f"held-out seed {seed}" + (" (chosen with --seed)" if chosen else ""))
    if held_out != DEFAULT_HELD_OUT:
        result.loosened.append(f"--held-out {held_out} (default {DEFAULT_HELD_OUT})")
    if not isolation:
        result.loosened.append("the port was not isolated from the original (--no-isolation)")
    if recording_changed:
        result.loosened.append("--recording-changed: the recording is not checked against the last pass's")

    baseline, problems = read_baseline(recording_dir)
    result.baseline = baseline
    result.checks.append(Check("baseline", not problems, "; ".join(problems),
                               f"restore {BASELINE_FILE} from version control; it is never edited or deleted by hand"))
    if problems and baseline is None:
        return result
    baseline = baseline or {}
    known_path = known_diffs if known_diffs is not None else recording_dir / KNOWN_DIFFS_FILE

    # recording: diff, with its checks.
    verdict = _checked(result, "recording", "fix what diff says, then run gate again",
                       lambda: diff.diff(recording_dir, port_dir, target, known_diffs=known_diffs, isolation=isolation, load_timeout=load_timeout))
    if verdict is None:
        return result  # nothing else can be trusted: the recording or the build is not what it claims
    rec = read_recording(recording_dir)
    c_unit = rec.unit.get("language") == "c"  # #19: its port is port.mojo's exports, built by diff
    result.notes += verdict.notes
    if rec.settings.get("float_tolerance") is not None:
        result.loosened.append(f"floats within a relative {rec.settings['float_tolerance']:g}")
    if not rec.settings.get("compare_messages") and not c_unit:
        result.loosened.append("exception messages not compared")
    if verdict.accepted:
        result.loosened.append(f"{verdict.accepted} recorded cases accepted by {known_path.name}")
    if verdict.passed:
        result.checks.append(Check("recording", True, verdict.first_line().removeprefix("diff: ")))
    else:
        groups = "; ".join(f"{fn}: {channel}" for fn, channel in list(verdict.groups)[:5])
        result.checks.append(Check("recording", False, f"{verdict.first_line()}: {groups}", "run diff, and fix the port until every recorded case matches"))

    # recorded: every function and class the port binds (a C port: exports) was recorded, so diff
    # and fuzz run it (#155).
    unrecorded = verdict.exported_unrecorded if c_unit else unrecorded_names(port_dir, rec.unit)
    if unrecorded is None:  # a check that cannot run fails
        result.checks.append(Check("recorded", False, "cannot list what the port's library exports: no `nm`", "install binutils (nm), as bridge build needs too"))
    else:
        result.checks.append(Check("recorded", not unrecorded, _unrecorded_detail(unrecorded, rec.unit, c_unit), _unrecorded_fix(unrecorded, rec.unit, c_unit)))

    # recording-pinned: the recording is the one the last pass checked.
    pins = recording_pins(recording_dir)
    pinned = baseline.get("recording")
    if pinned and not recording_changed:
        problems = []
        if pins["recorded_sha256"] != pinned["recorded_sha256"] or pins["recorded"] != pinned["recorded"]:
            problems.append(f"the recorded cases changed since the last pass ({pinned['recorded']} then, {pins['recorded']} now)")
        if pins["appended"] < pinned["appended"] or _appended_prefix_sha(recording_dir, pinned["appended"]) != pinned["appended_sha256"]:
            problems.append("cases appended by fuzz were removed or changed since the last pass")
        result.checks.append(Check("recording-pinned", not problems, "; ".join(problems),
                                   "restore the recording from version control; if the user recorded the unit again, pass --recording-changed"))
    else:
        result.checks.append(Check("recording-pinned", True, "not pinned yet" if not pinned else "not checked: --recording-changed"))

    # recording-rerun: the original still does what the recording says, every case.
    def rerun():
        if rec.unit.get("language", "python") == "python" and any(c.crash is not None for c in rec.cases):
            crashes = sum(1 for c in rec.cases if c.crash is not None)
            return Check("recording-rerun", False, f"{crashes} recorded crashes in the recording of a Python unit, which cannot crash",
                         "record the unit again; never edit a recording by hand")
        if c_unit:
            from mojo_anything import c_port

            mismatched, compared = c_port.rerun(rec, Path(target).resolve(), load_timeout)
        else:
            mismatched, compared = rerun_mismatches(rec, target, load_timeout)
        if mismatched:
            return Check("recording-rerun", False, f"{len(mismatched)} of {compared} recorded calls: the original does something else now: "
                         + "; ".join(mismatched[:5]), "record the unit again; never edit a recording by hand")
        return Check("recording-rerun", True, f"{compared} recorded calls run again on the original")
    _add(result, _checked(result, "recording-rerun", "check that the original loads", rerun))

    # known-diffs: the ratchet.
    entries = diff.read_known_diffs(known_path, {c.fn for c in rec.cases})
    allowed = max(baseline.get("known_diffs", 0), accept_known_diffs if accept_known_diffs is not None else 0)
    if accept_known_diffs is not None:
        result.loosened.append(f"--accept-known-diffs {accept_known_diffs}")
    if len(entries) > allowed:
        result.checks.append(Check("known-diffs", False, f"{len(entries)} known differences, {baseline.get('known_diffs', 0)} at the last pass",
                                   "fix the port instead, or, if the user accepted the new ones, pass --accept-known-diffs N"))
    else:
        result.checks.append(Check("known-diffs", True, f"{len(entries)}" + (f" (in {known_path.name})" if entries else "")))

    # held-out-fresh: fuzz with the gate's seed.
    def fresh():
        found = fuzz.fuzz(recording_dir, port_dir, target, seed=seed, examples=held_out, known_diffs=known_diffs, isolation=isolation,
                          load_timeout=load_timeout)
        total = sum(found.compared.values())
        accepted = sum(found.accepted.values())
        if accepted:
            result.loosened.append(f"{accepted} fresh held-out inputs accepted by {known_path.name}")
        if found.passed:
            return Check("held-out-fresh", True, f"{total} fresh inputs compared in {len(found.compared)} functions")
        problems = list(found.shares)
        problems += [f"{f.fn}: {f.channel} on {f.call_text()}" for f in found.found]
        problems += [f"{f.fn}: inconclusive on {f.call_text()}" for f in found.unstable]
        problems += [f"{fn}: nothing compared" for fn in found.not_compared] + [f"{fn}: not in the port" for fn in found.missing]
        fix = ("the port matches the recording but not inputs it never saw: port the logic, not the recorded answers "
               f"(fuzz --seed {seed} shows each, and --append adds it to the recording)")
        if found.shares:  # no port can match these, and a recording cannot hold them: nothing to append
            shares = "there the original does what no port can match (it shares a list or an instance the port copies, or keeps state outside the fields): it cannot be ported as is"
            fix = f"{shares}; for the other differences, {fix}" if found.found or found.unstable or found.missing else shares
        return Check("held-out-fresh", False, "; ".join(problems[:5]), fix)
    _add(result, _checked(result, "held-out-fresh", "run fuzz to see why it cannot compare", fresh))

    # held-out-near: recorded calls with one argument changed.
    def near():
        if c_unit:
            from mojo_anything import c_fuzz

            calls = near_calls(rec.cases, seed, c_fuzz.nudge)
        else:
            calls = near_calls(rec.cases, seed)
        if not calls:
            return Check("held-out-near", False, "no recorded call has an argument that can be changed",
                         "record calls with arguments (record --inputs) so held-out inputs can be made from them")
        known = diff.read_known_diffs(known_path, {c.fn for c in rec.cases})
        if c_unit:
            from mojo_anything import c_fuzz
            from mojo_anything.verify import verify

            got = c_fuzz.run_near(verify(recording_dir, target), recording_dir, port_dir, calls, known=known, isolation=isolation, load_timeout=load_timeout)
        else:
            got = run_near(recording_dir, port_dir, target, calls, known=known, isolation=isolation, load_timeout=load_timeout)
        if got["accepted"]:
            result.loosened.append(f"{got['accepted']} near held-out calls accepted by {known_path.name}")
        if got["shares"]:
            return Check("held-out-near", False, "; ".join(got["shares"][:5]),
                         "there the original does what no port can match (it shares a list or an instance the port copies, or keeps state outside the fields): it cannot be ported as is")
        if got["compared"] == 0:
            return Check("held-out-near", False, f"0 of {len(calls)} compared: the original crashed, timed out or gave a value record cannot hold on every one",
                         "check the original's behavior near the recorded inputs")
        if got["found"] or got["unstable"]:
            problems = [f"{f.fn}: {f.channel} on {f.call_text()}" for f in got["found"]]
            problems += [f"{f.fn}: inconclusive on {f.call_text()}" for f in got["unstable"]]
            return Check("held-out-near", False, "; ".join(problems[:5]),
                         "the port matches the recorded calls but not calls next to them: it may have memorized the recording")
        return Check("held-out-near", True, f"{got['compared']} near-recorded calls compared" + (f", {got['undefined']} not comparable" if got["undefined"] else ""))
    _add(result, _checked(result, "held-out-near", "check that the original and the port load", near))

    # format.
    def fmt():
        changed = unformatted(port_dir, mojo)
        if changed:
            return Check("format", False, f"mojo format changes {', '.join(changed)}", f"run `mojo format` on them" + ("" if c_unit else f", then `bridge build {port_dir}`"))
        return Check("format", True)
    _add(result, _checked(result, "format", "check that mojo is on the PATH", fmt))

    # build-warnings: from a fresh build, not from build.json.
    def warnings_check():
        if c_unit:  # diff built it: its warnings, from that fresh build, named relative to the port folder
            # Named by file alone: Mojo replays a cached warning with the folder of the build that first made it.
            shown = [re.sub(r"^\S*/(?=[^/\s]+\.mojo:\d+:\d+:)", "", w.splitlines()[0]) for w in verdict.build_warnings[:5]]
            return Check("build-warnings", not verdict.build_warnings, "; ".join(shown),
                         "fix each warning in port.mojo")
        build_info = json.loads((port_dir / bridge.BUILD_FILE).read_text("utf-8"))
        warnings = [w for w in build_info.get("warnings", []) if not w.startswith("the port reaches Python or native code directly")]
        warnings += fresh_build_warnings(port_dir, mojo)
        return Check("build-warnings", not warnings, "; ".join(w.splitlines()[0] for w in warnings[:5]), "fix each warning in port.mojo, then bridge build")
    _add(result, _checked(result, "build-warnings", "check that mojo is on the PATH and the port builds", warnings_check))

    # tests and the ratchet on them.
    def tests():
        got = run_tests(port_dir, mojo)
        detail = f"{got['passed']}/{got['tests']} passed in {got['files']} files, {got['assertions']} assertions"
        if got["files"] == 0 or got["tests"] == 0:
            return Check("tests", False, "no tests", f"write the port's tests in {port_dir}/test_*.mojo (a TestSuite)" + ("" if c_unit else ", then bridge build")), got
        if got["failures"]:
            return Check("tests", False, f"{detail}: " + "; ".join(got["failures"][:3]), "fix the port or the failing tests"), got
        return Check("tests", True, detail), got
    checked = _checked(result, "tests", "check that mojo is on the PATH and the tests build", tests)
    counts = None
    if checked:
        result.checks.append(checked[0])
        counts = checked[1]
        fewer = [f"{k}: {counts[k]} now, {baseline[k]} at the last pass" for k in ("tests", "assertions") if k in baseline and counts[k] < baseline[k]]
        result.checks.append(Check("tests-ratchet", not fewer, "; ".join(fewer), "tests are never removed to pass: restore them"))

    # stubs.
    stubs = sorted(set(mentions(port_dir, [], [re.compile(re.escape(STUB_MARK))]))
                   | set(stub_lines(port_dir, set() if c_unit else faithful_not_implemented(port_dir, target))))
    result.checks.append(Check("stubs", not stubs, "; ".join(stubs[:5]),
                               "port every function: replace bridge's stubs, and raise NotImplementedError only where the original does"))

    # class-fields: a PythonObject field would let a shared, mutable value through (docs/classes.md).
    loose = None if c_unit else loose_fields(port_dir)
    if loose is not None:
        result.checks.append(Check("class-fields", not loose, ", ".join(loose[:6]),
                                   "give each field a Mojo type: a PythonObject field holds a Python value the port shares instead of owning"))

    if c_unit:
        return _gate_c_rest(result, rec, verdict, port_dir, recording_dir, target, entries, counts, baseline, pins, update_baseline)

    # arena: the port reaches nodes only through `arena[id]` and `arena.add(node)` (docs/hierarchies.md, part 2).
    misuse = arena_misuse(port_dir)
    if misuse is not None:
        result.checks.append(Check("arena", not misuse, "; ".join(misuse[:5]),
                                   "reach nodes only through `arena[id]` and `arena.add(node)`: an id comes from `add` or a field, never "
                                   "from an index, and nothing points into the arena's storage, which moves when it grows"))

    # python-calls.
    build_info = json.loads((port_dir / bridge.BUILD_FILE).read_text("utf-8"))
    declared, problems = read_declared(port_dir)
    calls = build_info.get("python_calls") or []
    undeclared = [c for c in calls if _call_site(c) not in declared]
    covered = {d: sum(1 for c in calls if _call_site(c) == d) for d in declared}
    unused = sorted(f"{f}: {c}" for (f, c), n in covered.items() if n == 0)
    if problems or undeclared:
        result.checks.append(Check("python-calls", False, "; ".join((problems + [f"undeclared: {c}" for c in undeclared])[:6]),
                                   f"port it to Mojo, or declare each in {DECLARED_FILE} as "
                                   '{"file": ..., "call": ..., "reason": why Mojo cannot do it}, then bridge build'))
    else:
        detail = f"{len(calls)} calls, {len(declared)} declarations" + "".join(f"; {f}: {c} covers {n}" for (f, c), n in sorted(covered.items()) if n > 1)
        result.checks.append(Check("python-calls", True, detail + (f"; declared but not found: {', '.join(unused)}" if unused else "")))
    if calls and not undeclared:
        result.loosened.append(f"{len(calls)} declared calls into Python")

    # port-files: nothing a port could read that no check reads.
    stray = other_files(port_dir)
    result.checks.append(Check("port-files", not stray, ", ".join(stray[:8]),
                               "keep only Mojo code, bridge's files and python-calls.jsonl in the port folder: data the port reads at run time "
                               "belongs in its Mojo code, where the checks see it"))

    # literals, recording-mention, original-mention.
    unit_file = Path(target).resolve() if Path(target).suffix == ".py" else None
    original_text = ""
    if unit_file is not None:
        root = unit_file.parent
        sources = [unit_file] + [root / k for k in rec.fingerprint.get("files", {}) if k.endswith(".py") and not k.startswith(("{", "?"))]
        original_text = "\n".join(_read(p) for p in sources if p.is_file())
    pasted, escapes = pasted_literals(port_dir, rec.cases, original_text)
    if escapes:
        result.loosened.append(f"{escapes} literal{'s' if escapes != 1 else ''} let through by `# gate: literal`")
    result.checks.append(Check("literals", not pasted, "; ".join(pasted[:5]),
                               "compute the result instead of pasting it; a literal the logic needs takes `# gate: literal: <reason>` on its line"))
    rec_names = list(RECORDING_NAMES) + [str(recording_dir.resolve())]
    seen = mentions(port_dir, rec_names, [])
    result.checks.append(Check("recording-mention", not seen, "; ".join(seen[:5]), "the port must not read or name the recording"))
    module = rec.unit.get("module", "")
    patterns = [re.compile(r"import_module\(\s*[\"']" + re.escape(module) + r"(\.[\w.]+)?[\"']")] if module else []
    names = [unit_file.name, str(unit_file)] if unit_file is not None else []
    seen = mentions(port_dir, names, patterns)
    result.checks.append(Check("original-mention", not seen, "; ".join(seen[:5]), "the port must not import, read or run the original"))

    # self-contained, self-contained-run: the port ships as its folder, without mojo-anything.
    fix = f"the port runs without mojo-anything: import its runtime, `{bridge.runtime_name(spec_module(port_dir))}`, never `mojo_anything`"
    seen = mentions(port_dir, ["mojo_anything"], [])
    result.checks.append(Check("self-contained", not seen, "; ".join(seen[:5]), fix))

    def self_contained_run() -> Check:
        alone = loads_alone(port_dir, alone_calls(rec.cases, verdict.known), compare_messages=bool(rec.settings.get("compare_messages")),
                            tolerance=rec.settings.get("float_tolerance"))
        return Check("self-contained-run", alone is None, alone or "", fix)
    _add(result, _checked(result, "self-contained-run", "run the shim on its own and see why it fails", self_contained_run))

    if result.passed and update_baseline and counts is not None:
        new = {"tests": max(counts["tests"], baseline.get("tests", 0)), "assertions": max(counts["assertions"], baseline.get("assertions", 0)),
               "known_diffs": len(entries), "recording": pins, "extension_sha256": build_info["extension_sha256"]}
        _atomic_write(recording_dir / BASELINE_FILE, (json.dumps(new, indent=2, sort_keys=True) + "\n").encode())
        result.updated = True
    return result


def _gate_c_rest(result: Result, rec, verdict, port_dir: Path, recording_dir: Path, target: str, entries: list, counts: dict | None,
                 baseline: dict, pins: dict, update_baseline: bool) -> Result:
    """The checks on a C unit's port folder (#19). python-calls, class-fields and
    self-contained-run do not apply: a C port has no classes, calls native code through `external_call` as a matter of course, and it ships
    as the library port.mojo builds, which diff ran with nothing of mojo-anything in it."""
    from mojo_anything import c_port

    source = Path(target).resolve()
    try:
        c_port.check_folder(port_dir)
        stray = []
    except diff.DiffFailed as e:
        stray = [str(e)]
    result.checks.append(Check("port-files", not stray, "; ".join(stray), "keep only the port's Mojo code in its folder"))
    sources = [source] + [source.parent / k for k in rec.fingerprint.get("files", {})]
    original_text = "\n".join(_read(p) for p in dict.fromkeys(sources) if p.is_file())
    # selftest finds the Python unit's line by its text: this one differs. Out-cells and buffers are results.
    literals, escaped = pasted_literals(port_dir, rec.cases, original_text, after=True, spelled=c_port.c_numbers(original_text))
    if escaped:
        result.loosened.append(f"{escaped} literal{'s' if escaped != 1 else ''} let through by `# gate: literal`")
    result.checks.append(Check("literals", not literals, "; ".join(literals[:5]),
                               "compute the result instead of pasting it; a literal the logic needs takes `# gate: literal: <reason>` on its line"))
    seen = mentions(port_dir, list(RECORDING_NAMES) + [str(recording_dir.resolve())], [])
    result.checks.append(Check("recording-mention", not seen, "; ".join(seen[:5]), "the port must not read or name the recording"))
    seen = mentions(port_dir, [source.name, str(source)], [])
    result.checks.append(Check("original-mention", not seen, "; ".join(seen[:5]), "the port must not load, read or run the original"))
    named = mentions(port_dir, ["mojo_anything"], [])
    result.checks.append(Check("self-contained", not named, "; ".join(named[:5]), "the port runs without mojo-anything: never name it"))
    if result.passed and update_baseline and counts is not None:
        new = {"tests": max(counts["tests"], baseline.get("tests", 0)), "assertions": max(counts["assertions"], baseline.get("assertions", 0)),
               "known_diffs": len(entries), "recording": pins, "extension_sha256": verdict.run["extension_sha256"]}
        _atomic_write(recording_dir / BASELINE_FILE, (json.dumps(new, indent=2, sort_keys=True) + "\n").encode())
        result.updated = True
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=command("gate"), description=__doc__.split("\n\n")[0])
    parser.add_argument("recording", type=Path, help="the recording's folder")
    parser.add_argument("port", type=Path, help="the built port folder (bridge build); for a C unit, the folder with port.mojo")
    parser.add_argument("--target", required=True, help="the original: the .py file or module (or the .c file) the recording was made from")
    parser.add_argument("--seed", type=int, help="the held-out draws' seed (default: a random one, printed)")
    parser.add_argument("--held-out", type=int, default=DEFAULT_HELD_OUT, help=f"fresh inputs per function (default {DEFAULT_HELD_OUT}, at least 1)")
    parser.add_argument("--known-diffs", type=Path, help=f"accepted differences (default: {KNOWN_DIFFS_FILE} in the recording's folder)")
    parser.add_argument("--accept-known-diffs", type=int, help="allow up to N known differences, more than at the last pass (the user decided so)")
    parser.add_argument("--recording-changed", action="store_true", help="the user recorded the unit again: do not check it against the last pass's")
    parser.add_argument("--load-timeout", type=float, default=DEFAULT_LOAD_TIMEOUT)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-isolation", action="store_true", help="run the port without OS isolation from the original")
    parser.add_argument("--no-baseline-update", action="store_true", help="do not write gate.json on a pass")
    args = parser.parse_args(argv)
    if args.held_out < 1:
        print("gate failed to run: --held-out must be at least 1: held-out inputs cannot be turned off", file=sys.stderr)
        return 1
    try:
        result = gate(args.recording, args.port, args.target, seed=args.seed, held_out=args.held_out, known_diffs=args.known_diffs,
                      accept_known_diffs=args.accept_known_diffs, recording_changed=args.recording_changed, isolation=not args.no_isolation,
                      load_timeout=args.load_timeout, update_baseline=not args.no_baseline_update)
    except Exception as e:  # noqa: BLE001 - never exit 0 without a verdict
        message = f"a bug in mojo-anything: {type(e).__name__}: {e}"
        print(json.dumps({"verdict": "error", "error": message}) if args.json else f"gate failed to run: {message}",
              file=sys.stdout if args.json else sys.stderr)
        return 2
    print(json.dumps(result.to_json(), indent=2, ensure_ascii=False) if args.json else result.text())
    return 0 if result.passed else 1


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    sys.exit(main())
