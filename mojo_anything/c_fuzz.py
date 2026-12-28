"""`fuzz` for a C unit (#19): fresh arguments of each function's C types through the original
library and the port's, compared as `diff` compares a recorded case.

The original is compiled again (as record compiles it) and runs unrestricted in its worker; the
port is `port.mojo` built and run as diff runs it (`c_port`). Hypothesis draws each argument from
its C type: an integer anywhere in its type's range (and at its edges), a float of the type's
width (NaN and infinities too), a `const char *` as bytes without NUL, a buffer as bytes (a
bytearray when not `const`), an out-cell's value before the call, a struct's fields. Inputs the
original crashes or times out on are not compared (undefined behaviour). A difference is shrunk,
then run on the original again in fresh workers to confirm it, and `--append` adds it to the
recording as a `"src": "fuzz"` case.
"""

from __future__ import annotations

import json
import math
import struct
import tempfile
import warnings
from pathlib import Path

from mojo_anything import c_port, c_unit
from mojo_anything.c_record import BUFFERS, STRINGS, CLibrary, CRecordFailed, _ints, case_of
from mojo_anything.cases import Case, _call_key, append_fuzz_cases, decode_value, encode_value, finish_interrupted_append
from mojo_anything.diff import KNOWN_DIFFS_FILE, DiffFailed, _accepted_by, compare, read_known_diffs
from mojo_anything.verify import Verified

MAX_BYTES = 300  # a drawn string or buffer: past the 16-, 32- and 64-byte steps of a vectorized loop
FLOAT_EDGES = (0.0, -0.0, 1.0, -1.0, 0.5, 2.0, 3.0, 0.1, 1.5, 1e-300, 1e300, 3e38, 1e-38, math.inf, -math.inf, math.nan)


def _float_edges(bits: int) -> list[float]:
    """The edges a float of `bits` holds exactly: rounded to 32 bits (1e300 to inf) for a `float`."""
    if bits == 64:
        return list(FLOAT_EDGES)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # Distinct by bits, not by value: -0.0 == 0.0 would merge the two zeros.
        return list({struct.pack("f", v): v for v in map(_f32, FLOAT_EDGES)}.values())


def _f32(value: float) -> float:
    try:
        return struct.unpack("f", struct.pack("f", value))[0]
    except OverflowError:
        return math.copysign(math.inf, value)


def _scalar(type_name: str):
    from hypothesis import strategies as st

    _, kind, bits, signed = c_unit.SCALARS[type_name]
    if kind == "bool":
        return st.booleans()
    if kind == "int":
        lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
        return st.one_of(st.sampled_from(_ints(type_name, None)), st.integers(-1000, 1000).filter(lambda v: lo <= v <= hi), st.integers(lo, hi))
    return st.one_of(st.sampled_from(_float_edges(bits)), st.floats(width=bits))


def _sized(item):
    """Up to MAX_BYTES items, the length drawn first: lengths past a few dozen come up too."""
    from hypothesis import strategies as st

    return st.integers(0, MAX_BYTES).flatmap(lambda n: st.lists(item, min_size=n, max_size=n))


def strategy(p: dict):
    """Arguments for one C parameter, as a case passes them (c_unit.call)."""
    from hypothesis import strategies as st

    kind = p["kind"]
    if kind in ("scalar", "out"):
        return _scalar(p["type"])
    if kind == "string":
        return st.one_of(st.sampled_from(STRINGS), _sized(st.integers(1, 255)).map(bytes))
    if kind == "buffer":
        return st.one_of(st.sampled_from(BUFFERS), _sized(st.integers(0, 255)).map(bytes)).map(bytes if p["const"] else bytearray)
    if kind == "struct":
        names = [f for f, _ in p["fields"]]
        return st.tuples(*(_scalar(t) for _, t in p["fields"])).map(lambda values: dict(zip(names, values)))
    raise AssertionError(kind)


def _outcome(out: dict) -> dict:
    """A worker's answer as `compare` reads a recorded line."""
    return {**out, "kwargs_after": {}}


def _fuzz_function(fn: c_unit.Function, original: CLibrary, port: CLibrary, *, seed: int, examples: int, per_call: float, settings: dict,
                   known: list, result, skip: set[str], skip_calls: set[str]):
    from hypothesis import HealthCheck, Phase, Verbosity, given, reject
    from hypothesis import seed as hypothesis_seed
    from hypothesis import settings as hypothesis_settings
    from hypothesis import strategies as st
    from hypothesis.errors import Unsatisfiable

    from mojo_anything.fuzz import Found, _Differs, _key, _kind_of

    name = fn.name
    last: list = []
    result.compared.setdefault(name, 0)
    result.undefined.setdefault(name, 0)
    result.accepted.setdefault(name, 0)

    @hypothesis_settings(max_examples=examples, database=None, deadline=None, derandomize=False, print_blob=False,
                         suppress_health_check=list(HealthCheck), phases=[Phase.generate, Phase.shrink], verbosity=Verbosity.quiet,
                         report_multiple_bugs=False)
    @hypothesis_seed(seed)
    @given(st.tuples(*(strategy(p) for p in fn.python_params())))
    def one(args):
        args = list(args)
        args_enc = [encode_value(a) for a in args]
        if _key(args_enc, {}) in skip_calls:
            reject()
        line = original.call(name, args, per_call)
        if "ok" not in line:  # a crash or a timeout: undefined behaviour, nothing to match
            if "invalid" in line:
                raise CRecordFailed(f"fuzz drew arguments the C types cannot hold ({name}): {line['invalid']}")
            result.undefined[name] += 1
            reject()
        got = _outcome(port.call(name, args, per_call))
        result.compared[name] += 1
        expected = {**_outcome(line), "args": args_enc, "kwargs": {}}
        found = compare(expected, got, compare_messages=settings["compare_messages"], tolerance=settings["float_tolerance"])
        if found is None or _kind_of(found[0]) in skip:
            return
        if _accepted_by(known, Case(name, args, {}, [], {}), got):
            if (name, _key(args_enc, {})) not in result.accepted_inputs:
                result.accepted_inputs.add((name, _key(args_enc, {})))
                result.accepted[name] += 1
            return
        last.append(Found(name, args_enc, {}, *found, expected=line))
        raise _Differs()

    try:
        one()
    except _Differs:
        return last[-1]
    except Unsatisfiable:
        return None
    return None


def fuzz_c(verified: Verified, recording_dir: Path, port_dir: Path, result, *, examples: int, append: bool, known_diffs: Path | None,
           timeout: float | None, load_timeout: float, isolation: bool):
    from mojo_anything.fuzz import CONFIRMATIONS, MAX_ROUNDS, FuzzFailed, _key, _kind_of
    from mojo_anything.record import DEFAULT_TIMEOUT

    rec = verified.recording
    source = Path(verified.file)
    c_unit.configure_char(rec.unit.get("char", "signed") == "signed")
    known_path = known_diffs if known_diffs is not None else recording_dir / KNOWN_DIFFS_FILE
    if known_diffs is not None and not known_diffs.is_file():
        raise FuzzFailed(f"{known_diffs} does not exist")
    result.settings, result.known_name = dict(rec.settings), known_path.name
    result.c_unit = True
    try:
        known = read_known_diffs(known_path, {c.fn for c in rec.cases})
        c_port.check_folder(port_dir)
    except DiffFailed as e:
        raise FuzzFailed(str(e)) from None
    recorded_timeout = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    per_call = timeout if timeout is not None else recorded_timeout
    result.timeout = timeout if timeout is not None and timeout != recorded_timeout else None
    functions = {name: c_unit.Function(name, d["params"], d["returns"]) for name, d in rec.unit["functions"].items()}
    with tempfile.TemporaryDirectory(prefix="mojo-anything-c-fuzz-") as scratch:
        scratch = Path(scratch)
        (scratch / "original").mkdir()
        (scratch / "port").mkdir()
        try:
            original_lib = c_unit.compile_library(source, scratch / "original" / f"lib{source.stem}.so")
            port_lib, warnings = c_port.build(port_dir, scratch / "port")
        except (c_unit.CUnitError, DiffFailed) as e:
            raise FuzzFailed(str(e)) from None
        result.warnings += [f"mojo build: {w}" for w in warnings]
        description = {**rec.unit, "allow_missing": True}
        if isolation:  # the original's build in the scratch folder is denied too
            description["isolate"] = {"denied": [*c_port.denied_paths(source, rec.fingerprint, recording_dir, port_dir, scratch), str(scratch / "original")],
                                      "writable": [str(scratch / "port")]}
        try:
            with CLibrary(original_lib, rec.unit, load_timeout) as original, CLibrary(port_lib, description, load_timeout, what="the port") as port:
                result.missing = sorted(port.missing)
                for name, fn in functions.items():
                    if name in port.missing:
                        continue
                    skip: set[str] = set()
                    skip_calls: set[str] = set()
                    for round_ in range(MAX_ROUNDS):
                        found = _fuzz_function(fn, original, port, seed=result.seed + round_, examples=examples, per_call=per_call,
                                               settings=rec.settings, known=known, result=result, skip=skip, skip_calls=skip_calls)
                        if found is None:
                            break
                        if _confirmed(original_lib, rec.unit, found, per_call, load_timeout, CONFIRMATIONS):
                            result.found.append(found)
                            skip.add(_kind_of(found.channel))
                        else:
                            result.unstable.append(found)
                            skip_calls.add(_key(found.args, found.kwargs))
        except CRecordFailed as e:
            raise FuzzFailed(str(e)) from None
        except Exception as e:
            from hypothesis.errors import FlakyFailure

            if isinstance(e, FlakyFailure):
                raise FuzzFailed("the same input gave different results on the port or the original when Hypothesis ran it again: "
                                 "one of them depends on more than its arguments") from None
            raise
    if sum(result.compared.values()) == 0:
        raise FuzzFailed("no input was compared: the original crashed or timed out on every one, or the port exports none of the recorded functions")
    if append and result.found:
        recorded = {_call_key(c) for c in rec.cases}
        cases = []
        for f in result.found:
            case = case_of(f.fn, [decode_value(a) for a in f.args], f.expected, "fuzz")
            try:
                f.expected.get("stdout", "").encode("utf-8")
            except UnicodeEncodeError:  # bytes that are not UTF-8: a recording holds text
                f.not_appended = "the original printed bytes that are not UTF-8, which a recording cannot hold"
                continue
            if case is not None and _call_key(case) not in recorded:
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


def _confirmed(library: Path, unit: dict, found, per_call: float, load_timeout: float, times: int) -> bool:
    """Whether the original answers the same again, in `times` fresh workers."""
    args = [decode_value(a) for a in found.args]
    for _ in range(times):
        with CLibrary(library, unit, load_timeout) as again:
            if json.dumps(again.call(found.fn, args, per_call), sort_keys=True) != json.dumps(found.expected, sort_keys=True):
                return False
    return True


def run_near(verified: Verified, recording_dir: Path, port_dir: Path, calls: list, *, known: list, isolation: bool, load_timeout: float) -> dict:
    """gate's `held-out-near` for a C unit: each call (a recorded one with one argument changed)
    on the original and the port. A changed argument its C type cannot hold (an int past its
    range, a NUL in a string) is not comparable, as a crash or a timeout of the original is."""
    from mojo_anything.fuzz import CONFIRMATIONS, Found
    from mojo_anything.record import DEFAULT_TIMEOUT

    rec = verified.recording
    source = Path(verified.file)
    per_call = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    out = {"compared": 0, "undefined": 0, "accepted": 0, "found": [], "unstable": [], "shares": []}
    with tempfile.TemporaryDirectory(prefix="mojo-anything-c-near-") as scratch:
        scratch = Path(scratch)
        (scratch / "original").mkdir()
        (scratch / "port").mkdir()
        original_lib = c_unit.compile_library(source, scratch / "original" / f"lib{source.stem}.so")
        port_lib, _ = c_port.build(port_dir, scratch / "port")
        description = {**rec.unit, "allow_missing": True}
        if isolation:
            description["isolate"] = {"denied": [*c_port.denied_paths(source, rec.fingerprint, recording_dir, port_dir, scratch), str(scratch / "original")],
                                      "writable": [str(scratch / "port")]}
        with CLibrary(original_lib, rec.unit, load_timeout) as original, CLibrary(port_lib, description, load_timeout, what="the port") as port:
            for fn, args_enc, _kwargs, _self in calls:
                if fn in port.missing:
                    continue  # the recording check names it
                args = [decode_value(a) for a in args_enc]
                line = original.call(fn, args, per_call)
                if "ok" not in line:
                    out["undefined"] += 1
                    continue
                got = _outcome(port.call(fn, args, per_call))
                out["compared"] += 1
                found = compare({**_outcome(line), "args": args_enc, "kwargs": {}}, got,
                                compare_messages=rec.settings["compare_messages"], tolerance=rec.settings["float_tolerance"])
                if found is None:
                    continue
                if _accepted_by(known, Case(fn, args, {}, [], {}), got):
                    out["accepted"] += 1
                    continue
                f = Found(fn, args_enc, {}, *found, expected=line)
                out["found" if _confirmed(original_lib, rec.unit, f, per_call, load_timeout, CONFIRMATIONS) else "unstable"].append(f)
    return out


def nudge(value, rng):
    """gate's `held-out-near` change for a C argument: a struct with one field changed (never one
    missing, which its type cannot hold), a writable buffer as a `bytes` is changed; else gate's."""
    from mojo_anything.gate import nudge as python_nudge

    if isinstance(value, dict):
        if not value:
            return False, value
        field = rng.choice(list(value))
        changed, item = python_nudge(value[field], rng)
        return changed, {**value, field: item}
    if isinstance(value, bytearray):
        changed, data = python_nudge(bytes(value), rng)
        return changed, bytearray(data)
    return python_nudge(value, rng)
