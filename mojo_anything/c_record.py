"""`record` for a C unit (#19): compile it, read its functions, call each on generated edge cases
and given inputs (each call in a forked child), and save what it did.

A call's outcome is its result (`ok`) with `errno` after it, or `crash` (a signal, or `exit N`)
or `timeout`. Arguments after the call hold a mutable buffer's content and an out-pointer's
value. Every call runs twice, in two worker processes; a function whose results differ depends
on the clock, random or the environment and is left out with that reason.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import random
import select
import struct
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from mojo_anything import c_unit
from mojo_anything.cases import Case, Recording, case_line, decode_value, encode_value, write_recording
from mojo_anything.lock import unit_lock

MANY_CRASHES = 0.2  # warn when more than this share of a function's calls crash


class CRecordFailed(Exception):
    pass


# ---------------------------------------------------------------------------------------------
# Generated arguments
# ---------------------------------------------------------------------------------------------


# Edge values of a `const char *` and of a byte buffer (fuzz draws them too).
STRINGS = (b"", b"a", b"hello", b"Hello, World!", b" ", b"\t\n", b"0", b"-1", b"\x7f", b"\xff\xfe", b"aeiou" * 10)
BUFFERS = (b"", b"\x00", b"a", b"\xff" * 4, bytes(range(256)), b"Wikipedia", b"\x00" * 16)


def _ints(type_name: str, rng: random.Random | None) -> list[int]:
    _, _, bits, signed = c_unit.SCALARS[type_name]
    lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
    edges = {lo, hi, lo + 1, hi - 1, 0, 1, 2, 7, 10, 100, 255, 256, 65535, 65536}
    if signed:
        edges |= {-1, -2, -7, -100}
    return sorted(v for v in edges if lo <= v <= hi)


def _value(p: dict, rng: random.Random, edge: int | None):
    """One argument for parameter `p`: the `edge`-th edge value when given, else a random one."""
    kind = p["kind"]
    if kind in ("scalar", "out"):
        return _scalar(p["type"], rng, edge)
    if kind == "string":
        pool = STRINGS
        if edge is not None and edge < len(pool):
            return pool[edge]
        n = rng.choice([0, 1, 2, 3, 5, 8, 16, 33, 64])
        return bytes(rng.choice(range(1, 256)) if rng.random() < 0.2 else rng.choice(range(32, 127)) for _ in range(n))
    if kind == "buffer":
        pool = BUFFERS
        data = pool[edge] if edge is not None and edge < len(pool) else bytes(rng.randrange(256) for _ in range(rng.choice([0, 1, 2, 3, 7, 8, 15, 16, 31, 64, 100])))
        return bytes(data) if p["const"] else bytearray(data)
    if kind == "struct":
        return {f: _scalar(t, rng, edge) for f, t in p["fields"]}
    raise AssertionError(kind)


def _scalar(type_name: str, rng: random.Random, edge: int | None):
    _, kind, bits, signed = c_unit.SCALARS[type_name]
    if kind == "bool":
        return bool(edge % 2) if edge is not None else rng.random() < 0.5
    if kind == "int":
        edges = _ints(type_name, rng)
        if edge is not None and edge < len(edges):
            return edges[edge]
        lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
        return rng.randint(lo, hi) if rng.random() < 0.5 else max(lo, min(hi, rng.randint(-1000, 1000)))
    edges = [0.0, -0.0, 1.0, -1.0, 0.5, 2.0, 3.0, 1e-300 if bits == 64 else 1e-38, 1e300 if bits == 64 else 3e38,
             math.inf, -math.inf, math.nan, 0.1, 1.5]
    value = edges[edge] if edge is not None and edge < len(edges) else rng.choice([rng.uniform(-1e3, 1e3), rng.uniform(-1, 1), rng.gauss(0, 1e6)])
    if bits == 32:  # exactly a float (32 bits)
        value = struct.unpack("f", struct.pack("f", value))[0]
    return value


def generate(fn: c_unit.Function, count: int, seed: int) -> list[list]:
    rng = random.Random(f"{seed}:{fn.name}")
    params = fn.python_params()
    calls: list[list] = []
    if not params:
        return [[]]
    longest = 20
    for edge in range(longest):  # each parameter at each of its edge values, the others at theirs
        calls.append([_value(p, rng, edge) for p in params])
    while len(calls) < count:
        calls.append([_value(p, rng, None) for p in params])
    seen, out = set(), []
    for args in calls[:max(count, 1)]:
        key = json.dumps([encode_value(a) for a in args], sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(args)
    return out


# ---------------------------------------------------------------------------------------------
# The library, called through a worker
# ---------------------------------------------------------------------------------------------


ANSWER_GRACE = 30.0  # seconds past a call's own timeout before its worker counts as stuck


class CLibrary:
    """A compiled C library, called through `_c_worker` in its own process."""

    def __init__(self, library: Path, unit_description: dict, load_timeout: float = 60.0, what: str = "the original"):
        self.what = what
        root = str(Path(__file__).resolve().parent.parent)  # mojo-anything, importable from any folder
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")])), "LC_ALL": "C"}
        self.proc = subprocess.Popen([sys.executable, "-m", "mojo_anything._c_worker", str(library)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        self.proc.stdin.write(json.dumps(unit_description) + "\n")
        self.proc.stdin.flush()
        ready, _, _ = select.select([self.proc.stdout], [], [], load_timeout)
        if not ready:  # a constructor that never returns
            self.proc.kill()
            self.close()
            raise CRecordFailed(f"{library.name} did not load in {load_timeout:g}s (a constructor that does not return?)")
        try:
            first = json.loads(self.proc.stdout.readline() or "{}")
        except ValueError:
            first = {}
        if type(first) is not dict:
            first = {}
        if "refused" in first:
            self.close()
            raise CRecordFailed(str(first["refused"]))
        if "missing" in first and not first.get("ready"):
            self.close()
            raise CRecordFailed(f"{library.name} does not export {', '.join(first['missing'])}: compiled out by an #if"
                                " (the stand-in headers in mojo_anything/c_headers define fewer macros than libc's?)")
        if not first.get("ready"):
            self.close()
            raise CRecordFailed(f"{library.name} could not be loaded")
        self.missing = set(first.get("missing") or [])

    def call(self, fn: str, args: list, timeout: float) -> dict:
        """One call's answer. The worker runs the library's code (its constructors, fork handlers):
        an answer that does not come, or is not one the worker writes, is an error, never a value."""
        self.proc.stdin.write(json.dumps({"fn": fn, "args": [encode_value(a) for a in args], "timeout": timeout}) + "\n")
        self.proc.stdin.flush()
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout + ANSWER_GRACE)
        if not ready:
            self.proc.kill()
            raise CRecordFailed(f"the C worker running {self.what} did not answer a call to {fn}")
        line = self.proc.stdout.readline()
        if not line:
            raise CRecordFailed(f"the C worker running {self.what} stopped")
        try:
            out = json.loads(line)
        except ValueError:
            out = None
        if type(out) is not dict or not ({"ok", "crash", "timeout", "invalid", "internal"} & out.keys()):
            self.proc.kill()
            raise CRecordFailed(f"the C worker running {self.what} wrote an answer it does not write (from the library's own code?)")
        if "internal" in out:
            raise CRecordFailed(f"calling {fn} failed in this tool, not in {self.what}: {out['internal']}")
        return out

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:  # a library that keeps it running: not left behind
            self.proc.kill()
            self.proc.wait()
        with contextlib.suppress(Exception):
            self.proc.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


NOT_TEXT = "printed bytes that are not UTF-8, which a recording (text) cannot hold"  # a `char *` result is bytes: only output can be


def case_of(fn: str, args: list, out: dict, src: str) -> Case | None:
    """The recorded case for a worker's answer; None for arguments the C types cannot hold."""
    if "invalid" in out:
        return None
    stdout = out.get("stdout", "")
    if "ok" in out:
        return Case(fn, list(args), {}, [decode_value(a) for a in out["args_after"]], {}, ok=decode_value(out["ok"]), has_ok=True,
                    stdout=stdout, src=src, errno=out["errno"])
    if "crash" in out:
        return Case(fn, list(args), {}, list(args), {}, crash=out["crash"], stdout=stdout, src=src)
    return Case(fn, list(args), {}, list(args), {}, timeout=True, stdout=stdout, src=src)


def record_c(target: str, out: Path, *, functions: list[str] | None = None, inputs: list[dict] | None = None, count: int = 200,
             seed: int = 0, timeout: float = 5.0, load_timeout: float = 60.0, compare_messages: bool = False,
             float_tolerance: float | None = None):
    from mojo_anything.record import Report

    source = Path(target).resolve()
    if not source.is_file():
        raise CRecordFailed(f"{target} does not exist")
    try:
        unit = c_unit.read_unit(source)
        fingerprint = c_unit.fingerprint(source)
    except c_unit.CUnitError as e:
        raise CRecordFailed(str(e)) from None
    report = Report()
    read = set(unit.functions) | set(unit.refused)
    for name, why in unit.refused.items():
        report.skipped[name] = why
    wanted = functions or list(unit.functions)
    unknown = [n for n in wanted if n not in unit.functions]
    if unknown:
        raise CRecordFailed("; ".join(unit.refused.get(n, f"{n} is not a function with external linkage defined in {source.name}") for n in unknown))
    if functions is None:
        unit.functions = {n: f for n, f in unit.functions.items() if n in wanted}
    else:
        unit.functions = {n: unit.functions[n] for n in wanted}
    if not unit.functions:
        raise CRecordFailed(f"{source.name} has no function v1 can check")
    if count < 0 or (count == 0 and not inputs):
        raise CRecordFailed("--cases must be positive (0 only with --inputs)")
    calls: list[tuple[str, list, str]] = []
    for name, fn in unit.functions.items():
        calls += [(name, args, "generated") for args in generate(fn, count, seed)] if count else []
    seen = {json.dumps([fn, [encode_value(a) for a in args]]) for fn, args, _ in calls}
    for call in inputs or []:
        if "fn" not in call:
            raise CRecordFailed("--inputs: a C unit takes calls ({\"fn\": name, \"args\": [...]}), not sequences on a class")
        if call["fn"] not in unit.functions:
            raise CRecordFailed(f"--inputs calls {call['fn']}, which is not recorded")
        if call.get("kwargs"):
            raise CRecordFailed(f"--inputs: a C function takes no keyword arguments ({call['fn']})")
        args = [decode_value(a) for a in call["args"]]
        key = json.dumps([call["fn"], call["args"]])
        if key in seen:  # already a generated or an earlier input call
            calls = [(f, a, "inputs" if json.dumps([f, [encode_value(x) for x in a]]) == key else s) for f, a, s in calls]
            continue
        seen.add(key)
        calls.append((call["fn"], args, "inputs"))
    with tempfile.TemporaryDirectory(prefix="mojo-anything-c-") as scratch:
        try:
            library = c_unit.compile_library(source, Path(scratch) / f"lib{source.stem}.so")
        except c_unit.CUnitError as e:
            raise CRecordFailed(str(e)) from None
        description = unit.describe()
        exported = c_unit.exported_functions(library)
        if exported is not None:
            unread = sorted(exported - read)
            if unread:
                report.warnings.append(f"{', '.join(unread)}: exported by the library but not read from {source.name}"
                                       " (an #if the stand-in headers in mojo_anything/c_headers decide differently from libc's?)")
        with CLibrary(library, description, load_timeout) as first, CLibrary(library, description, load_timeout) as second:
            answers = [(fn, args, src, first.call(fn, args, timeout)) for fn, args, src in calls]
            again = [second.call(fn, args, timeout) for fn, args, _ in reversed(calls)][::-1]
    cases: list[Case] = []
    invalid = Counter()
    not_text = Counter()  # calls whose output holds bytes that are not UTF-8
    unstable: dict[str, str] = {}
    for (fn, args, src, a), b in zip(answers, again):
        if a != b:
            unstable.setdefault(fn, f"two runs of the same call differ ({json.dumps([encode_value(x) for x in args])[:120]}): "
                                    "it depends on the clock, random or the environment")
        case = case_of(fn, args, a, src)
        if case is None:
            invalid[fn] += 1
            if src == "inputs":
                raise CRecordFailed(f"--inputs: {a['invalid']}")
            continue
        try:
            case_line(case).encode("utf-8")
        except UnicodeEncodeError:  # a recording holds text: these bytes have no place in it
            if src == "inputs":
                raise CRecordFailed(f"--inputs: {fn}({json.dumps([encode_value(x) for x in args])[1:-1][:120]}) {NOT_TEXT}") from None
            not_text[fn] += 1
            continue
        cases.append(case)
    for fn, n in not_text.items():
        if not any(c.fn == fn for c in cases) and fn not in unstable:
            unstable[fn] = f"every call {NOT_TEXT}"
    for fn, why in unstable.items():
        report.skipped[fn] = why
        unit.functions.pop(fn, None)
    if functions:
        left = [n for n in functions if n in unstable]
        if left:
            raise CRecordFailed("; ".join(f"{n}: {unstable[n]}" for n in left))
    cases = [c for c in cases if c.fn in unit.functions]
    for fn, n in sorted(invalid.items()):
        if fn in unit.functions:
            report.warnings.append(f"{fn}: {n} generated calls left out, their arguments do not fit the C types")
    for fn, n in sorted(not_text.items()):
        if fn in unit.functions:
            report.warnings.append(f"{fn}: {n} generated call{'s' if n != 1 else ''} left out: {NOT_TEXT}")
    if not cases:
        raise CRecordFailed("no case could be recorded")
    for c in cases:
        report.per_fn[c.fn]["ok" if c.has_ok else "crash" if c.crash else "timeout"] += 1
    for fn, counts in report.per_fn.items():
        total = sum(counts.values())
        if counts["crash"] > MANY_CRASHES * total:
            report.warnings.append(f"{fn}: {counts['crash']} of {total} calls crash: undefined behavior, counted apart from N/N by diff;"
                                   " give real inputs with --inputs")
    report.cases = len(cases)
    settings = {"compare_messages": compare_messages, "float_tolerance": float_tolerance}
    with unit_lock(out):
        write_recording(Path(out), Recording(cases=cases, fingerprint=fingerprint, settings=settings, unit=unit.describe()))
    return report
