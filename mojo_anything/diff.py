"""`diff`: replay every recorded case against the Mojo port and say where it differs.

    python -m mojo_anything.diff <recording dir> <port dir> --target <unit.py or module> [--json]

Before anything runs, the recording is verified against the original (`verify`: hashes,
settings, fingerprint) and the port folder against what was built (`bridge.check`). The port
then runs in its own process, where the original cannot be imported or read, one case at a
time, with the recording's per-call timeout. A case matches when the outcome, the value or the
exception type (and message, if the recording compares messages), the output and the arguments
after the call all match. Floats compare exactly unless the recording was made with a float
tolerance. A crash or timeout of the port, an argument the port's types cannot take
(`PortCannotTake`) and an error naming no Python exception (`PortError`) never match.

Differences the user accepted are read from `known-diffs.jsonl` (see docs/diff.md); they are
counted apart from matches, capped at a tenth of the cases, and printed on the first line.
"""

from __future__ import annotations

from mojo_anything import command

import argparse
import json
import math
import os
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mojo_anything
from mojo_anything import _port_worker, bridge, graphs, isolate
from mojo_anything.cases import (SCHEMA_GRAPHS, SIDECAR_FILE, Case, RecordingError, _schema, Obj, _atomic_write, _call_key, case_line, decode_value,
                                 numbered)
from mojo_anything.mojo_types import INT_MAX, INT_MIN
from mojo_anything.record import DEFAULT_LOAD_TIMEOUT, DEFAULT_TIMEOUT, Original, RecordFailed
from mojo_anything.verify import Stale, verify

KNOWN_DIFFS_FILE = "known-diffs.jsonl"
KNOWN_DIFFS_CAP = 0.10  # at most this share of the cases can be accepted differences (V5)
CONDITIONS = ("int-beyond-i64",)
EXAMPLES_PER_GROUP = 3
MAX_ANSWER = 64 * 1024 * 1024
ANSWER_FIELDS = {"seq", "ok", "err", "stdout", "args_after", "kwargs_after", "self_after", "refused", "unencodable", "stdout_not_utf8", "reached_original",
                 "walked", "earlier"}


class DiffFailed(Exception):
    """`diff` cannot run: the verdict would not mean anything. The message says what to do."""


# ---------------------------------------------------------------------------------------------
# Comparing values (encoded, so types stay exact) and finding the first difference
# ---------------------------------------------------------------------------------------------


def _kind(enc: Any) -> str:
    if isinstance(enc, dict) and len(enc) == 1 and next(iter(enc)).startswith("$"):
        return {"$int": "an int", "$float": "a float", "$str": "a str", "$bytes": "bytes", "$bytearray": "a bytearray", "$array": "an array", "$memoryview": "a memoryview", "$ndarray": "a NumPy array",
                "$tuple": "a tuple", "$set": "a set", "$frozenset": "a frozenset", "$dict": "a dict"}.get(next(iter(enc)), "a value")
    return {type(None): "None", bool: "a bool", int: "an int", float: "a float", str: "a str", list: "a list", dict: "a dict"}[type(enc)]


def _floats_match(a: float, b: float, tolerance: float | None) -> bool:
    if tolerance is None:
        return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
    return abs(a - b) <= tolerance * max(abs(a), abs(b))


def first_difference(expected: Any, got: Any, path: str, tolerance: float | None) -> tuple[str, str] | None:
    """Where two encoded values first differ, and how; None when they match."""
    big = {"$int", "$float"}
    exp_marker = next(iter(expected)) if isinstance(expected, dict) and len(expected) == 1 and next(iter(expected)).startswith("$") else None
    got_marker = next(iter(got)) if isinstance(got, dict) and len(got) == 1 and next(iter(got)).startswith("$") else None
    if {exp_marker, got_marker} & _INSTANCE_MARKERS:
        return _instance_difference(expected, got, exp_marker, got_marker, path, tolerance)
    if _kind(expected) != _kind(got):
        return path, f"{_kind(expected)} expected, got {_kind(got)}"
    if exp_marker in big or got_marker in big:  # big ints, NaN, infinities: exact
        return None if expected == got else (path, f"{_show(expected)} expected, got {_show(got)}")
    if exp_marker == "$str" or got_marker == "$str":
        expected, got = decode_value(expected), decode_value(got)
    elif exp_marker != got_marker:  # a dict with non-string keys against one with string keys
        return path, f"{_show(expected)} expected, got {_show(got)}"
    elif exp_marker in ("$bytes", "$bytearray"):  # by byte, not by hex digit
        expected, got = bytes.fromhex(expected[exp_marker]), bytes.fromhex(got[got_marker])
        if expected == got:
            return None
        i = next((i for i, (a, b) in enumerate(zip(expected, got)) if a != b), None)
        if i is None:
            return path, f"{len(expected)} bytes expected, got {len(got)}"
        return f"{path}, byte {i}", f"0x{expected[i]:02x} expected, got 0x{got[i]:02x}"
    elif exp_marker in ("$array", "$memoryview", "$ndarray"):  # its typecode, then item by item
        (exp_code, exp_items), (got_code, got_items) = expected[exp_marker], got[got_marker]
        if exp_code != got_code:
            what = {"$array": "an array of typecode", "$memoryview": "a memoryview of format", "$ndarray": "a NumPy array of dtype"}[exp_marker]
            return path, f"{what} {exp_code!r} expected, got one of {got_code!r}"
        expected, got = exp_items, got_items
    elif exp_marker is not None:
        expected, got = expected[exp_marker], got[got_marker]
    if isinstance(expected, float):
        return None if _floats_match(expected, got, tolerance) else (path, f"{expected!r} expected, got {got!r}")
    if isinstance(expected, str):
        if expected == got:
            return None
        i = next((i for i, (a, b) in enumerate(zip(expected, got)) if a != b), min(len(expected), len(got)))
        return f"{path}, character {i}", f"{_around(expected, i)} expected, got {_around(got, i)}"
    if isinstance(expected, list):
        for i, (a, b) in enumerate(zip(expected, got)):
            where = first_difference(a, b, f"{path}[{i}]", tolerance)
            if where:
                return where
        if len(expected) != len(got):
            return path, f"{len(expected)} items expected, got {len(got)}"
        return None
    if isinstance(expected, dict):
        if list(expected) != list(got):
            return path, f"keys {list(expected)} expected, got {list(got)}"
        for key in expected:
            where = first_difference(expected[key], got[key], f"{path}.{key}", tolerance)
            if where:
                return where
        return None
    return None if expected == got else (path, f"{_show(expected)} expected, got {_show(got)}")


_INSTANCE_MARKERS = {"$obj", "$ref", "$self"}


def _instance_text(enc: Any, marker: str | None) -> str:
    """An encoded instance for a reader, numbered or not (recording@4 numbers each case's)."""
    if marker == "$self":
        return "self (the instance the call is on)"
    if marker == "$ref" and type(enc["$ref"]) is int:
        return f"instance #{enc['$ref']} of the case again (shared)"
    if marker == "$obj" and type(enc["$obj"]) is list and enc["$obj"] and type(enc["$obj"][0]) is str:
        name = _a(enc["$obj"][0].rpartition(".")[2])
        return f"{name} of its own (#{enc['$obj'][2]})" if len(enc["$obj"]) == 3 else name
    return _kind(enc)


def _a(name: str) -> str:
    return f"{'an' if name[:1].lower() in 'aeiou' else 'a'} {name}"


def _instance_difference(expected: Any, got: Any, exp_marker: str | None, got_marker: str | None, path: str,
                         tolerance: float | None) -> tuple[str, str] | None:
    """Where two values first differ when either is an instance: its class, its fields, or which
    instance of the case it is (sharing, recording@4)."""
    if exp_marker == got_marker == "$self":
        return None
    if exp_marker == got_marker == "$ref":
        return None if expected == got else (path, f"{_instance_text(expected, exp_marker)} expected, got {_instance_text(got, got_marker)}")
    if exp_marker == got_marker == "$obj":
        (exp_name, exp_fields, *exp_k), (got_name, got_fields, *got_k) = expected["$obj"], got["$obj"]
        if exp_name != got_name:
            return path, f"{_a(exp_name.rpartition('.')[2])} expected, got {_a(got_name.rpartition('.')[2])}"
        where = first_difference(exp_fields, got_fields, path, tolerance)
        if where or exp_k == got_k:
            return where
        return path, f"{_instance_text(expected, exp_marker)} expected, got {_instance_text(got, got_marker)}"
    return path, f"{_instance_text(expected, exp_marker)} expected, got {_instance_text(got, got_marker)}"


def _show(enc: Any) -> str:
    try:
        text = repr(decode_value(enc))
    except RecordingError:  # holds a numbered instance, which only its whole case decodes
        text = json.dumps(enc, ensure_ascii=False)
    return text if len(text) <= 60 else text[:57] + "..."


def _around(text: str, i: int) -> str:
    start = max(0, i - 10)
    return ("..." if start else "") + repr(text[start : i + 10]) + ("..." if i + 10 < len(text) else "")


def _outcome(line: dict) -> str:
    for kind in ("ok", "err", "crash", "timeout"):
        if kind in line:
            return kind
    return "nothing"


def _describe(line: dict) -> str:
    kind = _outcome(line)
    if kind == "ok":
        return "a return"
    if kind == "err":
        return f"{line['err']['type']}"
    if kind == "crash":
        return f"a crash ({line['crash']})"
    return "a timeout" if kind == "timeout" else "nothing"


def compare(expected: dict, got: dict, *, compare_messages: bool, tolerance: float | None) -> tuple[str, str, str] | None:
    """None when the port's call matches the recorded one; else (channel, where, how) of the
    first difference. `channel` groups differences: it never holds a value."""
    if "channel" in got:
        return "wrote to diff's channel", "", f"the port's process sent {got['channel']}"
    if got.get("reached_original"):
        return "reached the original", "", "the port tried to reach the original: " + ", ".join(got["reached_original"])
    if "unencodable" in got:
        return "value", "", got["unencodable"]
    exp_kind, got_kind = _outcome(expected), _outcome(got)
    if got.get("refused"):
        return f"port refused ({got['refused']})", "", got["err"]["message"]
    if "walked" in got:  # recording@4: the port's rebuilt self and arguments open the case's numbering
        walked = {"self": expected["self"], "args": expected["args"], "kwargs": expected["kwargs"]} if "self" in expected else \
            {"args": expected["args"], "kwargs": expected["kwargs"]}
        for name in walked:
            where = first_difference(walked[name], got["walked"].get(name), name, None) if name in got["walked"] else (name, "missing")
            if where:
                return "the instances rebuilt from the recording", where[0], f"{where[1]} (the port's _from_state does not rebuild what it is given)"
        if list(got["walked"]) != list(walked):
            return "the instances rebuilt from the recording", "", f"{list(walked)} expected, got {list(got['walked'])}"
    if got.get("earlier"):  # docs/hierarchies.md, part 2: a node an earlier call built
        return ("a node built by an earlier call", "", "the outcome holds " + ", ".join(got["earlier"]) +
                ", built before this call and not given to it: the original builds every node it returns anew")
    if exp_kind != got_kind:
        return f"outcome: {_describe(expected)} expected, got {_describe(got)}", "", (got["err"]["message"] if got_kind == "err" else "")
    if exp_kind == "timeout":
        return None
    if exp_kind == "crash":
        return None if expected["crash"] == got["crash"] else (f"crash: {expected['crash']} expected, got {got['crash']}", "", "")
    if exp_kind == "err":
        if expected["err"]["type"] != got["err"]["type"]:
            return f"exception type: {expected['err']['type']} expected, got {got['err']['type']}", "", got["err"]["message"]
        if compare_messages and expected["err"]["message"] != got["err"]["message"]:
            where = first_difference(expected["err"]["message"], got["err"]["message"], "message", None)
            return f"err.message of {expected['err']['type']}", where[0], where[1]
    else:
        where = first_difference(expected["ok"], got["ok"], "ok", tolerance)
        if where:
            return "ok", where[0], where[1]
    if ("errno" in expected or "errno" in got) and expected.get("errno") != got.get("errno"):  # a C unit's call (#19)
        return "errno", "errno", f"{expected.get('errno')} expected, got {got.get('errno')}"
    if got.get("stdout_not_utf8"):
        return "stdout", "stdout", "the port wrote bytes that are not UTF-8"
    if expected["stdout"] != got["stdout"]:
        where = first_difference(expected["stdout"], got["stdout"], "stdout", None)
        return "stdout", where[0], where[1]
    for name in ("args_after", "kwargs_after"):
        where = first_difference(expected[name], got[name], name, tolerance)
        if where:
            return name, where[0], where[1]
    if "self_after" in expected or "self_after" in got:  # the instance after the call (docs/classes.md)
        if "self_after" not in got or "self_after" not in expected:
            return "self_after", "self_after", "the instance's state after the call is missing"
        where = first_difference(expected["self_after"], got["self_after"], "self_after", tolerance)
        if where:
            return "self_after", where[0], where[1]
    return None


# ---------------------------------------------------------------------------------------------
# Known differences
# ---------------------------------------------------------------------------------------------


def answer_problem(answer: Any, seq: int, numbering: bool = False) -> str | None:
    """Why a call's answer from the port's process is not one `_port_worker.call` writes, or
    None. The port controls that process, so the answer is checked like any untrusted input.
    `numbering` (recording@4): its values are one case's, decoded whole in the walk's order,
    `walked` (self and the arguments, as the port rebuilt them) first."""
    if type(answer) is not dict or not set(answer) <= ANSWER_FIELDS:
        return "an answer of the wrong shape"
    if answer.get("seq") != seq or type(answer.get("seq")) is not int:
        return f"an answer to another call than call {seq}"
    if type(answer.get("stdout")) is not str or type(answer.get("args_after")) is not list or type(answer.get("kwargs_after")) is not dict:
        if "unencodable" not in answer:
            return "an answer without output or arguments"
    outcomes = [k for k in ("ok", "err", "unencodable") if k in answer]
    if not outcomes:
        return "an answer without an outcome"
    if "err" in answer:
        err = answer["err"]
        if type(err) is not dict or set(err) != {"type", "message"} or not all(type(v) is str for v in err.values()):
            return "a malformed exception"
    if "refused" in answer and (answer["refused"] not in ("PortCannotTake", "PortError") or "err" not in answer):
        return "a malformed refusal"
    if "reached_original" in answer and (type(answer["reached_original"]) is not list or not all(type(x) is str for x in answer["reached_original"])):
        return "a malformed report"
    if "unencodable" in answer and type(answer["unencodable"]) is not str:
        return "a malformed report"
    if "self_after" in answer and (type(answer["self_after"]) is not dict or not all(type(k) is str for k in answer["self_after"])):
        return "a malformed instance state"
    if ("walked" in answer or "earlier" in answer) and not numbering:
        return "an answer of the wrong shape"
    walked = answer.get("walked", {})
    if type(walked) is not dict or not set(walked) <= {"self", "args", "kwargs"} or type(walked.get("args", [])) is not list \
            or type(walked.get("kwargs", {})) is not dict or type(walked.get("self", {})) is not dict \
            or not all(type(k) is str for k in [*walked.get("kwargs", {}), *walked.get("self", {})]):
        return "a malformed report"
    if numbering and "walked" in answer and not {"args", "kwargs"} <= set(walked):
        return "a malformed report"
    # A recording@4 case's outcome is only read after the walk that numbers it: without one, the
    # answer can only be a refusal or a value the port could not encode (review of #168).
    if numbering and "walked" not in answer and not ("refused" in answer and "err" in answer or "unencodable" in answer):
        return "a malformed report"
    if "earlier" in answer and (type(answer["earlier"]) is not list or not all(type(x) is str for x in answer["earlier"])):
        return "a malformed report"
    try:
        with numbered(numbering):
            for value in (*walked.get("self", {}).values(), *walked.get("args", []), *walked.get("kwargs", {}).values(),
                          answer.get("ok"), *answer.get("args_after", []), *answer.get("kwargs_after", {}).values(),
                          *answer.get("self_after", {}).values()):
                decode_value(value)
    except Exception:  # noqa: BLE001 - anything decode_value refuses
        return "a value that is not a canonical recorded value"
    return None


@dataclass
class KnownDiff:
    line: int
    fn: str
    reason: str
    call: str | None = None  # the call key of one case
    condition: str | None = None
    used: int = 0


def read_known_diffs(path: Path, functions: set[str]) -> list[KnownDiff]:
    """Each line: {"fn", "args", "kwargs", "reason"} for one case, or {"fn", "condition",
    "reason"} for a condition over a function's cases. A malformed line fails `diff`."""
    if not path.is_file():
        return []
    entries = []
    for number, text in enumerate(path.read_text("utf-8").splitlines(), start=1):
        if not text.strip():
            continue
        where = f"{path.name}:{number}"
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise DiffFailed(f"{where}: not JSON: {e}") from None
        if type(data) is not dict:
            raise DiffFailed(f"{where}: each line is a JSON object")
        reason = data.get("reason")
        if type(reason) is not str or not reason.strip():
            raise DiffFailed(f"{where}: every known difference needs a `reason` saying why the user accepted it")
        if type(data.get("fn")) is not str or data["fn"] not in functions:
            raise DiffFailed(f"{where}: `fn` must name a recorded function, got {data.get('fn')!r}")
        if "condition" in data:
            if set(data) != {"fn", "condition", "reason"} or data["condition"] not in CONDITIONS:
                raise DiffFailed(f"{where}: a condition line is {{\"fn\", \"condition\", \"reason\"}} with condition one of {list(CONDITIONS)}")
            entries.append(KnownDiff(number, data["fn"], reason, condition=data["condition"]))
            continue
        if set(data) != {"fn", "args", "kwargs", "reason"} or type(data["args"]) is not list or type(data["kwargs"]) is not dict:
            raise DiffFailed(f"{where}: a case line is {{\"fn\", \"args\", \"kwargs\", \"reason\"}}, values encoded as in cases.jsonl")
        try:
            probe = Case(data["fn"], [decode_value(a) for a in data["args"]], {k: decode_value(v) for k, v in data["kwargs"].items()}, [], {})
        except Exception as e:  # noqa: BLE001 - any malformed value
            raise DiffFailed(f"{where}: {e}") from None
        entries.append(KnownDiff(number, data["fn"], reason, call=_call_key(probe)))
    return entries


def _beyond_i64(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return not INT_MIN <= value <= INT_MAX
    if isinstance(value, dict):
        return any(_beyond_i64(k) or _beyond_i64(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_beyond_i64(v) for v in value)
    if isinstance(value, Obj):  # an instance argument: its fields
        return _beyond_i64(value.state())
    return False


def _accepted_by(entries: list[KnownDiff], case: Case, got: dict) -> KnownDiff | None:
    """The entry accepting this difference. Reaching the original, a value diff cannot read
    and a function missing from the port are never accepted."""
    if got.get("reached_original") or "unencodable" in got or got.get("missing") or "channel" in got:
        return None
    key = _call_key(case)
    for entry in entries:
        if entry.fn != case.fn:
            continue
        if entry.call is not None and entry.call == key:
            return entry
        # int-beyond-i64 accepts only the bridge refusing the int, never another difference.
        if (entry.condition == "int-beyond-i64" and got.get("refused") == "PortCannotTake"
                and "(int-beyond-i64)" in got["err"]["message"] and _beyond_i64([case.args, case.kwargs, case.self_ or {}])):
            return entry
    return None


# ---------------------------------------------------------------------------------------------
# Running the port
# ---------------------------------------------------------------------------------------------


class Port(Original):
    """The port's shim in a child process where the original cannot be reached."""

    def __init__(self, shim: Path, module: str, unit_file: str, port_dir: Path, recording_dir: Path, denied: list[str] | None,
                 timeout: float, load_timeout: float, bench: bool = False):
        super().__init__(str(shim), timeout, load_timeout)
        allowed = [str(port_dir), str(Path(mojo_anything.__file__).resolve().parent), sys.prefix, sys.base_prefix]
        self.args = (str(shim), shim.stem, module, unit_file, allowed, [str(recording_dir)], denied, bench)

    def _entry(self, child) -> tuple:
        return _port_worker.main, (child, *self.args)

    # The port's process is untrusted: its answers are JSON, read as data and checked, never
    # unpickled (that would run the port's code here, outside the sandbox).
    def _write(self, message) -> None:
        self.conn.send_bytes(json.dumps(message).encode())

    def _read(self) -> tuple[str, Any]:
        try:
            raw = self.conn.recv_bytes(MAX_ANSWER)
            data = json.loads(raw)
        except EOFError:
            raise  # the process died: a crash, told apart by `_send`
        except Exception as e:  # noqa: BLE001 - too large, not JSON, nested too deep: never diff's bug
            self._stop()
            return "channel", f"an answer diff cannot read ({type(e).__name__})"
        if self.conn.poll(0):  # more than one answer to one request
            self._stop()
            return "channel", "more than one answer to one call"
        if type(data) is not list or len(data) != 2 or data[0] not in ("ok", "error"):
            self._stop()
            return "channel", "an answer of the wrong shape"
        return data[0], data[1]


def in_port(spec: dict, fn: str) -> bool:
    """Whether bridge bridged `fn`: a function, or `Class.method` of a bridged class."""
    if "." not in fn:
        return fn in spec["functions"]
    cls, _, method = fn.partition(".")
    info = spec.get("classes", {}).get(cls)
    return info is not None and (method == "__init__" or method in info["methods"])


def run_on_port(port: Port, seq: int, fn: str, args: list, kwargs: dict, self_: dict | None = None, numbering: bool = False) -> dict:
    """One call on the port, as `compare` reads it: the answer, or {"timeout"}, {"crash"} or
    {"channel"} when the port's process did something else than answer. `numbering`: a
    recording@4 case, its values numbered whole (docs/hierarchies.md, part 2)."""
    try:
        status, answer = port.request(("call", seq, fn, args, kwargs, self_, *([True] if numbering else [])))
    except RecordFailed as e:
        raise DiffFailed(f"the port cannot be loaded: {e}") from None
    if status == "ok":
        problem = answer_problem(answer, seq, numbering)
        if problem:
            port.close()  # whatever else it wrote must not be read as the next answer
            status, answer = "channel", problem
    if status == "error":
        # The worker failed outside the port's call; the port controls that process, so this is
        # never taken as a pass, and never blamed only on mojo-anything.
        status, answer = "channel", f"an error from its harness: {str(answer).splitlines()[0] if answer else ''}"
        port.close()
    if status == "channel":
        return {"channel": answer}
    return answer if status == "ok" else ({"timeout": True} if status == "timeout" else {"crash": answer})


def run_chain(port: Port, first_seq: int, steps: list, per_call: float, numbering: bool = False) -> list[dict]:
    """A sequence's calls on one port instance, built by its constructor (`_port_worker.chain`):
    an answer per step as `run_on_port` gives one, or one {"channel"}/{"timeout"}/{"crash"}.
    `numbering` (recording@4): each step a case of its own, its steps [fn, args, kwargs, self]."""
    try:
        status, answers = port.request(("chain", first_seq, steps, *([True] if numbering else [])), per_call * max(1, len(steps)))
    except RecordFailed as e:
        raise DiffFailed(f"the port cannot be loaded: {e}") from None
    if status == "ok":
        if type(answers) is not list or not 1 <= len(answers) <= len(steps):
            status, answers = "channel", "an answer of the wrong shape"
        else:
            problem = next((p for i, a in enumerate(answers) if (p := answer_problem(a, first_seq + i, numbering))), None)
            if problem:
                status, answers = "channel", problem
    if status == "error":
        status, answers = "channel", f"an error from its harness: {str(answers).splitlines()[0] if answers else ''}"
    if status != "ok":
        port.close()
        return [{"channel": answers} if status == "channel" else ({"timeout": True} if status == "timeout" else {"crash": answers})]
    return answers


def denied_paths(unit_file: str, fingerprint: dict, recording_dir: Path) -> list[str]:
    """What the port may not read: the original's code (its file, the code files next to it its
    recording fingerprinted, all of a package unit), their cached bytecode, the version-control
    folders above it (.git holds copies), and the recording."""
    unit = Path(unit_file)
    root = unit.parent
    paths = {unit, recording_dir.resolve()}
    if unit.name == "__init__.py":
        paths.add(root)
    for key in fingerprint["files"]:
        if not key.startswith("{") and not key.endswith("/") and key.endswith(_port_worker.CODE_SUFFIXES):
            paths.add((root / key).resolve())
    for path in list(paths):
        if path.suffix == ".py":
            paths.update((path.parent / "__pycache__").glob(path.stem + ".*"))
    paths.update(Path(v) for v in isolate.version_control(str(root)))  # history holds copies
    return sorted(str(p) for p in paths if p.exists())


@dataclass
class Result:
    total: int = 0
    matched: int = 0
    accepted: int = 0
    accepted_fns: set = field(default_factory=set)  # functions with a difference known-diffs accepted
    undefined: int = 0  # recorded crashes of a C original: undefined behavior, counted apart
    differ: int = 0
    groups: dict[tuple, list[dict]] = field(default_factory=lambda: defaultdict(list))
    known: list[KnownDiff] = field(default_factory=list)
    settings: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    known_name: str = KNOWN_DIFFS_FILE
    python_calls: list[str] = field(default_factory=list)
    timeout: float | None = None  # per call, when diff ran with another than the recording's
    run: dict = field(default_factory=dict)  # what this verdict is of: a nonce and hashes
    isolated: bool = True
    notes: list[str] = field(default_factory=list)  # from verify: not loosenings, said on the first line
    c_unit: bool = False  # a C unit's port (#19): no exceptions, so no messages to compare
    build_warnings: list[str] = field(default_factory=list)  # a C unit's port: mojo build's, from this run's build
    # A C unit's port: functions of the unit it exports, never recorded (#155); None: no `nm` to list them.
    exported_unrecorded: list[str] | None = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.differ == 0 and self.matched + self.accepted > 0

    def first_line(self) -> str:
        compared = self.total - self.undefined
        line = f"diff: {self.matched}/{compared} cases match"
        if self.differ:
            line += f"; {self.differ} differ in {len(self.groups)} group{'s' if len(self.groups) != 1 else ''}"
        loosened = []
        if self.accepted:
            loosened.append(f"{self.accepted} known difference{'s' if self.accepted != 1 else ''} accepted")
        if self.settings.get("float_tolerance") is not None:
            loosened.append(f"float tolerance {self.settings['float_tolerance']} (relative, set when recording)")
        if not self.settings.get("compare_messages") and not self.c_unit:
            loosened.append("exception messages not compared")
        if self.timeout is not None:
            loosened.append(f"per-call timeout {self.timeout}s instead of the recording's")
        if not self.isolated:
            loosened.append("the port was not isolated from the original (--no-isolation)")
        if self.python_calls:
            loosened.append(f"the port reaches Python or native code directly in {len(self.python_calls)} place{'s' if len(self.python_calls) != 1 else ''}")
        if loosened:
            line += " (" + "; ".join(loosened) + ")"
        if self.undefined:
            line += f"; {self.undefined} recorded crashes of the original not counted"
        if self.notes:
            line += "; " + "; ".join(self.notes)
        return line

    def to_json(self) -> dict:
        return {
            "verdict": "pass" if self.passed else "fail",
            "total": self.total,
            "matched": self.matched,
            "accepted": self.accepted,
            "differ": self.differ,
            "undefined": self.undefined,
            "settings": self.settings,
            "timeout": self.timeout,
            "isolated": self.isolated,
            "python_calls": self.python_calls,
            "run": self.run,
            "groups": [
                {"fn": fn, "channel": channel, "count": len(items), "examples": [i for i in items if not i.get("repeat")][:EXAMPLES_PER_GROUP]}
                for (fn, channel), items in _ranked(self.groups)
            ],
            "known_diffs": [{"line": k.line, "fn": k.fn, "reason": k.reason, "used": k.used} for k in self.known],
            "warnings": self.warnings,
        }

    def text(self) -> str:
        lines = [self.first_line()]
        for (fn, channel), items in _ranked(self.groups):
            lines.append(f"\n{fn}: {channel}: {len(items)} case{'s' if len(items) != 1 else ''}")
            for item in [i for i in items if not i.get("repeat")][:EXAMPLES_PER_GROUP]:
                lines.append(f"  {item['call']}")
                lines.append(f"    {item['where'] + ': ' if item['where'] else ''}{item['how']}" if item["how"] or item["where"] else "")
        for k in self.known:
            if k.used:
                lines.append(f"accepted {k.used} × {k.fn} ({self.known_name}:{k.line}): {k.reason}")
        lines.extend(f"warning: {w}" for w in self.warnings)
        return "\n".join(line for line in lines if line != "")


def _ranked(groups: dict) -> list:
    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))


def _shown(value: Any) -> str:
    """A value for a reader: an instance as `Class(field=...)`."""
    if isinstance(value, Obj):
        return f"{value.qualname.rpartition('.')[2]}({', '.join(f'{k}={_shown(v)}' for k, v in value.fields)})"
    if isinstance(value, list):
        return "[" + ", ".join(map(_shown, value)) + "]"
    if isinstance(value, tuple):
        return "(" + ", ".join(map(_shown, value)) + ("," if len(value) == 1 else "") + ")"
    return repr(value)


def _call_text(case: Case) -> str:
    args = [_shown(a) for a in case.args] + [f"{k}={_shown(v)}" for k, v in case.kwargs.items()]
    text = f"{case.fn}({', '.join(args)})"
    if case.self_ is not None:  # on an instance: its state, as the class's fields
        cls, _, method = case.fn.partition(".")
        text = f"{cls}({', '.join(f'{k}={_shown(v)}' for k, v in case.self_.items())}).{method}({', '.join(args)})"
    return text if len(text) <= 120 else text[:117] + "..."


def preflight(recording_dir: Path, port_dir: Path, target: str, *, isolation: bool, load_timeout: float, c_unit: bool = False,
              graphs_built: bool = False):
    """The checks before any case runs, shared with `fuzz`: isolation is available, the recording
    verifies against the original, and the port folder is what bridge built, of the same unit.
    Returns (verified, bridge.json's spec, the shim's path); for a C unit's recording (only when
    the caller takes one, `c_unit`), (verified, None, None): its port is built by the caller.
    `graphs_built`: the caller compares a recording@4 (docs/hierarchies.md, part 2); refused
    otherwise."""
    if isolation and not isolate.available():
        raise DiffFailed("OS isolation of the port from the original (Linux Landlock) is not available here. "
                         "--no-isolation runs it with only the in-process guard, which a port can work around; the verdict then says so")
    recording_dir, port_dir = Path(recording_dir), Path(port_dir)
    try:
        verified = verify(recording_dir, target, load_timeout=load_timeout)
    except Stale as e:
        hint = ""
        if list(recording_dir.glob("*.bak")):
            hint = " (an interrupted `fuzz --append` left its .bak files there: run fuzz on it again, which finishes or undoes the append)"
        raise DiffFailed(f"the recording cannot be trusted: {e}{hint}") from None
    if Path(verified.file).parent.is_relative_to(port_dir.resolve()):
        raise DiffFailed(f"{verified.file} is inside the port folder {port_dir}: the port could read it; keep the port in its own folder")
    if recording_dir.resolve().is_relative_to(port_dir.resolve()):
        raise DiffFailed(f"the recording {recording_dir} is inside the port folder {port_dir}: keep them apart (bridge build hashes the port folder, and the port must not read the recording)")
    if verified.recording.unit.get("language") == "c":
        if not c_unit:
            raise DiffFailed("the recording is of a C unit, which this command does not take")
        return verified, None, None
    if _schema(verified.recording.unit) == SCHEMA_GRAPHS and not graphs_built:  # until step 5d (docs/hierarchies.md, part 2)
        raise DiffFailed(f"the recording holds classes whose fields hold instances (recording@4): {graphs.NOT_BUILT}")
    why = bridge.check(port_dir, target, load_timeout=load_timeout)
    if why:
        raise DiffFailed(f"the port folder cannot be trusted: {why}")
    spec = json.loads((port_dir / bridge.BRIDGE_FILE).read_text("utf-8"))
    if spec["module"] != verified.module:
        raise DiffFailed(f"{port_dir} is a port of {spec['module']}, the recording is of {verified.module}")
    shim = port_dir / f"{bridge.shim_name(spec['module'])}.py"
    return verified, spec, shim


def diff(
    recording_dir: Path,
    port_dir: Path,
    target: str,
    *,
    known_diffs: Path | None = None,
    timeout: float | None = None,
    load_timeout: float = DEFAULT_LOAD_TIMEOUT,
    isolation: bool = True,
    nonce: str | None = None,
) -> Result:
    """Compare the port with the recording. Raises `DiffFailed` when the comparison cannot be
    trusted; returns the result otherwise (`passed` says whether every case matched).

    `isolation=False` runs the port without OS isolation from the original (only the in-process
    guard), and says so on the first line. `nonce` is echoed in the result, so a caller can tell
    the result of its own run from any other."""
    # recording@4: diff compares it once bridge builds such ports; fuzz, gate and bench do not yet (step 5d).
    verified, spec, shim = preflight(recording_dir, port_dir, target, isolation=isolation, load_timeout=load_timeout, c_unit=True,
                                     graphs_built=bridge.GRAPH_BINDINGS)
    recording_dir, port_dir = Path(recording_dir), Path(port_dir)
    if spec is None:  # a C unit (#19): its port.mojo built as a shared library
        from mojo_anything import c_port

        return c_port.diff_c(verified, recording_dir, port_dir, known_diffs=known_diffs, timeout=timeout, load_timeout=load_timeout,
                             isolation=isolation, nonce=nonce)
    rec = verified.recording
    notes = list(verified.notes)
    numbering = _schema(rec.unit) == SCHEMA_GRAPHS

    known_path = known_diffs if known_diffs is not None else recording_dir / KNOWN_DIFFS_FILE
    if known_diffs is not None and not known_diffs.is_file():
        raise DiffFailed(f"{known_diffs} does not exist")
    build_info = json.loads((port_dir / bridge.BUILD_FILE).read_text("utf-8"))
    sidecar = json.loads((recording_dir / SIDECAR_FILE).read_text("utf-8"))
    recorded_timeout = float(rec.unit.get("timeout", DEFAULT_TIMEOUT))
    result = Result(total=len(rec.cases), settings=dict(rec.settings), known_name=known_path.name,
                    python_calls=list(build_info.get("python_calls") or []),
                    timeout=timeout if timeout is not None and timeout != recorded_timeout else None,
                    isolated=isolation, notes=notes,
                    run={"nonce": nonce if nonce is not None else uuid.uuid4().hex, "cases_sha256": sidecar["cases"]["sha256"], "appended_sha256": sidecar["appended"]["sha256"],
                         "extension_sha256": build_info["extension_sha256"]})
    result.known = read_known_diffs(known_path, {c.fn for c in rec.cases})
    per_call = timeout if timeout is not None else recorded_timeout

    denied = denied_paths(verified.file, rec.fingerprint, recording_dir) if isolation else None
    port = Port(shim, verified.module, verified.file, port_dir, recording_dir, denied, per_call, load_timeout)
    answered: set[int] = set()
    try:
        for seq, case in enumerate(rec.cases):
            expected = json.loads(case_line(case))
            if case.crash is not None:
                result.undefined += 1
                answered.add(seq)
                continue
            if not in_port(spec, case.fn):
                got = {"missing": True}
                owner = case.fn.partition(".")[0] if "." in case.fn else case.fn
                found = (f"not in the port: {spec['skipped'].get(owner, 'bridge new did not include it')}", "", "")
            else:
                got = run_on_port(port, seq, case.fn, expected["args"], expected["kwargs"], expected.get("self"), numbering)
                found = compare(expected, got, compare_messages=rec.settings["compare_messages"], tolerance=rec.settings["float_tolerance"])
            answered.add(seq)
            if found is None:
                result.matched += 1
                continue
            entry = _accepted_by(result.known, case, got)
            if entry is not None:
                entry.used += 1
                result.accepted += 1
                result.accepted_fns.add(case.fn)
                continue
            channel, where, how = found
            result.differ += 1
            group = result.groups[(case.fn, channel)]
            if any(item["call"] == _call_text(case) for item in group):
                group.append({"call": _call_text(case), "repeat": True})
                continue
            group.append({"call": _call_text(case), "args": expected["args"], "kwargs": expected["kwargs"], "where": where, "how": how})
    finally:
        port.close()

    # Every case was compared exactly once, and the totals add up (rust-anything's port that
    # exited early re-read an old green result).
    if len(answered) != len(rec.cases) or result.matched + result.accepted + result.differ + result.undefined != len(rec.cases):
        raise DiffFailed(f"compared {len(answered)} of {len(rec.cases)} cases; the verdict does not add up")
    if result.matched + result.accepted + result.differ == 0:
        raise DiffFailed("no case could be compared: every recorded case is a crash of the original")
    compared = result.total - result.undefined
    if result.accepted > KNOWN_DIFFS_CAP * compared:
        raise DiffFailed(f"known differences cover {result.accepted} of {compared} cases, above the cap of {KNOWN_DIFFS_CAP:.0%}: "
                         "the port does not do what the original does; fix it rather than accepting more")
    if result.python_calls:
        result.warnings.append(f"the port reaches Python or native code directly, listed in {bridge.BUILD_FILE}: " + "; ".join(result.python_calls) +
                               ". gate refuses calls that are not declared")
    for k in result.known:
        if not k.used:
            result.warnings.append(f"{known_path.name}:{k.line} ({k.fn}) accepts nothing now: remove it")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=command("diff"), description=__doc__.split("\n\n")[0])
    parser.add_argument("recording", type=Path, help="the recording's folder (cases.jsonl, recording.json)")
    parser.add_argument("port", type=Path, help="the built port folder (bridge build)")
    parser.add_argument("--target", required=True, help="the original: the .py file or module the recording was made from")
    parser.add_argument("--known-diffs", type=Path, help=f"accepted differences (default: {KNOWN_DIFFS_FILE} in the recording's folder)")
    parser.add_argument("--timeout", type=float, help="seconds per call (default: the recording's)")
    parser.add_argument("--load-timeout", type=float, default=DEFAULT_LOAD_TIMEOUT)
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    parser.add_argument("--nonce", help="echoed in the JSON result's run.nonce, so the caller can tell its own run's result (default: a random one)")
    parser.add_argument("--no-isolation", action="store_true", help="run without OS isolation from the original (no Landlock here); printed on the first line")
    parser.add_argument("--out", type=Path, help="also write the JSON result to this file (removed first, written only when diff finishes)")
    args = parser.parse_args(argv)
    if args.out is not None:
        args.out.unlink(missing_ok=True)
    try:
        result = diff(args.recording, args.port, args.target, known_diffs=args.known_diffs, timeout=args.timeout, load_timeout=args.load_timeout,
                      isolation=not args.no_isolation, nonce=args.nonce)
    except Exception as e:  # noqa: BLE001 - no verdict: never exit as if cases differed
        message = str(e) if isinstance(e, DiffFailed) else f"a bug in mojo-anything: {type(e).__name__}: {e}"
        if args.json:
            print(json.dumps({"verdict": "error", "error": message}))
        else:
            print(f"diff failed: {message}", file=sys.stderr)
        return 2
    data = result.to_json()
    if args.out is not None:
        _atomic_write(args.out, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    print(json.dumps(data, indent=2, ensure_ascii=False) if args.json else result.text())
    return 0 if result.passed else 1


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    # The module's own main: c_port raises mojo_anything.diff.DiffFailed, not __main__'s.
    from mojo_anything.diff import main as _main

    sys.exit(_main())
