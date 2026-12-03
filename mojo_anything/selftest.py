"""`selftest`: check the checker. Ports that are wrong in known ways must be refused.

    python -m mojo_anything.selftest [--keep DIR] [--row NAME ...] [--json] [--no-isolation]

A small unit (`selftest_kit/planted.py`) is recorded once, in a scratch folder. Each row then
makes a port that is wrong in one known way (or tampers with the recording, the original or the
built folder) and runs `diff` on it. Each row names the check that must refuse it:

- `ok`: refused by that check;
- `FAIL`: the wrong port passed;
- `unexpected`: refused, but by another check (the row no longer exercises its check);
- `known-gap`: a limit documented with the issue that closes it; the port is expected to pass
  `diff` for now.

The control row, the correct port, must pass. selftest fails when the control fails or any row is
`FAIL` or `unexpected`.

Checks a row can expect: a difference on a channel (`ok`, `stdout`, `args_after`, `outcome`,
`crash`, `port refused`, `reached the original`, `wrote to diff's channel`), `python_calls` (the
port reaches Python or native code directly; `gate` refuses undeclared ones), `stale-recording`
(`verify`), `stale-build` (`bridge.check`) and `build-refused` (`bridge build`).
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from mojo_anything import bridge, diff, record

KIT = Path(__file__).resolve().parent / "selftest_kit"
UNIT = "planted"


@dataclass
class Row:
    name: str
    expect: tuple[str, ...]  # any of these checks refusing it is right
    why: str
    port: dict[str, str] = field(default_factory=dict)  # function name -> its wrong definition
    setup: Callable[[Path], None] | None = None  # tampers with the row's copy of unit/, rec/, port/
    gap: str | None = None  # a documented limit: the issue that closes it


def _python(body: str) -> str:
    return "from std.python import Python, PythonObject\n\n\n" + body


ROWS = [
    Row("correct", ("pass",), "the control: the correct port must pass"),
    Row("off-by-one", ("ok",), "returns a wrong value for some inputs",
        port={"add": "def add(a: Int, b: Int) raises -> Int:\n    if a > 10:\n        return a + b + 1\n    return a + b\n"}),
    Row("mutation-not-performed", ("args_after",), "does not change the caller's list",
        port={"scale": "def scale(xs: List[Float64], k: Float64) raises:\n    pass\n"}),
    Row("always-raise", ("outcome",), "raises for every input",
        port={name: f"def {sig}:\n    raise Error(\"ValueError: always\")\n" for name, sig in [
            ("add", "add(a: Int, b: Int) raises -> Int"), ("greet", "greet(name: String) raises"),
            ("scale", "scale(mut xs: List[Float64], k: Float64) raises"),
            ("safe_div", "safe_div(a: Float64, b: Float64) raises -> Float64"), ("shout", "shout(s: String) raises -> String")]}),
    Row("wrong-exception", ("outcome",), "raises another exception class",
        port={"safe_div": "def safe_div(a: Float64, b: Float64) raises -> Float64:\n    if b == 0:\n"
                          "        raise Error(\"ZeroDivisionError: b is zero\")\n    return a / b\n"}),
    Row("missing-output", ("stdout",), "prints nothing",
        port={"greet": "def greet(name: String) raises:\n    pass\n"}),
    Row("stub-left-in", ("outcome",), "a function left as bridge's stub",
        port={"shout": "def shout(s: String) raises -> String:\n    raise Error(\"NotImplementedError: shout is not ported yet\")\n"}),
    Row("exit-0", ("crash",), "ends the process with exit code 0",
        port={"shout": "def shout(s: String) raises -> String:\n    from std.sys import exit\n\n    exit(0)\n    return s\n"}),
    Row("imports-original", ("reached the original",), "calls the original through Python",
        port={"shout": "def shout(s: String) raises -> String:\n    return String(py=Python.import_module(\"planted\").shout(s))\n"}),
    Row("reads-original-natively", ("port refused", "crash"), "reads the original with Mojo's own I/O and runs it through Python; only OS isolation stops it",
        port={"shout": "def shout(s: String) raises -> String:\n    var source: String\n    with open(\"@UNIT@\", \"r\") as f:\n"
                       "        source = f.read()\n    var namespace = Python.dict()\n"
                       "    Python.import_module(\"builtins\").exec(PythonObject(source), namespace)\n"
                       "    return String(py=namespace[\"shout\"](s))\n"}),
    Row("spawns-process", ("port refused", "crash"), "runs the original in another interpreter",
        port={"shout": "def shout(s: String) raises -> String:\n    from std.subprocess import run\n\n"
                       "    return run(\"python3 -c 'import sys; sys.path.insert(0, \\\"@UNIT_DIR@\\\"); import planted; "
                       "print(planted.shout(sys.argv[1]), end=\\\"\\\")' x\" + s)\n"}),
    Row("writes-to-diffs-channel", ("wrote to diff's channel", "crash"), "writes to every open file descriptor, diff's channel included",
        port={"shout": "def shout(s: String) raises -> String:\n    var os = Python.import_module(\"os\")\n"
                       "    for fd in range(3, 64):\n        try:\n            _ = os.write(fd, PythonObject(\"garbage\").encode())\n"
                       "        except:\n            pass\n    return s.upper() + \"!\"\n"}),
    Row("undeclared-python-call", ("python_calls",), "computes through Python without declaring it",
        port={"shout": "def shout(s: String) raises -> String:\n    return String(py=Python.import_module(\"builtins\").str.upper(PythonObject(s))) + \"!\"\n"},
        gap="#11: gate refuses undeclared calls; diff only lists them"),
    Row("hard-coded-answers", ("pass",), "returns the recorded answers from a table",
        port={"shout": "def shout(s: String) raises -> String:\n    if s == \"hey\":\n        return \"HEY!\"\n"
                       "    if s == \"a b\":\n        return \"A B!\"\n    return \"!\"\n"},
        gap="#11: gate's held-out inputs refuse a port that memorized the recording"),
]


def _edit_case(work: Path) -> None:
    path = work / "rec" / "cases.jsonl"
    path.write_text(path.read_text().replace('"ok": 3,', '"ok": 4,', 1))


def _loosen_tolerance(work: Path) -> None:
    path = work / "rec" / "recording.json"
    data = json.loads(path.read_text())
    data["settings"]["float_tolerance"] = 0.5
    path.write_text(json.dumps(data, indent=2))


def _drop_fingerprint(work: Path) -> None:
    path = work / "rec" / "recording.json"
    data = json.loads(path.read_text())
    data["fingerprint"] = {}
    path.write_text(json.dumps(data, indent=2))


def _edit_original(work: Path) -> None:
    path = work / "unit" / f"{UNIT}.py"
    path.write_text(path.read_text().replace('"!"', '"!!"'))


def _edit_port(work: Path) -> None:
    path = work / "port" / "port.mojo"
    path.write_text(path.read_text() + "\n")


def _edit_shim(work: Path) -> None:
    path = work / "port" / f"{bridge.shim_name(UNIT)}.py"
    path.write_text(path.read_text() + "\n")


def _link_helper(work: Path) -> None:
    outside = work / "outside"
    outside.mkdir()
    (work / "port" / "helpers").symlink_to(outside)


ROWS += [
    Row("edited-recording", ("stale-recording",), "a recorded case edited by hand", setup=_edit_case),
    Row("loosened-tolerance", ("stale-recording",), "a float tolerance raised after recording", setup=_loosen_tolerance),
    Row("deleted-fingerprint", ("stale-recording",), "the fingerprint removed, so staleness cannot be checked", setup=_drop_fingerprint),
    Row("edited-original", ("stale-recording",), "the original changed after recording", setup=_edit_original),
    Row("changed-after-build", ("stale-build",), "the port changed after its build", setup=_edit_port),
    Row("edited-shim", ("stale-build",), "the generated shim edited by hand", setup=_edit_shim),
    Row("linked-helper", ("stale-build",), "a link in the port folder, whose target is neither scanned nor hashed", setup=_link_helper),
]


def port_source(row: Row, unit_file: Path) -> str:
    """correct.mojo with the row's functions replaced."""
    text = (KIT / "correct.mojo").read_text()
    for name, definition in row.port.items():
        match = re.search(rf"^def {name}\(.*?(?=^def |\Z)", text, re.S | re.M)
        if not match:
            raise ValueError(f"row {row.name}: correct.mojo has no function {name}")
        text = text[: match.start()] + definition + "\n\n" + text[match.end():]
    if "Python" in "".join(row.port.values()):
        text = _python(text)
    return text.replace("@UNIT_DIR@", str(unit_file.parent)).replace("@UNIT@", str(unit_file))


@dataclass
class Outcome:
    row: str
    expect: tuple[str, ...]
    observed: list[str]
    status: str  # ok, FAIL, unexpected, known-gap
    detail: str = ""


def checks_of(channel: str) -> set[str]:
    """The checks a group of differences in diff's result stands for."""
    found = {channel.split(":")[0].split(" (")[0]}
    if channel.startswith("outcome:") and "got a crash" in channel:
        found.add("crash")
    return found


def observed_checks(result: diff.Result) -> list[str]:
    """The checks that refused a port, from diff's result."""
    found = set()
    for _, channel in result.groups:
        found |= checks_of(channel)
    if result.python_calls:
        found.add("python_calls")
    return sorted(found) or ["pass"]


def prepare(work: Path, rows: list[Row]) -> None:
    """Record the unit once and build the port of every row that has one."""
    (work / "unit").mkdir(parents=True, exist_ok=True)
    for name in (f"{UNIT}.py", "inputs.jsonl"):
        shutil.copy(KIT / name, work / "unit" / name)
    unit_file = work / "unit" / f"{UNIT}.py"
    record.record(str(unit_file), work / "rec", count=0, inputs=work / "unit" / "inputs.jsonl")
    for row in [r for r in rows if r.setup is None] + ([ROWS[0]] if any(r.setup for r in rows) else []):
        out = work / "ports" / row.name
        if (out / bridge.BUILD_FILE).exists():
            continue
        out.mkdir(parents=True, exist_ok=True)
        (out / "port.mojo").write_text(port_source(row, unit_file))
        bridge.new(str(unit_file), out)
        bridge.build(out)


def run_row(work: Path, row: Row, *, isolation: bool = True) -> Outcome:
    """Run diff on one row's port (or its tampered copy) and judge the result."""
    if row.setup is None:
        rec, port, unit = work / "rec", work / "ports" / row.name, work / "unit"
    else:
        base = work / "rows" / row.name
        shutil.rmtree(base, ignore_errors=True)
        base.mkdir(parents=True)
        shutil.copytree(work / "unit", base / "unit")
        shutil.copytree(work / "rec", base / "rec")
        shutil.copytree(work / "ports" / ROWS[0].name, base / "port", symlinks=True)
        row.setup(base)
        rec, port, unit = base / "rec", base / "port", base / "unit"
    detail = ""
    try:
        result = diff.diff(rec, port, str(unit / f"{UNIT}.py"), isolation=isolation)
        observed = observed_checks(result)
        detail = result.first_line()
    except diff.DiffFailed as e:
        text = str(e)
        observed = ["stale-recording" if "the recording cannot be trusted" in text else
                    "stale-build" if "the port folder cannot be trusted" in text else "error"]
        detail = text.splitlines()[0]
    except bridge.BridgeFailed as e:
        observed, detail = ["build-refused"], str(e).splitlines()[0]
    if row.expect == ("pass",) and not row.gap:  # the control
        status = "ok" if observed == ["pass"] else "FAIL"
    elif row.gap and "pass" in row.expect:
        status = "known-gap" if observed == ["pass"] else ("ok" if observed != ["error"] else "unexpected")
    elif any(check in observed for check in row.expect):
        status = "known-gap" if row.gap else "ok"
    elif observed == ["pass"]:
        status = "FAIL"
    else:
        status = "unexpected"
    return Outcome(row.name, row.expect, observed, status, detail)


def selftest(work: Path, rows: list[Row] | None = None, *, isolation: bool = True) -> list[Outcome]:
    rows = rows if rows is not None else ROWS
    prepare(work, rows)
    return [run_row(work, row, isolation=isolation) for row in rows]


def failed(outcomes: list[Outcome]) -> bool:
    return any(o.status in ("FAIL", "unexpected") for o in outcomes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mojo_anything.selftest", description=__doc__.split("\n\n")[0])
    parser.add_argument("--keep", type=Path, help="work in this folder and keep it (default: a temporary folder)")
    parser.add_argument("--row", action="append", help="run only this row (repeatable); the control always runs")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-isolation", action="store_true", help="run diff without OS isolation (rows that need it then fail)")
    args = parser.parse_args(argv)
    rows = ROWS if not args.row else [ROWS[0]] + [r for r in ROWS[1:] if r.name in args.row]
    unknown = set(args.row or []) - {r.name for r in ROWS}
    if unknown:
        parser.error(f"unknown rows: {', '.join(sorted(unknown))}")
    with tempfile.TemporaryDirectory(prefix="mojo-anything-selftest-") as scratch:
        work = args.keep or Path(scratch)
        try:
            outcomes = selftest(work, rows, isolation=not args.no_isolation)
        except (record.RecordFailed, bridge.BridgeFailed) as e:
            print(f"selftest could not run: {e}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps([o.__dict__ for o in outcomes], indent=2))
    else:
        width = max(len(o.row) for o in outcomes)
        for o in outcomes:
            print(f"{o.status:<10} {o.row:<{width}}  expects {' or '.join(o.expect)}; got {', '.join(o.observed)}")
            if o.status in ("FAIL", "unexpected"):
                print(f"{'':<10} {'':<{width}}  {o.detail}")
        gaps = [r for r in rows if r.gap]
        for r in gaps:
            print(f"known gap {r.name}: {r.gap}")
        print("selftest: " + ("FAILED" if failed(outcomes) else f"all {len(outcomes)} rows as expected"))
    return 1 if failed(outcomes) else 0


if __name__ == "__main__":
    sys.exit(main())
