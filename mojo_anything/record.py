"""`record`: run the original on generated edge cases and given inputs, and save what it did.

    python -m mojo_anything.record <unit.py or module> --out <dir> [options]

Recording runs the original's real code: work on a copy, and point anything with side effects
at test resources.
"""

from __future__ import annotations

from mojo_anything import command

import argparse
import contextlib
import getpass
import hashlib
import json
import multiprocessing
import os
import random
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mojo_anything import _capture_env, _worker
from mojo_anything.cases import Case, Recording, RecordingError, write_recording
from mojo_anything.lock import unit_lock

DEFAULT_CASES = 200
DEFAULT_SEED = 0
DEFAULT_TIMEOUT = 5.0
DEFAULT_LOAD_TIMEOUT = 60.0
DEFAULT_TEST_CALLS = 500
DEFAULT_TESTS_TIMEOUT = 600.0
MAX_TOLERANCE_WITHOUT_FLAG = 1e-6
# The worker's reasons for dropping a call whose result or argument the schema cannot hold.
_CANNOT_HOLD = ("returned a value record cannot hold", "left an argument record cannot hold")
SECRET_NAME = re.compile(r"SECRET|TOKEN|PASSW|API_?KEY|PRIVATE|CREDENTIAL", re.IGNORECASE)


class RecordFailed(Exception):
    """`record` refuses to write a recording; the message says why and what to do."""


@dataclass
class Report:
    cases: int = 0
    per_fn: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    skipped: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    tests: dict | None = None  # what --from-tests saw, kept and could not keep

    def text(self) -> str:
        lines = [f"Recorded {self.cases} cases."]
        if self.tests is not None:
            t = self.tests
            lines.append(f"From tests: {sum(t['seen'].values())} calls seen, {sum(t['distinct'].values())} distinct, {t['kept']} recorded.")
            lines.extend(f"  not recorded: {n} calls with {why}" for why, n in t["skipped"].items())
            if t["left_out"]:
                lines.append(f"  not recorded: {t['left_out']} calls to functions left out")
        for fn, counts in sorted(self.per_fn.items()):
            parts = ", ".join(f"{counts[k]} {k}" for k in ("ok", "err", "timeout", "crash") if counts[k])
            lines.append(f"  {fn}: {parts}")
        for fn, reason in sorted(self.skipped.items()):
            lines.append(f"  left out {fn}: {reason}")
        lines.extend(f"warning: {w}" for w in self.warnings)
        return "\n".join(lines)


class Original:
    """The original, running in a child process with a deadline per call.

    Each process imports the unit under its own deadline (`load_timeout`) before any call, so a
    slow import never eats into a call's time; a call that times out or crashes is recorded as
    such and the next call gets a fresh process.
    """

    def __init__(self, target: str, timeout: float, load_timeout: float):
        self.target, self.timeout, self.load_timeout = target, timeout, load_timeout
        self.ctx = multiprocessing.get_context("spawn")
        self.proc = self.conn = None

    def _entry(self, child) -> tuple:
        """The child's main function and its arguments."""
        return _worker.main, (child, self.target)

    def _start(self):
        parent, child = self.ctx.Pipe()
        main, args = self._entry(child)
        self.proc = self.ctx.Process(target=main, args=args, daemon=True)
        self.proc.start()
        child.close()
        self.conn = parent
        status, answer = self._send(("load",), self.load_timeout)
        if status != "ok":
            detail = f"took longer than {self.load_timeout}s" if status == "timeout" else answer
            raise RecordFailed(f"could not import {self.target}: {detail}")

    def _stop(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.join()
        if self.conn is not None:
            self.conn.close()
        self.proc = self.conn = None

    def _send(self, message, timeout: float) -> tuple[str, Any]:
        self._write(message)
        if not self.conn.poll(timeout):
            self._stop()
            return "timeout", None
        try:
            return self._read()
        except EOFError:
            return self._died()

    def _write(self, message) -> None:
        self.conn.send(message)

    def _read(self) -> tuple[str, Any]:
        """The child's answer. The original's own process is trusted: it runs the user's code."""
        return self.conn.recv()

    def _died(self) -> tuple[str, Any]:
        self.proc.join()
        code = self.proc.exitcode
        self._stop()
        if code is not None and code < 0:
            return "crash", signal.Signals(-code).name
        return "crash", f"exit {code}"

    def request(self, message, timeout: float | None = None) -> tuple[str, Any]:
        """Send one request. Returns ("ok", answer), ("error", message) when the recorder itself
        failed, ("timeout", None) or ("crash", signal or exit code)."""
        if self.proc is None:
            self._start()
        return self._send(message, self.timeout if timeout is None else timeout)

    def close(self):
        self._stop()


def _read_inputs(path: Path) -> list[dict]:
    calls = []
    for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as e:
            raise RecordFailed(f"{path}:{number}: not JSON: {e}") from None
        shape = '{"fn": name, "args": [...], "kwargs": {...}}'
        if type(data) is dict and set(data) == {"seq"}:  # calls on an instance of a class (docs/classes.md)
            seq = data["seq"]
            if not (type(seq) is dict and set(seq) == {"cls", "init", "steps"} and type(seq["cls"]) is str
                    and type(seq["init"]) is list and len(seq["init"]) == 2 and type(seq["init"][0]) is list and type(seq["init"][1]) is dict
                    and type(seq["steps"]) is list
                    and all(type(st) is list and len(st) == 3 and type(st[0]) is str and type(st[1]) is list and type(st[2]) is dict
                            for st in seq["steps"])):
                raise RecordFailed(f'{path}:{number}: a sequence is {{"seq": {{"cls": name, "init": [args, kwargs], "steps": [[method, args, kwargs], ...]}}}}')
            calls.append({"seq": seq})
            continue
        if type(data) is not dict or set(data) - {"fn", "args", "kwargs"}:
            raise RecordFailed(f"{path}:{number}: each line is {shape}, with no other keys")
        if type(data.get("fn")) is not str or type(data.get("args", [])) is not list or type(data.get("kwargs", {})) is not dict:
            raise RecordFailed(f"{path}:{number}: each line is {shape}")
        calls.append({"fn": data["fn"], "args": data.get("args", []), "kwargs": data.get("kwargs", {})})
    return calls


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name on this machine
        return ""


def _secrets() -> list[str]:
    return [v for k, v in os.environ.items() if SECRET_NAME.search(k) and len(v) >= 8]


def _strings(value: Any):
    """Every str and bytes inside a decoded value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (bytes, bytearray)):
        yield bytes(value).decode("utf-8", "replace")
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for v in value:
            yield from _strings(v)


def _case_strings(case: Case):
    yield case.fn
    yield case.stdout
    for part in (case.args, case.kwargs, case.args_after, case.kwargs_after, case.ok, case.err):
        yield from _strings(part)


def _comparable(line: dict, compare_messages: bool) -> str:
    """What two runs of the same call must agree on: what `diff` will compare."""
    key = {k: v for k, v in line.items() if k not in ("src", "_opened", "_absent")}
    if "err" in key and not compare_messages:
        key["err"] = {"type": key["err"]["type"]}
    return json.dumps(key, sort_keys=True)


def _run_pass(original: Original, calls: list[dict], order: list[int]) -> dict[int, list[dict]]:
    """Run the calls in the given order (an index may repeat); return the case lines per index."""
    lines: dict[int, list[dict]] = defaultdict(list)
    for index in order:
        lines[index].append(_run_one(original, calls[index]))
    return lines


def _run_one(original: Original, call: dict) -> dict:
    status, answer = original.request(("call", call["fn"], call["args"], call["kwargs"]))
    # A call that did not finish leaves no arguments to read back: `args_after` repeats the
    # input and `diff` does not compare it for timeouts and crashes.
    base = {"fn": call["fn"], "args": call["args"], "kwargs": call["kwargs"], "stdout": "",
            "args_after": call["args"], "kwargs_after": call["kwargs"]}
    if status == "timeout":
        return {**base, "timeout": True}
    if status == "crash":
        return {**base, "crash": answer}
    if status == "error":
        raise RecordFailed(f"the recorder failed on {call['fn']}; this is a bug in mojo-anything, not behavior of the original:\n{answer}")
    return answer


def _capture_from_tests(target: str, pytest_args: list[str], limit: int, seed: int, timeout: float, functions: list[str] | None = None) -> tuple[dict, list[str]]:
    """Run the original's tests with the capture plugin; return what it captured and warnings."""
    with tempfile.TemporaryDirectory(prefix="mojo-anything-capture-") as scratch:
        out = Path(scratch) / "captured.json"
        package_root = str(Path(__file__).resolve().parent.parent)
        env = {
            **os.environ,
            _capture_env.ENV_TARGET: str(Path(target).resolve()) if Path(target).suffix == ".py" else target,
            _capture_env.ENV_OUT: str(out),
            _capture_env.ENV_LIMIT: str(limit),
            _capture_env.ENV_SEED: str(seed),
            _capture_env.ENV_ONLY: ",".join(functions or []),
            "PYTHONPATH": os.pathsep.join(filter(None, [package_root, os.environ.get("PYTHONPATH")])),
            "PYTHONDONTWRITEBYTECODE": "1",  # leave the original's folders as they were
            "PYTHONHASHSEED": "0",  # set iteration order in the tests, so the same seed gives the same sample
        }
        # One process: with pytest-xdist, workers would each see part of the calls.
        command = [sys.executable, "-m", "pytest", "-p", "mojo_anything._capture", "-p", "no:cacheprovider", "-p", "no:xdist", "-q", *pytest_args]
        # Its own process group, so a timeout also stops whatever the tests started.
        proc = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True)
        try:
            output, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise RecordFailed(f"the tests ran longer than {timeout}s (--tests-timeout), or a process they started kept their output open") from None
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)  # anything the tests left running
        run = subprocess.CompletedProcess(command, proc.returncode, output, "")
        tail = "\n".join(output.strip().splitlines()[-15:])
        # pytest exit codes: 0 passed, 1 some tests failed, 5 no tests collected, others: the run broke.
        if run.returncode not in (0, 1):
            what = "collected no tests" if run.returncode == 5 else f"could not run (pytest exit {run.returncode})"
            raise RecordFailed(f"the tests {what}: {' '.join(pytest_args)}\n{tail}")
        if not out.is_file():
            raise RecordFailed(f"the capture plugin wrote nothing; the test run said:\n{tail}")
        captured = json.loads(out.read_text("utf-8"))
    if captured["error"]:
        raise RecordFailed(captured["error"])
    warnings = []
    if run.returncode == 1:
        warnings.append(f"some of the original's tests fail; their calls are recorded with what the original does now:\n{tail}")
    if not captured["seen"]:
        asked = f"the functions asked for ({', '.join(functions)})" if functions else "a public function"
        raise RecordFailed(f"the tests never called {asked} of {target}: {' '.join(pytest_args)}")
    return captured, warnings


def _portable_arg(arg: str) -> str:
    """A pytest argument as stored in the sidecar: a path relative to the working directory, or
    only its name when it is elsewhere; never a path that names the machine."""
    path = Path(arg.split("::")[0])
    if not path.exists():
        return arg
    resolved, cwd = path.resolve(), Path.cwd().resolve()
    rest = arg[len(arg.split("::")[0]):]
    return (str(resolved.relative_to(cwd)) if resolved.is_relative_to(cwd) else "{elsewhere}/" + resolved.name) + rest


def _require_named(functions: list[str] | None, skipped: dict[str, str]) -> None:
    lost = {fn: skipped[fn] for fn in functions or [] if fn in skipped}
    if lost:
        raise RecordFailed("cannot record the functions asked for: " + "; ".join(f"{fn} {why}" for fn, why in lost.items()))


def _fingerprint_of(original: Original) -> dict:
    status, answer = original.request(("fingerprint",), original.load_timeout)
    if status != "ok":
        raise RecordFailed(f"could not fingerprint {original.target}: {status}: {answer}")
    return answer


def _sequence_problem(seq: dict, classes: set[str]) -> str | None:
    """Why a sequence from --inputs cannot be run: it must reach every state by calls. An instance
    argument is a constructor call (`{"$new": [Class, args, kwargs]}`) of a class being recorded,
    never a state (`$obj`) or `$self`; a fourth element names it, and `{"$new": name}` later in the
    same call gives that instance again (a graph class's, docs/hierarchies.md). It stands for an
    argument, or an item of a list or a tuple: not inside another value (a dict, a set)."""
    def walk(value, placed=True):
        if isinstance(value, dict):
            if "$obj" in value or "$self" in value or "$ref" in value:
                return "an instance is given as a state ($obj, $ref, $self): give it as a constructor call, {\"$new\": [Class, args, kwargs]}"
            if "$new" in value:
                new = value["$new"]
                if not placed:
                    return "an instance ($new) is given inside a dict, a set or another value: give it as an argument, or in a list or a tuple"
                if type(new) is str:
                    return None  # an instance named earlier in the call: the run refuses a name it does not know
                if not (type(new) is list and len(new) in (3, 4) and type(new[0]) is str and type(new[1]) is list and type(new[2]) is dict
                        and (len(new) == 3 or type(new[3]) is str)):
                    return '$new is [Class, args, kwargs], with a name as a fourth element to give it again as {"$new": name}'
                if new[0] not in classes:
                    return f"$new names {new[0]!r}, which is not a class being recorded"
                return walk(new[1]) or walk(new[2])
            inside = placed and all(k == "$tuple" or not k.startswith("$") for k in value)  # kwargs, or a tuple's items
            return next((p for p in (walk(v, inside) for v in value.values()) if p), None)
        if isinstance(value, list):
            return next((p for p in (walk(v, placed) for v in value) if p), None)
        return None
    return walk([seq["init"], [step[1:] for step in seq["steps"]]])


def call_original(original: Original, fn: str, args: list, kwargs: dict, self_: dict | None, registered: set,
                  numbered: bool | None = None) -> tuple[str, Any]:
    """One recorded call again on the original: a function, a constructor, or a method on an
    instance rebuilt from its recorded state (docs/classes.md). (status, line); a line record
    could not hold is `{"dropped": ...}`, as for functions. `registered`: the classes this
    process knows already, updated. `numbered`: whether the encodings are numbered, and the line
    is to be (recording@4); not when None."""
    if "." not in fn:
        return original.request(("call", fn, args, kwargs))
    cls, _, method = fn.partition(".")
    # The called class, and every class whose instances the call is given (by its qualified name),
    # in its arguments or in the state it runs on (a graph class's nodes, docs/hierarchies.md).
    wanted = {cls} | {q.rpartition(".")[2] for q in re.findall(r'"\$obj": \["([^"]+)"', json.dumps([args, kwargs, self_]))}
    if wanted - registered:
        original.request(("register_classes", sorted(wanted - registered)))
        registered |= wanted
    if method == "__init__":
        seq = {"cls": cls, "init": [args, kwargs], "steps": []} | ({} if numbered is None else {"numbered": numbered})
        status, answer = original.request(("run_seq", seq))
        key = "lines"
    else:
        status, answer = original.request(("rerun_step", cls, method, self_, args, kwargs, *([] if numbered is None else [numbered])))
        key = "line"
    if status != "ok":
        return status, answer
    if key not in answer:
        return "ok", {"dropped": answer.get("refused", "not recordable"), **({"shares": True} if answer.get("shares") else {})}
    line = answer["lines"][0] if key == "lines" else answer["line"]
    return "ok", {k: v for k, v in line.items() if not k.startswith("_") or k in ("_opened", "_absent")}


def _record_classes(planned: dict, first: Original, second: Original, target: str, load_timeout: float, timeout: float,
                    seed: int, compare_messages: bool, report: Report) -> tuple[list[Case], dict, list[str]]:
    """Record each class (docs/classes.md): its sequences run twice, in two processes and opposite
    orders (the second makes each sequence twice), and each method call again, in a third
    process, on an instance rebuilt from its recorded state. A class is kept when every run
    agrees, every state keeps the rules on fields, and the same call on the same state always has
    the same outcome. Returns the cases, `unit.classes` and the files the calls opened."""
    from mojo_anything.cases import _call_key, _outcome_key

    kept: dict[str, list[Case]] = {}
    unit: dict[str, dict] = {}
    nodes: dict[str, list[str]] = {}  # each class's fields holding instances
    opened: list[str] = []
    names = list(planned)
    # Numbered (recording@4) when an instance of a graph class is in any planned call: the whole
    # file is, so its lines decode alike; otherwise as before, whatever else the source holds.
    numbered = any(p.get("numbered") for p in planned.values())
    rerunner = Original(target, timeout, load_timeout)
    try:
        for original in (first, second, rerunner):
            original.request(("register_classes", names), load_timeout)
        seen_fields: dict[str, list] = {}  # from every run: a class built only as another's argument
        seen_qualnames: dict[str, str] = {}
        deferred = []
        for name in names:
            sequences = planned[name]["sequences"]
            if not sequences:  # --cases 0, and no sequence on it in --inputs
                deferred.append(name)
                continue
            order = list(range(len(sequences)))
            random.Random(seed).shuffle(order)
            runs: dict[int, list] = {}
            refused = None
            for original, indexes in ((first, list(range(len(sequences)))), (second, [i for i in order for _ in (0, 1)])):
                for i in indexes:
                    calls = 1 + len(sequences[i]["steps"])  # --timeout is per call
                    status, answer = original.request(("run_seq", {**sequences[i], "numbered": numbered}), timeout * calls)
                    if status != "ok":
                        refused = (f"a sequence of {calls} calls did not finish within {timeout}s per call: raise --timeout"
                                   if status == "timeout" else f"could not be run: {status}: {answer}")
                    elif "refused" in answer:
                        refused = answer["refused"]
                    if refused:
                        break
                    runs.setdefault(i, []).append(answer)
                if refused:
                    break
            if not refused and any(len({json.dumps([_comparable(line, compare_messages) for line in a["lines"]]) for a in runs[i]}) > 1 for i in runs):
                refused = ("gives different results when the same calls run again or after other calls: "
                           "it reads the clock, random, the environment or state outside its fields")
            for answers in runs.values():
                for a in answers:
                    for other, names_ in a["fields"].items():
                        seen_fields.setdefault(other, names_)
                    seen_qualnames.update(a["qualnames"])
            if not refused:
                refused = _rerun_rebuilt(rerunner, name, runs, compare_messages, timeout, numbered)
            if refused:
                report.skipped[name] = refused
                continue
            fields = next((a["fields"][name] for answers in runs.values() for a in answers if name in a["fields"]), None)
            if fields is None and planned[name].get("abstract"):  # Python refuses to build it: no instance, no fields
                fields = []
            if fields is None:
                report.skipped[name] = "no generated call built an instance: every constructor call raised"
                continue
            mine, seen = [], {}
            try:
                for i in sorted(runs):
                    for line in runs[i][0]["lines"]:
                        opened += line.get("_opened", []) + ["?" + n for n in line.get("_absent", [])]
                        data = {k: v for k, v in line.items() if not k.startswith("_")} | {"src": sequences[i].get("src", "generated")}
                        case = Case.from_json(data, numbered=numbered)
                        key, outcome = _call_key(case), _outcome_key(data, compare_messages)
                        if seen.setdefault(key, outcome) != outcome:
                            raise RecordingError(f"{case.fn} gives two outcomes for the same call on the same state: "
                                                 "its behavior depends on state the fields do not hold")
                        mine.append(case)
            except RecordingError as e:
                report.skipped[name] = str(e)
                continue
            kept[name] = mine
            qualname = next((a["qualnames"][name] for answers in runs.values() for a in answers if name in a["qualnames"]), None)
            unit[name] = {"qualname": qualname or seen_qualnames.get(name) or f"{Path(target).stem}.{name}", "fields": fields}
            nodes[name] = _nodes(planned[name], fields)
        for name in deferred:  # its instances only as arguments of another class's calls
            if name in seen_fields:
                kept[name], unit[name] = [], {"qualname": seen_qualnames[name], "fields": seen_fields[name]}
                nodes[name] = _nodes(planned[name], seen_fields[name])
            else:
                report.skipped[name] = "no calls on it: give a sequence on it in --inputs, or record with --cases above 0"
    finally:
        rerunner.close()
    # A hierarchy is recorded whole (docs/hierarchies.md): each class names its base, and one
    # class left out leaves its hierarchy out.
    bases = {name: planned[name]["base"] for name in planned if "base" in planned[name]}

    def root(name: str) -> str:
        while bases.get(name) is not None:
            name = bases[name]
        return name

    # A class whose cases hold instances of a class left out cannot be recorded either; each
    # rule can leave out a class the other then follows, so both run until nothing changes.
    changed = True
    while changed:
        changed = False
        qualnames = {info["qualname"] for info in unit.values()}
        for name in list(kept):
            if any(_holds_other(case, qualnames) for case in kept[name]):
                report.skipped[name] = "its calls take or return instances of a class that could not be recorded"
                del kept[name], unit[name]
                changed = True
        for name in list(kept):
            if name in bases:
                out = [c for c in bases if root(c) == root(name) and c not in kept]
                # Name the class that caused it, not one that followed it.
                gone = next((c for c in out if not report.skipped.get(c, "").startswith("refused with its hierarchy")), out[0] if out else None)
                if gone is not None:
                    report.skipped[name] = f"refused with its hierarchy: {gone} " + report.skipped.get(gone, "was not recorded")
                    del kept[name], unit[name]
                    changed = True
    graphs = numbered or any(nodes.get(name) for name in unit)  # recording@4: every class says its base and its nodes
    if graphs or any(name in bases for name in unit):
        for name, info in unit.items():
            info["base"] = bases.get(name)
    if graphs:
        for name, info in unit.items():
            info["nodes"] = nodes.get(name, [])
    return [c for cases in kept.values() for c in cases], unit, opened


def _rerun_rebuilt(rerunner: Original, name: str, runs: dict, compare_messages: bool, timeout: float, numbered: bool) -> str | None:
    for i in sorted(runs):
        for line in runs[i][0]["lines"]:
            if "self" not in line:
                continue  # a constructor: nothing to rebuild
            method = line["fn"].partition(".")[2]
            status, answer = rerunner.request(("rerun_step", name, method, line["self"], line["args"], line["kwargs"], numbered), timeout)
            if status != "ok":
                return f"{line['fn']} could not be run again on a rebuilt instance: {status}: {answer}"
            if "refused" in answer:
                return answer["refused"]
            again = {k: v for k, v in answer["line"].items() if not k.startswith("_")}
            if _comparable(again, compare_messages) != _comparable({k: v for k, v in line.items() if not k.startswith("_")}, compare_messages):
                return (f"{line['fn']} does something else on an instance rebuilt from its fields: "
                        "its behavior depends on state the fields do not hold")
    return None


def _nodes(planned: dict, fields: list[str]) -> list[str]:
    """`nodes` of a class in `unit.classes`: its fields holding instances, in field order
    (recording@4, docs/hierarchies.md)."""
    return [f for f in fields if f in planned.get("nodes", ())]


def _holds_other(case: Case, qualnames: set[str]) -> bool:
    from mojo_anything.cases import Obj

    def walk(v):
        if isinstance(v, Obj):
            return v.qualname not in qualnames or any(walk(x) for _, x in v.fields)
        if isinstance(v, (list, tuple, set, frozenset)):
            return any(walk(x) for x in v)
        if isinstance(v, dict):
            return any(walk(k) or walk(x) for k, x in v.items())
        return False
    return any(walk(v) for v in [*case.args, *case.kwargs.values(), *case.args_after, *case.kwargs_after.values(), case.ok])


def record(
    target: str,
    out: Path,
    *,
    functions: list[str] | None = None,
    inputs: Path | None = None,
    count: int = DEFAULT_CASES,
    seed: int = DEFAULT_SEED,
    timeout: float = DEFAULT_TIMEOUT,
    load_timeout: float = DEFAULT_LOAD_TIMEOUT,
    compare_messages: bool = False,
    float_tolerance: float | None = None,
    allow_large_tolerance: bool = False,
    require_named: bool = True,
    from_tests: list[str] | None = None,
    test_calls: int = DEFAULT_TEST_CALLS,
    tests_timeout: float = DEFAULT_TESTS_TIMEOUT,
) -> Report:
    """Record the unit into `out`. Raises `RecordFailed` instead of writing a partial recording.

    Every call runs twice, in two fresh processes, in opposite orders. A function whose results
    differ between the runs depends on the clock, random, the environment or state left by
    earlier calls; it is left out with that reason. A function named in `functions` that is left
    out makes the recording fail, unless `require_named` is false.

    `from_tests` are pytest arguments: the calls the original's test suite makes to the unit are
    captured (up to `test_calls` distinct calls per function, sampled across the whole run) and
    recorded like the generated ones, with `"src": "tests"`.
    """
    if count < 0 or (count == 0 and not from_tests and inputs is None):
        raise RecordFailed("--cases must be positive (0 only with --from-tests or --inputs)")
    if test_calls < 1:
        raise RecordFailed("--test-calls must be positive")
    if float_tolerance is not None:
        if not (float_tolerance > 0):
            raise RecordFailed("--float-tolerance must be positive")
        if float_tolerance > MAX_TOLERANCE_WITHOUT_FLAG and not allow_large_tolerance:
            raise RecordFailed(f"--float-tolerance above {MAX_TOLERANCE_WITHOUT_FLAG} hides real differences; pass --allow-large-tolerance only if the user decided so")
    extra = _read_inputs(inputs) if inputs is not None else []
    sequences_in = [c["seq"] for c in extra if "seq" in c]
    extra = [c for c in extra if "seq" not in c]
    report = Report()
    originals = [Original(target, timeout, load_timeout) for _ in range(3)]
    try:
        with unit_lock(out):
            planner, first, second = originals
            captured = None
            if from_tests:
                captured, test_warnings = _capture_from_tests(target, from_tests, test_calls, seed, tests_timeout, functions)
                report.warnings.extend(test_warnings)
            # Classes first (docs/classes.md): the names among `functions` that are classes.
            status, class_plan = planner.request(("plan_classes", functions, count, seed), load_timeout)
            if status != "ok":
                raise RecordFailed(f"could not plan {target}: {status}: {class_plan}")
            class_names = set(class_plan["classes"]) | set(class_plan["skipped"])
            only = [n for n in functions if n not in class_names] if functions else None
            if functions and not only:
                plan = {"module": class_plan["module"], "functions": {}, "skipped": {}, "input_problems": []}
            else:
                real = extra + (captured["calls"] if captured is not None else [])  # their arrays give the typecodes
                status, plan = planner.request(("plan", only, count, seed, extra, real), load_timeout)
                if status != "ok":
                    raise RecordFailed(f"could not plan {target}: {status}: {plan}")
            fingerprint = _fingerprint_of(planner)
            planner.close()
            report.skipped = dict(plan["skipped"]) | dict(class_plan["skipped"])
            if count == 0:  # only the given calls, as for functions
                for planned_class in class_plan["classes"].values():
                    planned_class["sequences"] = []
            for seq in sequences_in:
                if seq["cls"] not in class_plan["classes"]:
                    raise RecordFailed(f"{inputs}: {seq['cls']} {class_plan['skipped'].get(seq['cls'], 'is not a class of the unit being recorded')}")
                problem = _sequence_problem(seq, set(class_plan["classes"]))
                if problem:
                    raise RecordFailed(f"{inputs}: a sequence on {seq['cls']}: {problem}")
                class_plan["classes"][seq["cls"]]["sequences"].append({**seq, "src": "inputs"})
            if plan["input_problems"]:
                raise RecordFailed(f"{inputs}: " + "; ".join(plan["input_problems"]))
            calls = [{"fn": fn, "args": a, "kwargs": k, "src": "generated"} for fn, items in plan["functions"].items() for a, k in items]
            for call in extra:
                if call["fn"] not in plan["functions"]:
                    reason = plan["skipped"].get(call["fn"], "is not an exported function of the unit")
                    raise RecordFailed(f"{inputs}: {call['fn']} {reason}")
                calls.append({**call, "src": "inputs"})
            if captured is not None:
                wanted = [c for c in captured["calls"] if c["fn"] in plan["functions"]]
                calls.extend({**c, "src": "tests"} for c in wanted)
                report.tests = {
                    "command": [_portable_arg(a) for a in from_tests],
                    "seen": captured["seen"],
                    "distinct": captured["distinct"],
                    "skipped": captured["skipped"],
                    "left_out": sum(n for fn, n in captured["seen"].items() if fn not in plan["functions"]),
                    "kept": len(wanted),
                }
            _require_named(functions if require_named else None, report.skipped)
            if not calls and not class_plan["classes"]:
                raise RecordFailed(f"nothing to record in {target}: " + ("; ".join(f"{k} {v}" for k, v in report.skipped.items()) or "no exported functions or classes"))

            # The second run shuffles the order and makes each call twice in a row, so state left
            # by earlier calls shows up whether its effect depends on order, on count or on both.
            order = list(range(len(calls)))
            random.Random(seed).shuffle(order)
            forward = _run_pass(first, calls, list(range(len(calls))))
            again = _run_pass(second, calls, [i for i in order for _ in (0, 1)])
            # Modules imported lazily, inside a call, are only known after the calls ran.
            for original in (first, second):
                fingerprint["files"].update(_fingerprint_of(original)["files"])
            fingerprint["files"] = dict(sorted(fingerprint["files"].items()))

            slow, changing = set(), set()
            for i, runs in forward.items():
                seen = {_comparable(line, compare_messages) for line in runs + again[i]}
                if len(seen) > 1:
                    timed_out = ["timeout" in line for line in runs + again[i]]
                    (slow if any(timed_out) else changing).add(calls[i]["fn"])
            for fn in sorted(slow):
                report.skipped[fn] = f"finishes in some runs and times out in others: it takes close to --timeout ({timeout}s); raise it"
            for fn in sorted(changing - slow):
                report.skipped[fn] = ("gives different results when the same call runs again or after other calls: "
                                      "it reads the clock, random, the environment or state left by earlier calls")
            # Files the calls read: data next to the unit is fingerprinted (a change makes the
            # recording stale); anything else outside Python means the function depends on the
            # machine it runs on.
            unit_root = Path(target).resolve().parent if Path(target).suffix == ".py" else None
            python_dirs = [Path(p).resolve() for p in {sys.prefix, sys.base_prefix}]
            reads_outside = {}
            for i, runs in forward.items():
                for path in sorted({p for line in runs + again[i] for p in line.get("_opened", [])}):
                    p = Path(path)
                    if unit_root is not None and p.is_relative_to(unit_root) and p.is_file():
                        fingerprint["files"][str(p.relative_to(unit_root))] = hashlib.sha256(p.read_bytes()).hexdigest()
                    elif unit_root is not None and p.is_relative_to(unit_root) and p.is_dir():
                        listing = "\n".join(sorted(e.name for e in p.iterdir()))
                        fingerprint["files"][(str(p.relative_to(unit_root)) or ".") + "/"] = hashlib.sha256(listing.encode()).hexdigest()
                    elif not any(p.is_relative_to(d) for d in python_dirs):
                        reads_outside.setdefault(calls[i]["fn"], path)
            # Modules a call tried to import and could not: one appearing later is a change.
            for runs in forward.values():
                for name in sorted({n for line in runs for n in line.get("_absent", [])}):
                    fingerprint["files"]["?" + name] = _worker.ABSENT
            for fn, path in sorted(reads_outside.items()):
                report.skipped[fn] = f"reads a file outside the unit's folder ({Path(path).name}): it depends on the machine"
            fingerprint["files"] = dict(sorted(fingerprint["files"].items()))
            unstable = sorted(slow | changing | set(reads_outside))
            if any(c["src"] == "inputs" and c["fn"] in unstable for c in calls):
                raise RecordFailed(f"{inputs}: " + ", ".join(sorted({c['fn'] for c in calls if c['src'] == 'inputs' and c['fn'] in unstable})) + " " + report.skipped[unstable[0]])

            cases, dropped = [], []
            unheld: dict[str, str] = {}  # function -> why record could not hold its first such call
            must_record = {c["fn"] for c in calls if c["src"] == "inputs"}
            for index, call in enumerate(calls):
                if call["fn"] in unstable:
                    continue
                line = {k: v for k, v in forward[index][0].items() if k not in ("_opened", "_absent")}
                if "dropped" in line:
                    dropped.append((call["fn"], f"{call['fn']}{tuple(call['args'])}: {line['dropped']}"))
                    if line["dropped"].startswith(_CANNOT_HOLD):
                        unheld.setdefault(call["fn"], line["dropped"])
                    else:
                        must_record.add(call["fn"])
                    continue
                try:
                    case = Case.from_json({**line, "src": call["src"]})
                except RecordingError as e:
                    dropped.append((call["fn"], f"{call['fn']}: {e}"))
                    must_record.add(call["fn"])
                    continue
                cases.append(case)
                if case.has_ok:
                    must_record.add(call["fn"])
            # A function no call of which gave an outcome record can hold (it returns an instance,
            # say) is left out with that reason and the rest of the unit is recorded; its calls
            # that raised, timed out or crashed go with it. One that also returned values record
            # holds, or that --inputs calls, still fails.
            cannot_hold = set(unheld) - must_record
            for fn in sorted(cannot_hold):
                report.skipped[fn] = f"no call returned with an outcome record can hold: {unheld[fn]}"
            unstable = sorted(set(unstable) | cannot_hold)
            dropped = [why for fn, why in dropped if fn not in cannot_hold]
            cases = [case for case in cases if case.fn not in cannot_hold]
            for case in cases:
                report.per_fn[case.fn][case.outcome()] += 1
            expected = sum(1 for c in calls if c["fn"] not in unstable)
            if dropped:
                shown = "\n  ".join(dropped[:10]) + (f"\n  ... and {len(dropped) - 10} more" if len(dropped) > 10 else "")
                raise RecordFailed(f"{len(dropped)} of {expected} calls could not be recorded; nothing was written:\n  {shown}")
            # With --cases 0, a function no test or input calls has no cases: say so, or a port of
            # it would pass with nothing checked.
            for fn in plan["functions"]:
                if fn not in report.per_fn and fn not in report.skipped:
                    report.skipped[fn] = "has no cases: no generated, test or input call reached it"
            if not cases and not class_plan["classes"]:
                raise RecordFailed(f"nothing left to record in {target}: " + "; ".join(f"{k} {v}" for k, v in report.skipped.items()))
            if len(cases) != expected:
                raise RecordFailed(f"recorded {len(cases)} of {expected} calls; nothing was written")

            _require_named(functions if require_named else None, report.skipped)
            class_cases, classes_unit, class_opened = _record_classes(class_plan["classes"], first, second, target, load_timeout, timeout,
                                                                      seed, compare_messages, report)
            abstract_classes = {n for n, p in class_plan["classes"].items() if p.get("abstract")}
            for path in class_opened:  # as for functions: data next to the unit is fingerprinted, the rest refused
                if path.startswith("?"):
                    fingerprint["files"][path] = _worker.ABSENT
                    continue
                p = Path(path)
                if unit_root is not None and p.is_relative_to(unit_root) and p.is_file():
                    fingerprint["files"][str(p.relative_to(unit_root))] = hashlib.sha256(p.read_bytes()).hexdigest()
                elif not any(p.is_relative_to(d) for d in python_dirs):
                    raise RecordFailed(f"a class's method reads a file outside the unit's folder ({p.name}): it depends on the machine; nothing was written")
            fingerprint["files"] = dict(sorted(fingerprint["files"].items()))
            cases.extend(class_cases)
            _require_named(functions if require_named else None, report.skipped)
            for case in class_cases:
                report.per_fn[case.fn][case.outcome()] += 1
            if not cases:
                raise RecordFailed(f"nothing left to record in {target}: " + "; ".join(f"{k} {v}" for k, v in report.skipped.items()))
            for fn, counts in report.per_fn.items():
                if counts["timeout"] == sum(counts.values()):
                    raise RecordFailed(f"every call to {fn} timed out: the recording would hold no behavior. Raise --timeout, or check what it does on first use")

            places = [p for p in (os.path.expanduser("~"), os.getcwd(), _user(), socket.gethostname()) if p and len(p) > 3]
            if any(place in text for case in cases for text in _case_strings(case) for place in places):
                raise RecordFailed("a recorded case contains your home or working directory, user name or host name: the function reads the environment; nothing was written")
            secrets = _secrets()
            if secrets and any(secret in text for case in cases for text in _case_strings(case) for secret in secrets):
                raise RecordFailed("a recorded case contains the value of a secret-named environment variable; nothing was written. Unset it or record with test credentials")

            for fn, counts in report.per_fn.items():
                total = sum(counts.values())
                if fn.endswith(".__init__") and classes_unit.get(fn[: -len(".__init__")], {}).get("fields") == [] \
                        and counts["err"] == total and fn[: -len(".__init__")] in abstract_classes:
                    pass  # an abstract class (docs/hierarchies.md): Python refuses to build it, as recorded
                elif counts["err"] * 2 > total and "." in fn:
                    report.warnings.append(f"{fn} raised in {counts['err']} of {total} cases, on the states the generated sequences reached "
                                           "(an empty container, say): type hints on its methods help the sequences reach other states")
                elif counts["err"] * 2 > total:
                    report.warnings.append(f"{fn} raised in {counts['err']} of {total} cases: the generated inputs may have the wrong types; add type hints or real inputs with --inputs")
                if counts["timeout"]:
                    report.warnings.append(f"{fn} timed out in {counts['timeout']} cases (limit {timeout}s)")

            if report.tests is not None:  # the calls left some more functions out
                report.tests["left_out"] = sum(n for fn, n in captured["seen"].items() if fn not in plan["functions"] or fn in report.skipped)
            target_path = Path(target)
            unit = {
                "language": "python",
                "module": plan["module"],
                "target": target_path.name if target_path.suffix == ".py" else target,
                "functions": sorted(fn for fn in report.per_fn if "." not in fn),
                # Each array.array parameter's typecode, from the real calls: fuzz and gate draw that one.
                **({"arrays": arrays} if (arrays := {fn: tc for fn, tc in plan.get("arrays", {}).items() if fn in report.per_fn}) else {}),
                "skipped": report.skipped,
                "generator": {"cases_per_function": count, "seed": seed},
                **({"from_tests": {k: v for k, v in report.tests.items() if k != "kept"} | {"calls_per_function": test_calls}} if report.tests else {}),
                "timeout": timeout,
                **({"classes": classes_unit} if classes_unit else {}),
            }
            settings = {"compare_messages": compare_messages, "float_tolerance": float_tolerance}
            try:
                write_recording(out, Recording(cases=cases, fingerprint=fingerprint, settings=settings, unit=unit))
            except RecordingError as e:
                raise RecordFailed(f"{e}; nothing was written") from None
            report.cases = len(cases)
            if report.tests is not None:
                report.tests["kept"] = sum(1 for c in cases if c.src == "tests")
    finally:
        for original in originals:
            original.close()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=command("record"), description=__doc__.split("\n\n")[0])
    parser.add_argument("target", help="the unit: a .py file, an importable module name, or a .c file")
    parser.add_argument("--out", type=Path, required=True, help="directory for cases.jsonl and recording.json")
    parser.add_argument("--fn", action="append", dest="functions", help="record only this function (repeatable)")
    parser.add_argument("--inputs", type=Path, help='JSONL of extra calls: {"fn": name, "args": [...], "kwargs": {...}}, values encoded as in docs/cases-schema.md')
    parser.add_argument("--cases", type=int, default=DEFAULT_CASES, help=f"generated cases per function (default {DEFAULT_CASES}); 0 with --from-tests or --inputs")
    parser.add_argument("--from-tests", metavar="PYTEST_ARGS", help="also record the calls the original's tests make: pytest arguments as one string, e.g. tests/ or 'tests/test_x.py -k fast'")
    parser.add_argument("--test-calls", type=int, default=DEFAULT_TEST_CALLS, help=f"distinct test calls kept per function, sampled across the whole run (default {DEFAULT_TEST_CALLS})")
    parser.add_argument("--tests-timeout", type=float, default=DEFAULT_TESTS_TIMEOUT, help=f"seconds for the whole test run (default {DEFAULT_TESTS_TIMEOUT})")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=f"seconds per call (default {DEFAULT_TIMEOUT})")
    parser.add_argument("--load-timeout", type=float, default=DEFAULT_LOAD_TIMEOUT, help=f"seconds to import the unit (default {DEFAULT_LOAD_TIMEOUT})")
    parser.add_argument("--messages", action="store_true", help="compare exception messages too, not only their types")
    parser.add_argument("--float-tolerance", type=float, help="accepted relative float difference; decided by the user")
    parser.add_argument("--allow-large-tolerance", action="store_true", help=f"allow --float-tolerance above {MAX_TOLERANCE_WITHOUT_FLAG}")
    args = parser.parse_args(argv)
    if args.target.endswith(".c"):  # a C unit (#19)
        from mojo_anything import c_record
        if args.from_tests is not None:
            print("record failed: --from-tests is for Python units", file=sys.stderr)
            return 1
        try:
            if args.float_tolerance is not None:
                if not (args.float_tolerance > 0):
                    raise RecordFailed("--float-tolerance must be positive")
                if args.float_tolerance > MAX_TOLERANCE_WITHOUT_FLAG and not args.allow_large_tolerance:
                    raise RecordFailed(f"--float-tolerance above {MAX_TOLERANCE_WITHOUT_FLAG} hides real differences; pass --allow-large-tolerance only if the user decided so")
            report = c_record.record_c(args.target, args.out, functions=args.functions, inputs=_read_inputs(args.inputs) if args.inputs else None,
                                       count=args.cases, seed=args.seed, timeout=args.timeout, load_timeout=args.load_timeout,
                                       compare_messages=args.messages, float_tolerance=args.float_tolerance)
        except (RecordFailed, c_record.CRecordFailed, RecordingError) as e:
            print(f"record failed: {e}", file=sys.stderr)
            return 1
        print(report.text())
        return 0
    try:
        report = record(
            args.target, args.out, functions=args.functions, inputs=args.inputs, count=args.cases, seed=args.seed,
            timeout=args.timeout, load_timeout=args.load_timeout, compare_messages=args.messages, float_tolerance=args.float_tolerance,
            allow_large_tolerance=args.allow_large_tolerance, from_tests=shlex.split(args.from_tests) if args.from_tests is not None else None, test_calls=args.test_calls,
            tests_timeout=args.tests_timeout,
        )
    except RecordFailed as e:
        print(f"record failed: {e}", file=sys.stderr)
        return 1
    print(report.text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
