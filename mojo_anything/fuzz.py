"""`fuzz`: fresh inputs through the original and the port, to find differences the recording did
not cover.

    python -m mojo_anything.fuzz <recording dir> <port dir> --target <unit.py> [--seed N] [--examples N] [--append] [--json]

Runs the same checks as `diff` first (the recording verifies, the port folder is what bridge
built; a C unit's is `c_fuzz`, docs/fuzz.md). Then, for each recorded function the port has, Hypothesis draws arguments the original's
signature allows (from its type hints, or what `record` infers without them), calls the original
and the port on each, and compares them exactly as `diff` does. A difference is shrunk to a
minimal input, run on the original again in a fresh process to confirm it, and printed as a line
for `inputs.jsonl`; `--append` adds it to the recording as a `"src": "fuzz"` case, so `diff`
replays it from then on.

The seed is printed on the first line; pass it back with `--seed` to repeat a run. Inputs the
original crashes or times out on are not compared. Comparing nothing is a failure.
"""

from __future__ import annotations

from mojo_anything import command

import argparse
import array
import json
import os
import random
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mojo_anything import bridge, generate
from mojo_anything.cases import (SCHEMA_GRAPHS, Case, RecordingError, UnencodableValue, _call_key, _schema, append_fuzz_cases, decode_value,
                                 encode_value, finish_interrupted_append, numbered)
from mojo_anything.diff import (KNOWN_DIFFS_FILE, DiffFailed, Port, _accepted_by, _call_text, compare, denied_paths, preflight,
                                in_port, read_known_diffs, run_chain, run_on_port)
from mojo_anything.record import DEFAULT_LOAD_TIMEOUT, DEFAULT_TIMEOUT, Original, RecordFailed, _comparable, call_original

DEFAULT_EXAMPLES = 100
MAX_SIZE = 8  # items in a drawn list, set or dict
MAX_ROUNDS = 5  # per function: each round looks for a kind of difference not found yet


class FuzzFailed(Exception):
    """`fuzz` cannot run, or found nothing to compare: there is no verdict."""


class _Differs(Exception):
    pass


# ---------------------------------------------------------------------------------------------
# Strategies from the original's shapes (generate.shape_of, as JSON)
# ---------------------------------------------------------------------------------------------


def _as_set(items: list) -> set:
    try:
        return set(items)
    except TypeError:
        return set()


def _as_frozenset(items: list) -> frozenset:
    return frozenset(_as_set(items))


def _as_dict(pairs: list) -> dict:
    out = {}
    for k, v in pairs:
        try:
            out[k] = v
        except TypeError:
            pass
    return out


def strategy(shape: Any, depth: int = 0):
    """Values of a shape: the edge values `record` walks, and anything else Hypothesis draws."""
    from hypothesis import strategies as st

    if shape == "int":
        return st.one_of(st.sampled_from(generate.EDGE_INTS), st.integers())
    if shape == "float":
        return st.one_of(st.sampled_from(generate.EDGE_FLOATS), st.floats())
    if shape == "number":
        return st.one_of(strategy("int"), strategy("float"))
    if shape == "str":
        # Hypothesis's text leans to small code points: also strings of every plane's characters (#54).
        planes = st.lists(st.sampled_from(generate.STR_CHARS), max_size=12).map("".join)
        twins = st.lists(st.sampled_from(generate.TWINS), max_size=6).map("".join)
        return st.one_of(st.sampled_from(generate.EDGE_STRS), st.text(), planes, twins)
    if shape == "bool":
        return st.booleans()
    if shape == "bytes":
        return st.one_of(st.sampled_from(generate.EDGE_BYTES), st.binary())
    if shape == "bytearray":
        return strategy("bytes").map(bytearray)
    if shape == "none":
        return st.none()
    if shape == "unknown":
        scalars = [st.none(), st.booleans(), strategy("int"), strategy("float"), strategy("str")]
        if depth < 2:
            scalars.append(st.lists(strategy("unknown", depth + 1), max_size=MAX_SIZE))
        return st.one_of(scalars)
    if shape == "list":
        return st.lists(strategy("unknown", depth + 1), max_size=MAX_SIZE)
    kind = shape[0]
    if kind in ("list", "set", "frozenset", "list-as-tuple"):
        items = st.lists(strategy(shape[1], depth + 1), max_size=0 if depth > 2 else MAX_SIZE)
        if kind == "set":
            return items.map(_as_set)
        if kind == "frozenset":
            return items.map(_as_frozenset)
        return items.map(tuple) if kind == "list-as-tuple" else items
    if kind == "tuple":
        return st.tuples(*(strategy(s, depth + 1) for s in shape[1]))
    if kind == "dict":
        pairs = st.lists(st.tuples(strategy(shape[1], depth + 1), strategy(shape[2], depth + 1)), max_size=0 if depth > 2 else MAX_SIZE)
        return pairs.map(_as_dict)
    if kind == "array":  # of the typecode the recording holds (unit.arrays)
        typecode = shape[1]
        if typecode == "d":
            item = strategy("float")
        elif typecode == "f":
            item = st.floats(width=32)
        else:
            bits = 8 * array.array(typecode).itemsize
            lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if typecode.islower() else (0, (1 << bits) - 1)
            item = st.one_of(st.sampled_from([lo, hi, 0, 1, hi - 1] + ([-1, lo + 1] if lo else [])), st.integers(lo, hi))
        return st.lists(item, max_size=0 if depth > 2 else MAX_SIZE).map(lambda items: array.array(typecode, items))
    if kind == "memoryview":  # over a new array of the recorded format
        return strategy(["array", shape[1]], depth).map(memoryview)
    if kind == "ndarray":  # a new one of the recorded dtype
        import numpy

        from mojo_anything.cases import NUMPY_DTYPES

        dtype = shape[1]
        return strategy(["array", NUMPY_DTYPES[dtype]], depth).map(
            lambda items: numpy.frombuffer(items, dtype=dtype).copy() if items else numpy.zeros(0, dtype=dtype))
    if kind == "union":
        return st.one_of(*(strategy(s, depth) for s in shape[1]))
    if kind == "literal":
        return st.sampled_from([decode_value(v) for v in shape[1]])
    raise FuzzFailed(f"cannot draw values of shape {shape!r}")


def with_typecodes(params: dict[str, list[dict]], arrays: dict[str, dict[str, str]]) -> None:
    """Give each array.array parameter the typecode its recording holds (`unit.arrays`): fuzz
    draws arrays of that one only. One without is refused: the recording is older or the
    signature changed."""
    for fn, ps in params.items():
        for p in ps:
            if p["shape"] in ("array", "memoryview", "ndarray"):
                typecode = arrays.get(fn, {}).get(p["name"])
                if typecode is None:
                    what = {"array": "an array.array", "memoryview": "a memoryview", "ndarray": "a NumPy array"}[p["shape"]]
                    raise FuzzFailed(f"{fn} takes {what} ({p['name']}) whose typecode the recording does not hold: record again")
                p["shape"] = [p["shape"], typecode]


def call_strategy(params: list[dict]):
    """(args, kwargs) for a function's parameters. Parameters with a default are sometimes left
    out; once a positional one is, every later positional one is too."""
    from hypothesis import strategies as st

    @st.composite
    def draw_call(draw):
        args, kwargs, dropping = [], {}, False
        for p in params:
            if p["has_default"] and (dropping or draw(st.booleans())):
                dropping = dropping or p["kind"] == "positional"
                continue
            value = draw(strategy(p["shape"]))
            if p["kind"] == "keyword":
                kwargs[p["name"]] = value
            else:
                args.append(value)
        return args, kwargs

    return draw_call()


# ---------------------------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------------------------


@dataclass
class Found:
    fn: str
    args: list  # encoded
    kwargs: dict  # encoded
    channel: str
    where: str
    how: str
    expected: dict  # the original's line
    appended: bool = False
    not_appended: str = ""  # why --append left it out
    self_: dict | None = None  # encoded: the instance's state before a method call
    sequence: dict | None = None  # the generated calls that reached it, for a class
    numbered: bool = False  # a recording@4 call: self and the arguments are one case's numbering

    def call_text(self) -> str:
        decoded, args, kwargs = decode_call(self.self_, self.args, self.kwargs, self.numbered)
        return _call_text(Case(self.fn, args, kwargs, [], {}, self_=decoded))

    def inputs_line(self) -> str:
        if self.sequence is not None:  # a state is reached by calls, never given (docs/classes.md)
            return json.dumps({"seq": self.sequence}, ensure_ascii=False)
        if self.self_ is not None:
            return ""  # a recorded state with other arguments: no sequence of calls is known to reach it
        return json.dumps({"fn": self.fn, "args": self.args, "kwargs": self.kwargs}, ensure_ascii=False)


@dataclass
class Result:
    seed: int
    examples: int
    isolated: bool = True
    settings: dict = field(default_factory=dict)  # the recording's
    timeout: float | None = None  # per call, when fuzz ran with another than the recording's
    known_name: str = KNOWN_DIFFS_FILE
    compared: dict[str, int] = field(default_factory=dict)  # per function
    undefined: dict[str, int] = field(default_factory=dict)  # the original crashed, timed out or gave a value record cannot hold
    accepted: dict[str, int] = field(default_factory=dict)  # distinct inputs whose difference known-diffs accepted
    accepted_inputs: set = field(default_factory=set, repr=False)
    found: list[Found] = field(default_factory=list)
    unstable: list[Found] = field(default_factory=list)  # the original did something else again
    missing: list[str] = field(default_factory=list)  # recorded, but not in the port
    shares: list[str] = field(default_factory=list)  # why the original does what no port can match (shares what the port copies, changes state outside the fields), once each
    shared: int = 0  # inputs where it does
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # from verify: not loosenings, said on the first line
    c_unit: bool = False  # a C unit's port (#19): no exceptions, so no messages to compare

    @property
    def not_compared(self) -> list[str]:
        return sorted(fn for fn, n in self.compared.items() if n == 0)

    @property
    def passed(self) -> bool:
        # An input the original answered differently in a fresh process is not a pass either:
        # fuzz could not tell whether the port is right there.
        return not self.found and not self.unstable and not self.missing and not self.not_compared and not self.shares

    def first_line(self) -> str:
        total = sum(self.compared.values())
        line = f"fuzz: seed {self.seed}, up to {self.examples} inputs per function: {total} compared in {len(self.compared)} functions"
        if self.found:
            line += f"; {len(self.found)} differ"
        if self.unstable:
            line += f"; {len(self.unstable)} inconclusive"
        if self.shares:
            line += f"; {self.shared} do what no port can match (share a list or an instance the port copies, or keep state outside the fields)"
        loosened = []
        if sum(self.accepted.values()):
            loosened.append(f"{sum(self.accepted.values())} differences accepted by {self.known_name}")
        if sum(self.undefined.values()):
            loosened.append(f"{sum(self.undefined.values())} inputs not compared: the original crashed, timed out or gave a value record cannot hold")
        if self.settings.get("float_tolerance") is not None:
            loosened.append(f"floats within a relative {self.settings['float_tolerance']:g}")
        if self.settings and not self.settings.get("compare_messages") and not self.c_unit:
            loosened.append("exception messages not compared")
        if self.timeout is not None:
            loosened.append(f"--timeout {self.timeout:g}s per call instead of the recording's")
        if not self.isolated:
            loosened.append("the port was not isolated from the original (--no-isolation)")
        return line + (f" ({'; '.join(loosened)})" if loosened else "") + "".join(f"; {n}" for n in self.notes)

    def text(self) -> str:
        out = [self.first_line(), ""]
        for fn in self.compared:
            out.append(f"  {fn}: {self.compared[fn]} compared" + (f", {self.undefined[fn]} not compared" if self.undefined.get(fn) else "")
                       + (f", {self.accepted[fn]} accepted" if self.accepted.get(fn) else ""))
            if self.undefined.get(fn, 0) > self.compared[fn]:
                out[-1] += ": the original crashed, timed out or gave a value record cannot hold on most inputs, so fuzz says little about it"
        for f in self.found:
            out += ["", f"{f.fn}: {f.channel}", f"  {f.call_text()}", f"    {f.where + ': ' if f.where else ''}{f.how}".rstrip()]
            if f.inputs_line():
                out.append(f"  inputs.jsonl: {f.inputs_line()}" + ("  (appended to the recording)" if f.appended else ""))
            if f.not_appended:
                out.append(f"  not appended: {f.not_appended}")
        for f in self.unstable:
            out.append(f"\n{f.fn}: inconclusive: the original did something else when called again on {f.call_text()}, "
                       "so fuzz cannot tell whether the port is right there; it depends on more than its arguments")
        for text in self.shares:
            out.append(f"\n{text}; a caller who changes it later sees the difference")
        for fn in self.missing:
            out.append(f"\n{fn}: recorded, but not in the port")
        for fn in self.not_compared:
            out.append(f"\n{fn}: nothing compared: the original crashed, timed out or gave a value record cannot hold on every input drawn")
        out += [f"\nwarning: {w}" for w in self.warnings]
        return "\n".join(out)

    def to_json(self) -> dict:
        return {
            "verdict": "pass" if self.passed else "fail",
            "seed": self.seed,
            "examples": self.examples,
            "isolated": self.isolated,
            "settings": self.settings,
            "timeout": self.timeout,
            "compared": self.compared,
            "undefined": self.undefined,
            "accepted": self.accepted,
            "found": [{"fn": f.fn, "args": f.args, "kwargs": f.kwargs, **({"self": f.self_} if f.self_ is not None else {}), "channel": f.channel, "where": f.where, "how": f.how,
                       "inputs_line": f.inputs_line(), "appended": f.appended, "not_appended": f.not_appended} for f in self.found],
            "unstable": [{"fn": f.fn, "args": f.args, "kwargs": f.kwargs} for f in self.unstable],
            "missing": self.missing,
            "shares": self.shares,
            "not_compared": self.not_compared,
            "warnings": self.warnings,
        }


def decode_call(self_: dict | None, args: list, kwargs: dict, numbering: bool = False) -> tuple[dict | None, list, dict]:
    """A call's encoded self, arguments and keyword arguments, decoded together: in a recording@4
    case (`numbering`) they are one numbering, walked in that order (docs/hierarchies.md, part 2)."""
    with numbered(numbering):
        decoded = None if self_ is None else {k: decode_value(v) for k, v in self_.items()}
        return decoded, [decode_value(a) for a in args], {k: decode_value(v) for k, v in kwargs.items()}


def _key(args: list, kwargs: dict) -> str:
    return json.dumps([args, kwargs], sort_keys=True)


def _kind_of(channel: str) -> str:
    """A difference's kind, for looking past it: its channel without the values."""
    return channel.split(":")[0]


def _fuzz_function(fn: str, params: list[dict], original: Original, port: Port, *, seed: int, examples: int, settings: dict,
                   known: list, counter: list[int], result: Result, skip: set[str], skip_calls: set[str]) -> Found | None:
    """Look for one difference of a kind not in `skip`, on a call not in `skip_calls`; return it
    shrunk to a minimal input."""
    from hypothesis import HealthCheck, Phase, Verbosity, given, reject
    from hypothesis import seed as hypothesis_seed
    from hypothesis import settings as hypothesis_settings
    from hypothesis.errors import Unsatisfiable

    last: list[Found] = []
    result.compared.setdefault(fn, 0)
    result.undefined.setdefault(fn, 0)
    result.accepted.setdefault(fn, 0)

    @hypothesis_settings(max_examples=examples, database=None, deadline=None, derandomize=False, print_blob=False,
                         suppress_health_check=list(HealthCheck), phases=[Phase.generate, Phase.shrink], verbosity=Verbosity.quiet,
                         report_multiple_bugs=False)
    @hypothesis_seed(seed)
    @given(call_strategy(params))
    def one(call):
        args, kwargs = call
        try:
            args_enc, kwargs_enc = [encode_value(a) for a in args], {k: encode_value(v) for k, v in kwargs.items()}
        except UnencodableValue:
            reject()
        if _key(args_enc, kwargs_enc) in skip_calls:
            reject()
        status, line = original.request(("call", fn, args_enc, kwargs_enc))
        if status == "error":
            raise FuzzFailed(f"running the original failed; this is a bug in mojo-anything:\n{line}")
        if status == "ok" and line.get("shares"):  # the original does what no port can match
            result.shared += 1
            if f"{fn}: {line['dropped']}" not in result.shares:
                result.shares.append(f"{fn}: {line['dropped']}")
            reject()
        if status != "ok" or "dropped" in line:  # a crash, a timeout, or a value record cannot hold
            result.undefined[fn] += 1
            reject()
        counter[0] += 1
        got = run_on_port(port, counter[0], fn, args_enc, kwargs_enc)
        result.compared[fn] += 1
        found = compare(line, got, compare_messages=settings["compare_messages"], tolerance=settings["float_tolerance"])
        if found is None or _kind_of(found[0]) in skip:
            return
        if _accepted_by(known, Case(fn, [decode_value(a) for a in args_enc], {k: decode_value(v) for k, v in kwargs_enc.items()}, [], {}), got):
            if (fn, _key(args_enc, kwargs_enc)) not in result.accepted_inputs:  # shrinking replays inputs
                result.accepted_inputs.add((fn, _key(args_enc, kwargs_enc)))
                result.accepted[fn] += 1
            return
        last.append(Found(fn, args_enc, kwargs_enc, *found, expected=line))
        raise _Differs()

    try:
        one()
    except _Differs:
        return last[-1]  # Hypothesis replays the minimal failing input last
    except Unsatisfiable:
        return None
    return None


def _fuzz_classes(classes: list[str], spec: dict, original: Original, port: Port, *, seed: int, examples: int, settings: dict, known: list,
                  counter: list[int], result: Result, per_call: float, load_timeout: float, numbering: bool = False) -> list[Found]:
    """Fresh sequences on the original, as record makes them with another seed; each call of each
    sequence on the port, from the state the original was in. Returns the differences, the first
    of each kind per method (the calls are already single steps: nothing to shrink). `numbering`:
    the recording is a recording@4, so is every fresh call (the recording decides, as record's)."""
    found: list[Found] = []
    status, planned = original.request(("plan_classes", classes, examples, seed), load_timeout)
    if status != "ok":
        raise FuzzFailed(f"could not plan calls on the classes: {status}: {planned}")
    original.request(("register_classes", classes), load_timeout)
    kinds: set[tuple[str, str]] = set()
    for name in classes:  # every constructor and method must get compared: "0 compared" fails
        # An abstract class (docs/hierarchies.md): only its constructor, which raises; no instance calls a method.
        methods = [] if spec["classes"][name].get("abstract") else spec["classes"][name]["methods"]
        for fn in [f"{name}.__init__", *(f"{name}.{m}" for m in methods)]:
            result.compared.setdefault(fn, 0)
            result.undefined.setdefault(fn, 0)
            result.accepted.setdefault(fn, 0)
    for name in classes:
        if name not in planned["classes"]:
            result.warnings.append(f"{name}: no fresh sequences: {planned['skipped'].get(name, 'not planned')}")
            continue
        for sequence in planned["classes"][name]["sequences"]:
            status, answer = original.request(("run_seq", {**sequence, "numbered": numbering}), per_call * (1 + len(sequence["steps"])))
            if status == "ok" and answer.get("shares"):
                result.shared += 1
                if f"{name}: {answer['refused']}" not in result.shares:
                    result.shares.append(f"{name}: {answer['refused']}")
                continue
            if status != "ok" or "refused" in answer:  # a timeout, a crash, or a state record cannot hold
                # Counted against the step that broke a rule; a timeout or a crash names none: the
                # constructor, where the sequence starts.
                blamed = answer.get("fn") if status == "ok" and isinstance(answer, dict) else None
                blamed = blamed or f"{name}.__init__"
                result.undefined[blamed] = result.undefined.get(blamed, 0) + 1
                continue
            for line in answer["lines"]:
                fn = line["fn"]
                result.compared.setdefault(fn, 0)
                result.undefined.setdefault(fn, 0)
                result.accepted.setdefault(fn, 0)
                counter[0] += 1
                got = run_on_port(port, counter[0], fn, line["args"], line["kwargs"], line.get("self"), numbering)
                result.compared[fn] += 1
                diff = compare(line, got, compare_messages=settings["compare_messages"], tolerance=settings["float_tolerance"])
                if diff is None or (fn, _kind_of(diff[0])) in kinds:
                    continue
                case = Case.from_json({k: v for k, v in line.items() if not k.startswith("_")} | {"src": "fuzz"}, numbered=numbering)
                if _accepted_by(known, case, got):
                    result.accepted[fn] += 1
                    continue
                kinds.add((fn, _kind_of(diff[0])))
                found.append(Found(fn, line["args"], line["kwargs"], *diff, expected=line, self_=line.get("self"), sequence=sequence,
                                   numbered=numbering))
            # The same calls on one port instance, built by the constructor: state the port keeps
            # outside its fields, or an instance from `_from_state` behaving otherwise, shows here.
            lines = answer["lines"]
            if not all(in_port(spec, ln["fn"]) for ln in lines):
                continue
            # A recording@4 step is a case of its own: its recorded self numbers the nodes its
            # arguments share with it, and the port's sequence node stands for it.
            steps = [[ln["fn"], ln["args"], ln["kwargs"], *([ln["self"]] if numbering and "self" in ln else [])] for ln in lines]
            chained = run_chain(port, counter[0] + 1, steps, per_call, numbering)
            counter[0] += len(lines)
            for line, got in zip(lines, chained):
                diff = compare(line, got, compare_messages=settings["compare_messages"], tolerance=settings["float_tolerance"])
                if diff is None:
                    continue
                case = Case.from_json({k: v for k, v in line.items() if not k.startswith("_")} | {"src": "fuzz"}, numbered=numbering)
                if _accepted_by(known, case, got):
                    break  # the rest of the sequence follows from an accepted difference
                channel = f"on one instance through the sequence: {diff[0]}"
                if (line["fn"], _kind_of(channel)) not in kinds:
                    kinds.add((line["fn"], _kind_of(channel)))
                    found.append(Found(line["fn"], line["args"], line["kwargs"], channel, *diff[1:], expected=line, self_=line.get("self"),
                                       sequence=sequence, numbered=numbering))
                break
    return found


def confirm_class(target: str, found: Found, settings: dict, per_call: float, load_timeout: float) -> bool:
    """`confirm` for a call on an instance: the same call, in fresh processes, on an instance
    rebuilt from the state (a constructor call made again), must do the same."""
    strip = lambda line: {k: v for k, v in line.items() if not k.startswith("_")}  # noqa: E731
    for _ in range(CONFIRMATIONS):
        again = Original(target, per_call, load_timeout)
        try:
            status, line = call_original(again, found.fn, found.args, found.kwargs, found.self_, set(), found.numbered if found.numbered else None)
        finally:
            again.close()
        if not (status == "ok" and "dropped" not in line
                and _comparable(strip(line), settings["compare_messages"]) == _comparable(strip(found.expected), settings["compare_messages"])):
            return False
    return True


CONFIRMATIONS = 2  # fresh processes the original must agree in, like record's two runs


def confirm(target: str, found: Found, settings: dict, per_call: float, load_timeout: float) -> bool:
    """Whether the original does the same again on the input, in each of CONFIRMATIONS fresh
    processes: a difference counts only if it is the original's behavior and not state left by
    earlier calls or the process (such as the order of a set)."""
    for _ in range(CONFIRMATIONS):
        again = Original(target, per_call, load_timeout)
        try:
            status, line = again.request(("call", found.fn, found.args, found.kwargs))
        finally:
            again.close()
        if not (status == "ok" and "dropped" not in line
                and _comparable(line, settings["compare_messages"]) == _comparable(found.expected, settings["compare_messages"])):
            return False
    return True


def unrecorded_reads(line: dict, fingerprint: dict, unit_file: str) -> list[str]:
    """What the original's call read or tried to import that the recording's fingerprint does
    not cover: a case depending on them would not go stale when they change."""
    root = Path(unit_file).parent
    python_dirs = [Path(p).resolve() for p in {sys.prefix, sys.base_prefix}]
    files = fingerprint.get("files", {})
    out = []
    for path in line.get("_opened", []):
        p = Path(path)
        if p.is_relative_to(root):
            key = str(p.relative_to(root)) or "."
            if key not in files and key + "/" not in files:
                out.append(key)
        elif not any(p.is_relative_to(d) for d in python_dirs):
            out.append(path)
    out += [name for name in line.get("_absent", []) if "?" + name not in files]
    return out


def fuzz(
    recording_dir: Path,
    port_dir: Path,
    target: str,
    *,
    seed: int | None = None,
    examples: int = DEFAULT_EXAMPLES,
    append: bool = False,
    known_diffs: Path | None = None,
    timeout: float | None = None,
    load_timeout: float = DEFAULT_LOAD_TIMEOUT,
    isolation: bool = True,
) -> Result:
    if examples < 1:
        raise FuzzFailed("--examples must be positive")
    recording_dir, port_dir = Path(recording_dir), Path(port_dir)
    seed = seed if seed is not None else random.SystemRandom().randrange(2**32)
    result = Result(seed=seed, examples=examples, isolated=isolation)
    try:
        undone = finish_interrupted_append(recording_dir)
    except RecordingError as e:
        raise FuzzFailed(str(e)) from None
    if undone:
        result.warnings.append(undone)
    try:
        # recording@4 (docs/hierarchies.md, part 2): compared once bridge builds such ports.
        verified, spec, shim = preflight(recording_dir, port_dir, target, isolation=isolation, load_timeout=load_timeout, c_unit=True,
                                         graphs_built=bridge.GRAPH_BINDINGS)
    except DiffFailed as e:
        raise FuzzFailed(str(e)) from None
    result.notes += verified.notes
    if spec is None:  # a C unit (#19): the original's library and the port's, called alike
        from mojo_anything import c_fuzz

        return c_fuzz.fuzz_c(verified, recording_dir, port_dir, result, examples=examples, append=append, known_diffs=known_diffs,
                             timeout=timeout, load_timeout=load_timeout, isolation=isolation)
    rec = verified.recording
    numbering = _schema(rec.unit) == SCHEMA_GRAPHS
    known_path = known_diffs if known_diffs is not None else recording_dir / KNOWN_DIFFS_FILE
    if known_diffs is not None and not known_diffs.is_file():
        raise FuzzFailed(f"{known_diffs} does not exist")
    result.settings, result.known_name = dict(rec.settings), known_path.name
    try:
        known = read_known_diffs(known_path, {c.fn for c in rec.cases})
    except DiffFailed as e:
        raise FuzzFailed(str(e)) from None
    functions = [fn for fn in rec.unit["functions"] if fn in spec["functions"]]
    result.missing = [fn for fn in rec.unit["functions"] if fn not in spec["functions"]]
    classes = [c for c in rec.unit.get("classes", {}) if c in spec.get("classes", {})]
    result.missing += [c for c in rec.unit.get("classes", {}) if c not in spec.get("classes", {})]
    recorded_timeout = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    per_call = timeout if timeout is not None else recorded_timeout
    result.timeout = timeout if timeout is not None and timeout != recorded_timeout else None

    original = Original(target, per_call, load_timeout)
    port = Port(shim, verified.module, verified.file, port_dir, recording_dir,
                denied_paths(verified.file, rec.fingerprint, recording_dir) if isolation else None, per_call, load_timeout)
    try:
        status, params = original.request(("params", functions), load_timeout)
        if status != "ok":
            raise FuzzFailed(f"could not read the signatures of {target}: {status}: {params}")
        with_typecodes(params, rec.unit.get("arrays", {}))
        counter = [0]
        for fn in functions:
            # Each round looks past what earlier rounds found: kinds of difference confirmed, and
            # the exact inputs that were inconclusive (never a whole kind for those: a real
            # difference of the same kind elsewhere must still be found).
            skip: set[str] = set()
            skip_calls: set[str] = set()
            for round_ in range(MAX_ROUNDS):
                found = _fuzz_function(fn, params[fn], original, port, seed=seed + round_, examples=examples, settings=rec.settings,
                                       known=known, counter=counter, result=result, skip=skip, skip_calls=skip_calls)
                if found is None:
                    break
                if confirm(target, found, rec.settings, per_call, load_timeout):
                    result.found.append(found)
                    skip.add(_kind_of(found.channel))
                else:
                    result.unstable.append(found)
                    skip_calls.add(_key(found.args, found.kwargs))
        if classes:
            for found in _fuzz_classes(classes, spec, original, port, seed=seed, examples=examples, settings=rec.settings, known=known,
                                       counter=counter, result=result, per_call=per_call, load_timeout=load_timeout, numbering=numbering):
                (result.found if confirm_class(target, found, rec.settings, per_call, load_timeout) else result.unstable).append(found)
    except RecordFailed as e:
        raise FuzzFailed(str(e)) from None
    except DiffFailed as e:
        raise FuzzFailed(str(e)) from None
    except Exception as e:
        from hypothesis.errors import FlakyFailure

        if isinstance(e, FlakyFailure):
            raise FuzzFailed("the same input gave different results on the port or the original when Hypothesis ran it again: "
                             "one of them depends on more than its arguments") from None
        raise
    finally:
        original.close()
        port.close()
    if sum(result.compared.values()) == 0:
        raise FuzzFailed("no input was compared: the original crashed or timed out on every one, or the recording has no function the port has")

    if append and result.found:
        recorded = {_call_key(c) for c in rec.cases}
        cases = []
        for f in result.found:
            reads = unrecorded_reads(f.expected, rec.fingerprint, verified.file)
            if reads:
                f.not_appended = (f"the original read {', '.join(reads)}, which the recording does not fingerprint: "
                                  "record again with this input in inputs.jsonl")
                continue
            line = {k: v for k, v in f.expected.items() if not k.startswith("_")}
            case = Case.from_json({**line, "src": "fuzz"}, numbered=numbering)
            if _call_key(case) not in recorded:
                cases.append(case)
                recorded.add(_call_key(case))
                f.appended = True
        try:
            append_fuzz_cases(recording_dir, cases)
        except BaseException:
            finish_interrupted_append(recording_dir)
            for f in result.found:
                f.appended = False
            raise
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=command("fuzz"), description=__doc__.split("\n\n")[0])
    parser.add_argument("recording", type=Path, help="the recording's folder")
    parser.add_argument("port", type=Path, help="the built port folder (bridge build); for a C unit, the folder with port.mojo")
    parser.add_argument("--target", required=True, help="the original: the .py file or module (or the .c file) the recording was made from")
    parser.add_argument("--seed", type=int, help="repeat a run (default: a random seed, printed)")
    parser.add_argument("--examples", type=int, default=DEFAULT_EXAMPLES, help=f"inputs drawn per function (default {DEFAULT_EXAMPLES})")
    parser.add_argument("--append", action="store_true", help="add each confirmed difference to the recording as a fuzz case")
    parser.add_argument("--known-diffs", type=Path, help=f"accepted differences (default: {KNOWN_DIFFS_FILE} in the recording's folder)")
    parser.add_argument("--timeout", type=float, help="seconds per call (default: the recording's)")
    parser.add_argument("--load-timeout", type=float, default=DEFAULT_LOAD_TIMEOUT)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-isolation", action="store_true", help="run the port without OS isolation from the original")
    args = parser.parse_args(argv)
    try:
        result = fuzz(args.recording, args.port, args.target, seed=args.seed, examples=args.examples, append=args.append,
                      known_diffs=args.known_diffs, timeout=args.timeout, load_timeout=args.load_timeout, isolation=not args.no_isolation)
    except Exception as e:  # noqa: BLE001 - no verdict: never exit as if a difference was found
        message = str(e) if isinstance(e, (FuzzFailed, RecordingError)) else f"a bug in mojo-anything: {type(e).__name__}: {e}"
        if args.json:
            print(json.dumps({"verdict": "error", "error": message}))
        else:
            print(f"fuzz failed: {message}", file=sys.stderr)
        return 2
    print(json.dumps(result.to_json(), indent=2, ensure_ascii=False) if args.json else result.text())
    return 0 if result.passed else 1


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    # The module's own main: c_fuzz raises mojo_anything.fuzz.FuzzFailed, not __main__'s.
    from mojo_anything.fuzz import main as _main

    sys.exit(_main())
