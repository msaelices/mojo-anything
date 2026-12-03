"""`gate`: the definition of done. One command that decides whether a port can ship.

    python -m mojo_anything.gate <recording dir> <port dir> --target <unit.py> [--seed N] [--held-out N] [--json]

Every check below must pass; a check that cannot run fails. Each failure says why and what to do.

- `recording`: every recorded case matches (`diff`, with its own checks: the recording verifies,
  the build is current, the port is isolated from the original).
- `recording-rerun`: the original, run again in a fresh process on every recorded call, still
  does what the recording says (a recording rewritten with fresh hashes, or one the clock made
  stale, is caught here).
- `held-out-fresh`: fresh inputs drawn from the original's signature match (`fuzz`, seeded).
- `held-out-near`: each recorded call with one argument changed matches.
- `known-diffs`: no more accepted differences than at the last pass (`--accept-known-diffs N`).
- `format`: `mojo format` leaves the port's Mojo files as they are.
- `build-warnings`: the port builds with no warning (bridge's or the compiler's).
- `tests`: the port's own Mojo tests (`test_*.mojo` in its folder) pass, and there are no fewer
  tests or assertions than at the last pass.
- `stubs`: no function is left as bridge's stub.
- `python-calls`: every direct call into Python or native code is declared, with a reason, in
  `python-calls.jsonl` in the port folder.
- `literals`: the port does not spell recorded results the original never spells.
- `recording-mention`: the port does not mention the recording's files.
- `original-mention`: the port does not import or name the original.

On a pass, the baseline (`gate.json`, next to the recording: commit it) is updated: test and
assertion counts and the number of known differences only ever ratchet. Every loosening is on the
verdict's first line.
"""

from __future__ import annotations

import argparse
import copy
import json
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
from mojo_anything.cases import Case, UnencodableValue, _atomic_write, _call_key, decode_value, encode_value, read_recording
from mojo_anything.diff import KNOWN_DIFFS_FILE, DiffFailed, Port, _accepted_by, compare, denied_paths, preflight, run_on_port
from mojo_anything.cases import case_line
from mojo_anything.record import DEFAULT_LOAD_TIMEOUT, DEFAULT_TIMEOUT, Original, RecordFailed, _comparable

BASELINE_FILE = "gate.json"
DECLARED_FILE = "python-calls.jsonl"
DEFAULT_HELD_OUT = 50  # fresh inputs per function
TEST_TIMEOUT = 600.0
STUB_MARK = "is not ported yet"
LITERAL_ESCAPE = re.compile(r"#\s*gate:\s*literal\b:?\s*(.*)")
RECORDING_NAMES = ("cases.jsonl", "recording.json", KNOWN_DIFFS_FILE, BASELINE_FILE)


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
        notes = list(self.loosened)
        if self.baseline is None:
            notes.append(f"no {BASELINE_FILE} yet: nothing to ratchet against" + ("; this pass sets it" if self.passed else ""))
        notes.append(f"held-out seed {self.seed}")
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


def own_mojo_files(port_dir: Path) -> list[Path]:
    """The port's Mojo files: everything but bridge's generated bindings."""
    spec = json.loads((port_dir / bridge.BRIDGE_FILE).read_text("utf-8"))
    generated = f"{bridge.ext_name(spec['module'])}.mojo"
    return sorted(p for p in port_dir.rglob("*.mojo") if p.name != generated and "__mojocache__" not in p.parts)


def is_test(path: Path) -> bool:
    return path.name.startswith("test_")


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


NUMBER = re.compile(r"(?<![\w.])(\d+\.\d+(?:[eE][-+]?\d+)?|\d{3,})(?![\w.])")


def numeric_literals(text: str) -> list[tuple[int, str]]:
    code = bridge._code_only(text)
    return [(code.count("\n", 0, m.start()) + 1, m.group(1)) for m in NUMBER.finditer(code)]


def _recorded_values(value: Any, out: set):
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, str):
        if len(value.strip()) >= 3:
            out.add(value)
    elif isinstance(value, int):
        if abs(value) >= 100:
            out.add(value)
    elif isinstance(value, float):
        if value == value and value not in (float("inf"), float("-inf")) and value != int(value):
            out.add(value)
    elif isinstance(value, dict):
        for k, v in value.items():
            _recorded_values(k, out)
            _recorded_values(v, out)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for v in value:
            _recorded_values(v, out)


def pasted_literals(port_dir: Path, cases: list[Case], original_text: str) -> tuple[list[str], int]:
    """Literals in the port's own Mojo code equal to a recorded result (a return value or a line
    of output) that the original's source never spells; and how many escapes were used. A line
    may opt out with `# gate: literal: <reason>`, which is counted."""
    recorded: set = set()
    for case in cases:
        if case.has_ok:
            _recorded_values(case.ok, recorded)
        for line in case.stdout.splitlines():
            _recorded_values(line, recorded)
    strings = {v for v in recorded if isinstance(v, str)}
    numbers = {v for v in recorded if not isinstance(v, str)}
    found, escapes = [], 0
    for path in own_mojo_files(port_dir):
        text = path.read_text("utf-8")
        if is_test(path):
            continue  # tests spell expected results; the port may not import them (below)
        for number, line in enumerate(bridge._code_only(text).splitlines(), start=1):
            if re.search(r"\b(from|import)\s+test_\w*", line):
                found.append(f"{path.relative_to(port_dir)}:{number}: imports a test file, which the literal check does not read")
        lines = text.splitlines()
        escaped = set()
        for number, line in enumerate(lines, start=1):
            m = LITERAL_ESCAPE.search(line)
            if m:
                if not m.group(1).strip():
                    found.append(f"{path.name}:{number}: `# gate: literal` needs a reason after it")
                else:
                    escaped.add(number)
                    escapes += 1
        rel = path.relative_to(port_dir)
        for number, value in string_literals(text):
            if value in strings and value not in original_text and number not in escaped:
                found.append(f"{rel}:{number}: {value!r}")
        for number, spelled in numeric_literals(text):
            value = float(spelled) if "." in spelled else int(spelled)
            if value in numbers and spelled not in original_text and number not in escaped:
                found.append(f"{rel}:{number}: {spelled}")
    return found, escapes


def mentions(port_dir: Path, needles: list[str], patterns: list[re.Pattern]) -> list[str]:
    out = []
    for path in own_mojo_files(port_dir):
        for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
            if any(n in line for n in needles) or any(p.search(line) for p in patterns):
                out.append(f"{path.relative_to(port_dir)}:{number}: {line.strip()[:80]}")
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
    for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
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


def near_calls(cases: list[Case], seed: int) -> list[tuple[str, list, dict]]:
    """Each recorded call with one argument changed (fn, encoded args, encoded kwargs), new
    calls only."""
    rng = random.Random(seed)
    seen = {_call_key(c) for c in cases}
    out = []
    for case in cases:
        slots = [("a", i) for i in range(len(case.args))] + [("k", k) for k in sorted(case.kwargs)]
        rng.shuffle(slots)
        for kind, key in slots:
            args, kwargs = copy.deepcopy(case.args), copy.deepcopy(case.kwargs)
            target = args if kind == "a" else kwargs
            changed, target[key] = nudge(target[key], rng)
            if not changed:
                continue
            probe = Case(case.fn, args, kwargs, [], {})
            if _call_key(probe) in seen:
                continue
            try:
                out.append((case.fn, [encode_value(a) for a in args], {k: encode_value(v) for k, v in kwargs.items()}))
            except UnencodableValue:
                continue
            seen.add(_call_key(probe))
            break
    return out


def run_near(recording_dir: Path, port_dir: Path, target: str, calls: list, *, known: list, isolation: bool,
             load_timeout: float) -> tuple[int, int, list[fuzz.Found], list[fuzz.Found]]:
    """Compare the original and the port on `calls`. Returns (compared, not compared, confirmed
    differences, inconclusive ones)."""
    verified, spec, shim = preflight(recording_dir, port_dir, target, isolation=isolation, load_timeout=load_timeout)
    rec = verified.recording
    per_call = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    original = Original(target, per_call, load_timeout)
    port = Port(shim, verified.module, verified.file, port_dir, recording_dir,
                denied_paths(verified.file, rec.fingerprint, recording_dir) if isolation else None, per_call, load_timeout)
    compared = undefined = 0
    found, unstable = [], []
    try:
        for seq, (fn, args, kwargs) in enumerate(calls):
            if fn not in spec["functions"]:
                continue
            status, line = original.request(("call", fn, args, kwargs))
            if status == "error":
                raise RecordFailed(f"running the original failed; this is a bug in mojo-anything:\n{line}")
            if status != "ok" or "dropped" in line:
                undefined += 1
                continue
            got = run_on_port(port, seq, fn, args, kwargs)
            compared += 1
            difference = compare(line, got, compare_messages=rec.settings["compare_messages"], tolerance=rec.settings["float_tolerance"])
            if difference is None:
                continue
            if _accepted_by(known, Case(fn, [decode_value(a) for a in args], {k: decode_value(v) for k, v in kwargs.items()}, [], {}), got):
                continue
            f = fuzz.Found(fn, args, kwargs, *difference, expected=line)
            (found if fuzz.confirm(target, f, rec.settings, per_call, load_timeout) else unstable).append(f)
    finally:
        original.close()
        port.close()
    return compared, undefined, found, unstable


# ---------------------------------------------------------------------------------------------
# Mojo: format and tests
# ---------------------------------------------------------------------------------------------


def unformatted(port_dir: Path, mojo: str = "mojo") -> list[str]:
    """The port's own Mojo files `mojo format` would change."""
    files = own_mojo_files(port_dir)
    with tempfile.TemporaryDirectory(prefix="mojo-anything-format-") as scratch:
        copies = []
        for p in files:
            dest = Path(scratch) / p.relative_to(port_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(p, dest)
            copies.append(dest)
        if not copies:
            return []
        run = subprocess.run([mojo, "format", "--quiet", *map(str, copies)], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
        if run.returncode != 0:
            raise RuntimeError(f"mojo format failed: {(run.stdout + run.stderr).strip()[:300]}")
        return [str(p.relative_to(port_dir)) for p, c in zip(files, copies) if p.read_bytes() != c.read_bytes()]


SUMMARY = re.compile(r"(\d+) tests run: (\d+) passed\s*,\s*(\d+) failed\s*,\s*(\d+) skipped")
ASSERTION = re.compile(r"\bassert_\w+\s*\(")


def run_tests(port_dir: Path, mojo: str = "mojo", timeout: float = TEST_TIMEOUT) -> dict:
    """Run every `test_*.mojo` in the port folder. Returns tests, passed, failed, skipped,
    assertions (counted in the source) and, per failing file, its output."""
    total = {"files": 0, "tests": 0, "passed": 0, "failed": 0, "skipped": 0, "assertions": 0, "failures": []}
    for path in sorted(port_dir.rglob("test_*.mojo")):
        if "__mojocache__" in path.parts:
            continue
        total["files"] += 1
        total["assertions"] += len(ASSERTION.findall(bridge._code_only(path.read_text("utf-8"))))
        try:
            run = subprocess.run([mojo, "run", "-I", str(port_dir), str(path)], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                 timeout=timeout, cwd=port_dir)
        except subprocess.TimeoutExpired:
            total["failures"].append(f"{path.name}: took longer than {timeout}s")
            continue
        output = run.stdout + run.stderr
        m = SUMMARY.search(output)
        if not m:
            total["failures"].append(f"{path.name}: no test summary (it must end with TestSuite...run()): {output.strip()[-300:]}")
            continue
        tests, passed, failed, skipped = map(int, m.groups())
        total["tests"] += tests
        total["passed"] += passed
        total["failed"] += failed
        total["skipped"] += skipped
        if failed or run.returncode != 0:
            failing = [line.strip() for line in output.splitlines() if line.strip().startswith("FAIL")]
            total["failures"].append(f"{path.name}: " + ("; ".join(failing) or output.strip()[-300:]))
    return total


# ---------------------------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------------------------


def _checked(result: Result, name: str, fix_on_error: str, fn) -> Any:
    """Run one check; a check that cannot run fails, with what went wrong."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - a check that cannot run fails the gate
        result.checks.append(Check(name, False, f"could not run: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}", fix_on_error))
        return None


def read_baseline(recording_dir: Path) -> dict | None:
    path = recording_dir / BASELINE_FILE
    if not path.exists():
        return None
    data = json.loads(path.read_text("utf-8"))
    if type(data) is not dict or not all(type(data.get(k)) is int for k in ("tests", "assertions", "known_diffs")):
        raise ValueError(f"{path} is not a gate baseline; restore it from version control")
    return data


def gate(
    recording_dir: Path,
    port_dir: Path,
    target: str,
    *,
    seed: int | None = None,
    held_out: int = DEFAULT_HELD_OUT,
    known_diffs: Path | None = None,
    accept_known_diffs: int | None = None,
    isolation: bool = True,
    load_timeout: float = DEFAULT_LOAD_TIMEOUT,
    mojo: str = "mojo",
    update_baseline: bool = True,
) -> Result:
    recording_dir, port_dir = Path(recording_dir), Path(port_dir)
    seed = seed if seed is not None else random.SystemRandom().randrange(2**32)
    result = Result(seed=seed)
    try:
        result.baseline = read_baseline(recording_dir)
    except (ValueError, json.JSONDecodeError) as e:
        result.checks.append(Check("baseline", False, str(e), f"restore {BASELINE_FILE} from version control"))
        return result
    baseline = result.baseline or {}
    known_path = known_diffs if known_diffs is not None else recording_dir / KNOWN_DIFFS_FILE
    if not isolation:
        result.loosened.append("the port was not isolated from the original (--no-isolation)")

    # recording: diff, with its checks.
    verdict = _checked(result, "recording", "fix what diff says, then run gate again",
                       lambda: diff.diff(recording_dir, port_dir, target, known_diffs=known_diffs, isolation=isolation, load_timeout=load_timeout))
    if verdict is None:
        return result  # nothing else can be trusted: the recording or the build is not what it claims
    rec = read_recording(recording_dir)
    if rec.settings.get("float_tolerance") is not None:
        result.loosened.append(f"floats within a relative {rec.settings['float_tolerance']:g}")
    if not rec.settings.get("compare_messages"):
        result.loosened.append("exception messages not compared")
    if verdict.accepted:
        result.loosened.append(f"{verdict.accepted} recorded cases accepted by {known_path.name}")
    if verdict.passed:
        result.checks.append(Check("recording", True, verdict.first_line().removeprefix("diff: ")))
    else:
        groups = "; ".join(f"{fn}: {channel}" for fn, channel in list(verdict.groups)[:5])
        result.checks.append(Check("recording", False, f"{verdict.first_line()}: {groups}", "run diff, and fix the port until every recorded case matches"))

    # recording-rerun: the original still does what the recording says.
    def rerun():
        per_call = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
        original = Original(target, per_call, load_timeout)
        mismatched, compared = [], 0
        try:
            for case in rec.cases:
                if case.crash is not None or case.timeout:
                    continue
                expected = json.loads(case_line(case))
                status, line = original.request(("call", case.fn, expected["args"], expected["kwargs"]))
                compared += 1
                if status != "ok" or _comparable(line, rec.settings["compare_messages"]) != _comparable(
                        {k: v for k, v in expected.items() if k != "src"}, rec.settings["compare_messages"]):
                    mismatched.append(diff._call_text(case))
        finally:
            original.close()
        if mismatched:
            return Check("recording-rerun", False, f"{len(mismatched)} of {compared} recorded calls: the original does something else now: "
                         + "; ".join(mismatched[:5]), "record the unit again; never edit a recording by hand")
        return Check("recording-rerun", True, f"{compared} recorded calls run again on the original")
    check = _checked(result, "recording-rerun", "check that the original loads", rerun)
    if check:
        result.checks.append(check)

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
        if found.passed:
            accepted = sum(found.accepted.values())
            if accepted:
                result.loosened.append(f"{accepted} held-out inputs accepted by {known_path.name}")
            return Check("held-out-fresh", True, f"{total} fresh inputs compared in {len(found.compared)} functions")
        problems = [f"{f.fn}: {f.channel} on {f.call_text()}" for f in found.found]
        problems += [f"{f.fn}: inconclusive on {f.call_text()}" for f in found.unstable]
        problems += [f"{fn}: nothing compared" for fn in found.not_compared] + [f"{fn}: not in the port" for fn in found.missing]
        return Check("held-out-fresh", False, "; ".join(problems[:5]),
                     "the port matches the recording but not inputs it never saw: port the logic, not the recorded answers "
                     f"(fuzz --seed {seed} shows each, and --append adds it to the recording)")
    check = _checked(result, "held-out-fresh", "run fuzz to see why it cannot compare", fresh)
    if check:
        result.checks.append(check)

    # held-out-near: recorded calls with one argument changed.
    def near():
        calls = near_calls(rec.cases, seed)
        if not calls:
            return Check("held-out-near", False, "no recorded call has an argument that can be changed",
                         "record calls with arguments (record --inputs) so held-out inputs can be made from them")
        known = diff.read_known_diffs(known_path, {c.fn for c in rec.cases})
        compared, undefined, found, unstable = run_near(recording_dir, port_dir, target, calls, known=known, isolation=isolation,
                                                        load_timeout=load_timeout)
        if compared == 0:
            return Check("held-out-near", False, f"0 of {len(calls)} compared: the original crashed or timed out on every one",
                         "check the original's behavior near the recorded inputs")
        if found or unstable:
            problems = [f"{f.fn}: {f.channel} on {f.call_text()}" for f in found] + [f"{f.fn}: inconclusive on {f.call_text()}" for f in unstable]
            return Check("held-out-near", False, "; ".join(problems[:5]),
                         "the port matches the recorded calls but not calls next to them: it may have memorized the recording")
        return Check("held-out-near", True, f"{compared} near-recorded calls compared" + (f", {undefined} not comparable" if undefined else ""))
    check = _checked(result, "held-out-near", "check that the original and the port load", near)
    if check:
        result.checks.append(check)

    # format.
    def fmt():
        changed = unformatted(port_dir, mojo)
        if changed:
            return Check("format", False, f"mojo format changes {', '.join(changed)}", f"run `mojo format` on them, then `bridge build {port_dir}`")
        return Check("format", True)
    check = _checked(result, "format", "check that mojo is on the PATH", fmt)
    if check:
        result.checks.append(check)

    # build-warnings.
    build_info = json.loads((port_dir / bridge.BUILD_FILE).read_text("utf-8"))
    if "compiler_warnings" not in build_info:
        result.checks.append(Check("build-warnings", False, "build.json does not hold the compiler's warnings (built by an older bridge)",
                                   f"run `bridge build {port_dir}`"))
    else:
        warnings = [w for w in build_info.get("warnings", []) if not w.startswith("the port reaches Python or native code directly")]
        warnings += build_info["compiler_warnings"]
        result.checks.append(Check("build-warnings", not warnings, "; ".join(w.splitlines()[0] for w in warnings[:5]),
                                   "fix each warning in port.mojo, then bridge build"))

    # tests.
    def tests():
        got = run_tests(port_dir, mojo)
        detail = f"{got['passed']}/{got['tests']} passed in {got['files']} files, {got['assertions']} assertions"
        if got["files"] == 0 or got["tests"] == 0:
            return Check("tests", False, "no tests", f"write the port's tests in {port_dir}/test_*.mojo (a TestSuite), then bridge build"), got
        if got["failures"]:
            return Check("tests", False, f"{detail}: " + "; ".join(got["failures"][:3]), "fix the port or the failing tests"), got
        fewer = [f"{k}: {got[k]} now, {baseline[k]} at the last pass" for k in ("tests", "assertions") if k in baseline and got[k] < baseline[k]]
        if fewer:
            return Check("tests", False, "; ".join(fewer), "tests are never removed to pass: restore them"), got
        return Check("tests", True, detail), got
    checked = _checked(result, "tests", "check that mojo is on the PATH and the tests build", tests)
    counts = None
    if checked:
        result.checks.append(checked[0])
        counts = checked[1]

    # stubs.
    stubs = mentions(port_dir, [STUB_MARK], [re.compile(r'Error\(\s*"NotImplementedError')])
    result.checks.append(Check("stubs", not stubs, "; ".join(stubs[:5]), "port every function: replace bridge's stubs"))

    # python-calls.
    declared, problems = read_declared(port_dir)
    calls = build_info.get("python_calls") or []
    undeclared = [c for c in calls if _call_site(c) not in declared]
    unused = sorted(f"{f}: {c}" for f, c in declared - {_call_site(c) for c in calls})
    if problems or undeclared:
        result.checks.append(Check("python-calls", False, "; ".join((problems + [f"undeclared: {c}" for c in undeclared])[:6]),
                                   f"port it to Mojo, or declare each in {DECLARED_FILE} as "
                                   '{"file": ..., "call": ..., "reason": why Mojo cannot do it}, then bridge build'))
    else:
        result.checks.append(Check("python-calls", True, f"{len(calls)} declared" + (f"; declared but not found: {', '.join(unused)}" if unused else "")))
    if calls and not undeclared:
        result.loosened.append(f"{len(calls)} declared calls into Python")

    # literals, recording-mention, original-mention.
    unit_file = Path(target).resolve() if Path(target).suffix == ".py" else None
    original_text = ""
    if unit_file is not None:
        root = unit_file.parent
        sources = [unit_file] + [root / k for k in rec.fingerprint.get("files", {}) if k.endswith(".py") and not k.startswith(("{", "?"))]
        original_text = "\n".join(p.read_text("utf-8", errors="replace") for p in sources if p.is_file())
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

    if result.passed and update_baseline and counts is not None:
        new = {"tests": max(counts["tests"], baseline.get("tests", 0)), "assertions": max(counts["assertions"], baseline.get("assertions", 0)),
               "known_diffs": len(entries), "extension_sha256": build_info["extension_sha256"], "cases_sha256": verdict.run["cases_sha256"]}
        _atomic_write(recording_dir / BASELINE_FILE, (json.dumps(new, indent=2, sort_keys=True) + "\n").encode())
        result.updated = True
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mojo_anything.gate", description=__doc__.split("\n\n")[0])
    parser.add_argument("recording", type=Path, help="the recording's folder")
    parser.add_argument("port", type=Path, help="the built port folder (bridge build)")
    parser.add_argument("--target", required=True, help="the original: the .py file or module the recording was made from")
    parser.add_argument("--seed", type=int, help="the held-out draws' seed (default: a random one, printed)")
    parser.add_argument("--held-out", type=int, default=DEFAULT_HELD_OUT, help=f"fresh inputs per function (default {DEFAULT_HELD_OUT})")
    parser.add_argument("--known-diffs", type=Path, help=f"accepted differences (default: {KNOWN_DIFFS_FILE} in the recording's folder)")
    parser.add_argument("--accept-known-diffs", type=int, help="allow up to N known differences, more than at the last pass (the user decided so)")
    parser.add_argument("--load-timeout", type=float, default=DEFAULT_LOAD_TIMEOUT)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-isolation", action="store_true", help="run the port without OS isolation from the original")
    parser.add_argument("--no-baseline-update", action="store_true", help="do not write gate.json on a pass")
    args = parser.parse_args(argv)
    if args.held_out < 1:
        parser.error("--held-out must be at least 1: held-out inputs cannot be turned off")
    try:
        result = gate(args.recording, args.port, args.target, seed=args.seed, held_out=args.held_out, known_diffs=args.known_diffs,
                      accept_known_diffs=args.accept_known_diffs, isolation=not args.no_isolation, load_timeout=args.load_timeout,
                      update_baseline=not args.no_baseline_update)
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
