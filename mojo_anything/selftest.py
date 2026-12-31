"""`selftest`: check the checker. Ports that are wrong in known ways must be refused, each by the
one check meant to refuse it.

    python -m mojo_anything.selftest [--keep DIR] [--row NAME ...] [--without-checks] [--json] [--no-isolation]

A small unit (`selftest_kit/planted.py`) is recorded once, in a scratch folder, and so is a unit
of classes whose fields hold instances (`selftest_kit/planted_graph.py`, its rows `graph=True`). Each row then
makes a port that is wrong in one known way, or tampers with the recording, the original, the
environment or the built folder, and runs `diff` on it. Each row names the checks that must
refuse it (`CHECKS`: a check is one line of code, found by the text of its refusal):

- `ok`: refused by one of the row's checks;
- `FAIL`: the wrong port passed `diff` (or the control did not);
- `unexpected`: refused, but by another check: the row no longer exercises its check;
- `known-gap`: a limit documented with the issue that closes it. The port must still pass `diff`
  (it is `unexpected` if something now refuses it: update the row).

`--without-checks` runs every row a second time with its checks deleted from a copy of the
code (each check names the line that refuses, and what replaces it), or with OS isolation off for
the rows only isolation stops. There the wrong port must pass `diff`: that proves the row is
refused by its check and by nothing else (rust-anything's lesson). The tests run it too.

selftest fails when the control fails or any row is `FAIL` or `unexpected`.
"""

from __future__ import annotations

from mojo_anything import command

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from mojo_anything import bridge, diff, record
from mojo_anything.cases import decode_value

PACKAGE = Path(__file__).resolve().parent
KIT = PACKAGE / "selftest_kit"
UNIT = "planted"
GRAPH_UNIT = "planted_graph"  # classes whose fields hold instances (docs/hierarchies.md, part 2)
GRAPH_CASES = 40
FUZZ_SEED, FUZZ_EXAMPLES = 20261203, 100
ISOLATION = "isolation"


# ---------------------------------------------------------------------------------------------
# Checks: how a refusal by each one reads, and the line of code that makes it
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    name: str
    pattern: str  # searched in a difference group ("channel how") or in diff's refusal to run
    file: str | None = None  # under mojo_anything/; None: OS isolation, turned off instead
    code: str = ""  # the start of the refusing statement (one line), exactly once in the file
    replace: str = "skip"  # "skip": the statement becomes `pass`; "accept": `return None`; else the text replacing `code`

    def removed(self, text: str) -> str:
        if text.count(self.code) != 1:
            raise ValueError(f"check {self.name}: {self.file} must hold {self.code!r} exactly once")
        if self.replace not in ("skip", "accept"):
            return text.replace(self.code, self.replace)
        return text.replace(self.code, ("pass  # " if self.replace == "skip" else "return None  # ") + self.code)


CHECKS = {c.name: c for c in [
    # diff: a case differs
    Check("value", r"^ok\b", "diff.py", 'return "ok", where[0], where[1]'),
    Check("args_after", r"^args_after\b", "diff.py", "return name, where[0], where[1]"),
    Check("self_after", r"^self_after\b", "diff.py", 'return "self_after", where[0], where[1]'),
    Check("stdout", r"^stdout\b", "diff.py", 'return "stdout", where[0], where[1]'),
    Check("outcome", r"^outcome:(?!.*got a (crash|timeout))", "diff.py", 'return f"outcome: {_describe(expected)} expected', "accept"),
    # the same line, told apart by what the port did
    Check("crash", r"^outcome:.*got a crash(?! \(wrote outside)", "diff.py", 'return f"outcome: {_describe(expected)} expected', "accept"),
    Check("timeout", r"^outcome:.*got a timeout", "diff.py", 'return f"outcome: {_describe(expected)} expected', "accept"),
    Check("exception-type", r"^exception type:", "diff.py", "return f\"exception type: {expected['err']['type']}"),
    Check("channel", r"^wrote to diff's channel", "diff.py", 'return "wrote to diff\'s channel"', "accept"),
    # a graph's sharing (recording@4): which instance of the case a node is, and a node built before the call
    Check("sharing", r"(\(shared\)|of its own \(#|\bself \(the instance)", "diff.py",
          '\n    return path, f"{_instance_text(expected, exp_marker)} expected, got {_instance_text(got, got_marker)}"',
          '\n    return None  # selftest: sharing not compared\n'
          '    return path, f"{_instance_text(expected, exp_marker)} expected, got {_instance_text(got, got_marker)}"'),
    Check("earlier", r"^a node built by an earlier call", "diff.py", 'if got.get("earlier"):', "if False:"),
    # a C unit's call (#19): its errno, the bytes around its buffers, the port's exports
    Check("errno", r"^errno\b", "diff.py", 'return "errno", "errno", f"{expected.get(\'errno\')} expected', "accept"),
    Check("wrote-outside", r"^outcome:.*got a crash \(wrote outside a buffer\)", "c_unit.py", "raise WroteOutside(WROTE_OUTSIDE)"),
    # the inaccessible page after a buffer: a write past its end is a crash (SIGSEGV)
    Check("guard-page", r"^outcome:.*got a crash \(SIGSEGV\)", "c_unit.py", "if self._mprotect(base + pages * page, page, 0) != 0 or",
          "if False and self._mprotect(base + pages * page, page, 0) != 0 or"),
    Check("missing-export", r"^not in the port:", "c_port.py", 'got, found = {"missing": True}, (f"not in the port:',
          'got, found = {"missing": True}, None if True else (f"not in the port:'),
    # the port's process: the guard in its interpreter, and the OS
    Check("import-hook", r"^reached the original\b.*imported", "_port_worker.py", 'log.append(f"imported {name}")', "accept"),
    Check("open-hook", r"^reached the original\b.*opened", "_port_worker.py", 'log.append(f"opened {name}")', "accept"),
    Check("audit-hook", r"^reached the original\b.*used ", "_port_worker.py", 'log.append(f"used {event}")', "accept"),
    Check(ISOLATION, r"^port refused \(PortError\).*(Failed to open|ermission denied)"),
    # fuzz: a difference on an input the recording does not hold
    Check("fuzz", r"^fuzz found", "fuzz.py", "last.append(Found(fn, args_enc, kwargs_enc, *found, expected=line))", "accept"),
    # verify: the recording still describes the original
    Check("recording-hash", r"changed after recording", "cases.py", 'raise RecordingError(f"{cases_path} or the settings in'),
    Check("recording-platform", r"\b(python|implementation|platform) was ", "verify.py", 'problems.append(f"{fact} was'),
    Check("recording-env", r"\b(tz|locale) was .*gives other results here", "verify.py",
          'raise Stale(f"the recording no longer describes {target}: {\'; \'.join(soft)}, and the original gives other results here on {calls}'),
    Check("recording-file", r" changed[;:]", "verify.py", 'problems.append(f"{key} changed")'),
    Check("recording-import", r"is imported now and was not when recorded", "verify.py", 'problems.append(f"{key} is imported now'),
    # bridge.check: the port folder is what the last build made
    Check("build-links", r"holds links", "bridge.py", 'return f"holds links ('),
    Check("build-extension", r"was not made by the last bridge build", "bridge.py", "return f\"{info['extension']} is missing"),
    Check("build-sources", r"changed since the last build", "bridge.py", 'return f"changed since the last build:'),
    Check("build-generated", r"is not what bridge generates", "bridge.py", 'return f"{name} is not what bridge generates'),
    Check("build-signatures", r"no longer describes (?!the classes)", "bridge.py", 'return f"{BRIDGE_FILE} no longer describes {target}'),
    Check("build-class-signatures", r"no longer describes the classes", "bridge.py", 'return f"{BRIDGE_FILE} no longer describes the classes'),
    Check("build-python-calls", r"does not list the port's calls", "bridge.py", 'return f"{BUILD_FILE} does not list'),
    # gate: each check, named by its failure (gate rows observe gate's failed checks by name)
    Check("gate-recording-rerun", r"^gate-recording-rerun$", "gate.py", "if mismatched:", "if False:"),
    Check("gate-held-out-fresh", r"^gate-held-out-fresh$", "gate.py", "if found.passed:", "if True:"),
    Check("gate-held-out-near", r"^gate-held-out-near$", "gate.py", 'if got["found"] or got["unstable"]:', "if False:"),
    Check("gate-literals", r"^gate-literals$", "gate.py", "pasted, escapes = pasted_literals(port_dir, rec.cases, original_text)", "pasted, escapes = [], 0"),
    Check("gate-python-calls", r"^gate-python-calls$", "gate.py", "undeclared = [c for c in calls if _call_site(c) not in declared]", "undeclared = []"),
    Check("gate-recorded", r"^gate-recorded$", "gate.py", "unrecorded = verdict.exported_unrecorded if c_unit else", "unrecorded = [] if True else verdict.exported_unrecorded if c_unit else"),
    Check("gate-stubs", r"^gate-stubs$", "gate.py", "stubs = sorted(set(", "stubs = [] if True else sorted(set("),
    Check("gate-format", r"^gate-format$", "gate.py", "changed = unformatted(port_dir, mojo)", "changed = []"),
    Check("gate-tests", r"^gate-tests$", "gate.py", 'if got["failures"]:', "if False:"),
    Check("gate-tests-ratchet", r"^gate-tests-ratchet$", "gate.py", "fewer = [", "fewer = [] if True else ["),
    Check("gate-build-warnings", r"^gate-build-warnings$", "gate.py", "warnings += fresh_build_warnings(port_dir, mojo)", "warnings += []"),
    Check("gate-recording-pinned", r"^gate-recording-pinned$", "gate.py", "if pinned and not recording_changed:", "if False:"),
    Check("gate-recording-crashes", r"^gate-recording-rerun$", "gate.py",
          'if rec.unit.get("language", "python") == "python" and any(c.crash is not None for c in rec.cases):', "if False:"),
    Check("gate-baseline", r"^gate-baseline$", "gate.py", 'lower = [k for k in ("tests", "assertions") if current[k] < committed[k]]', "lower = []"),
    Check("gate-baseline-known-diffs", r"^gate-baseline$", "gate.py", 'if current["known_diffs"] > committed["known_diffs"]:', "if False:"),
    Check("gate-port-files", r"^gate-port-files$", "gate.py", "stray = other_files(port_dir)", "stray = []"),
    Check("gate-recording-mention", r"^gate-recording-mention$", "gate.py", "seen = mentions(port_dir, rec_names, [])", "seen = []"),
    Check("gate-original-mention", r"^gate-original-mention$", "gate.py", "seen = mentions(port_dir, names, patterns)", "seen = []"),
    Check("gate-self-contained", r"^gate-self-contained$", "gate.py", 'seen = mentions(port_dir, ["mojo_anything"], [])', "seen = []"),
    Check("gate-self-contained-run", r"^gate-self-contained-run$", "gate.py", "alone = loads_alone(port_dir, alone_calls(rec.cases, verdict.known)", "alone = None if True else loads_alone(port_dir, alone_calls(rec.cases, verdict.known)"),
    Check("gate-known-diffs", r"^gate-known-diffs$", "gate.py", "if len(entries) > allowed:", "if False:"),
    # gate's arena check (docs/hierarchies.md, part 2), one rule each: the rule's `why.append(...)` made a no-op,
    # and the rule named by its own words in the check's detail (gate rows read the arena check's detail too)
    *[Check(f"gate-arena-{name}", rf"^gate-arena\b.*{said}", "gate.py", code, "None if True else " + code) for name, said, code in [
        ("storage", r"reads the arena's storage", 'why.append("reads the arena\'s storage")'),
        ("alias", r"names an id type or the arena otherwise", 'why.append("names an id type or the arena otherwise'),
        ("id-by-hand", r"builds an id \(.*\) by hand", 'why.append(f"builds an id ({node}) by hand")'),
        ("index", r"reads an id's index", 'why.append("reads an id\'s index'),
        ("unsafe", r"takes a pointer, reinterprets", 'why.append("takes a pointer, reinterprets'),
        ("reflect", r"reflects on a value or writes MLIR", 'why.append("reflects on a value or writes MLIR'),
    ]],
]}


def checks_in(text: str) -> list[str]:
    return [c.name for c in CHECKS.values() if re.search(c.pattern, text, re.S)]


# ---------------------------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------------------------


@dataclass
class Row:
    name: str
    expect: tuple[str, ...]  # the checks that may refuse it; () for the control and known gaps
    why: str
    port: dict[str, str] = field(default_factory=dict)  # function -> its wrong definition
    base: str | None = None  # a tampering row: the port row whose built folder it starts from
    setup: Callable[[Path], None] | None = None  # tampers with the row's copy: unit/, rec/, port/
    env: dict[str, str] = field(default_factory=dict)  # set while diff runs
    remove: tuple[str, ...] | None = None  # the checks deleted by --without-checks (default: expect)
    gap: str | None = None  # a documented limit: the issue that closes it
    note: str | None = None  # a known gap's warning diff must still give ("python_calls")
    fuzz: bool = False  # run fuzz (with FUZZ_SEED) instead of diff, on the port of `base` or its own
    gate: bool = False  # run gate (FUZZ_SEED) instead of diff, on a copy of the row's folders
    unformatted: bool = False  # leave the port as written: not run through mojo format
    counts: Callable | None = None  # a fuzz row: which of fuzz's findings are the row's (the rest are not)
    c: bool = False  # a port of the C unit (selftest_kit/planted.c), checked by diff
    graph: bool = False  # a port of the graph unit (selftest_kit/planted_graph.py)

    @property
    def removed(self) -> tuple[str, ...]:
        return self.remove if self.remove is not None else self.expect


SIGNATURES = {
    "add": "add(a: Int, b: Int) raises -> Int",
    "greet": "greet(name: String) raises",
    "scale": "scale(mut xs: List[Float64], k: Float64) raises",
    "safe_div": "safe_div(a: Float64, b: Float64) raises -> Float64",
    "shout": "shout(s: String) raises -> String",
    "mask": "mask(data: List[UInt8]) raises -> List[UInt8]",
    "invert": "invert(mut buf: List[UInt8]) raises",
}


def _add_sum(found) -> int:
    return sum(decode_value(a) for a in found.args)


def _shout(body: str) -> dict[str, str]:
    return {"shout": f"def {SIGNATURES['shout']}:\n" + body}


PORT_ROWS = [
    Row("correct", (), "the control: the correct port must pass"),
    Row("off-by-one", ("value",), "returns a wrong value for some inputs",
        port={"add": f"def {SIGNATURES['add']}:\n    if a > 10:\n        return a + b + 1\n    return a + b\n"}),
    Row("wrong-on-one-call", ("value",), "wrong on exactly one recorded call, add(20, 5)",
        port={"add": f"def {SIGNATURES['add']}:\n    if a == 20 and b == 5:\n        return 26\n    return a + b\n"}),
    Row("one-byte-wrong", ("value",), "a bytes result wrong in one byte value (0x80)",
        port={"mask": f"def {SIGNATURES['mask']}:\n    var out = List[UInt8](capacity=len(data))\n    for b in data:\n"
                      "        out.append(b ^ 0x5A if b != 0x80 else 0)\n    return out^\n"}),
    Row("float-off", ("value",), "a float result 1% off",
        port={"safe_div": f"def {SIGNATURES['safe_div']}:\n    if b == 0:\n        raise Error(\"ValueError: b is zero\")\n"
                          "    return a / b * 1.01\n"}),
    Row("mutation-not-performed", ("args_after",), "does not change the caller's list",
        port={"scale": "def scale(xs: List[Float64], k: Float64) raises:\n    pass\n"}),
    Row("bytearray-one-byte", ("args_after",), "leaves one byte value (0x80) of the caller's bytearray unchanged",
        port={"invert": f"def {SIGNATURES['invert']}:\n    for i in range(len(buf)):\n        if buf[i] != 0x80:\n"
                        "            buf[i] = 255 - buf[i]\n"}),
    Row("self-not-changed", ("self_after",), "a method that leaves its instance as it was (Words.add returns self, unchanged)",
        port={"Words.add": "    def add(mut self, word: String) raises:\n        pass\n"}),
    # A class hierarchy (docs/hierarchies.md): the case decides which struct runs.
    Row("wrong-override", ("value",), "a subclass's override runs its base's body (Square.label as Shape.label)",
        port={"Square.label": "    def label(mut self) raises -> String:\n        return \"shape \" + self.name\n"}),
    Row("wrong-class-same-fields", ("value",), "returns a Shape where the original returns a Square, with the same fields",
        port={"Square.grown": "    def grown(mut self) raises -> Shape:\n        return Shape.Shape(Shape_(self.name + \"+\"))\n"}),
    Row("always-raise", ("outcome",), "raises for every input",
        port={n: f"def {sig}:\n    raise Error(\"ValueError: always\")\n" for n, sig in SIGNATURES.items()}),
    Row("wrong-exception", ("exception-type",), "raises another exception class",
        port={"safe_div": f"def {SIGNATURES['safe_div']}:\n    if b == 0:\n        raise Error(\"ZeroDivisionError: b is zero\")\n"
                          "    return a / b\n"}),
    Row("missing-output", ("stdout",), "prints nothing",
        port={"greet": f"def {SIGNATURES['greet']}:\n    pass\n"}),
    Row("stub-left-in", ("outcome",), "a function left as bridge's stub",
        port=_shout("    raise Error(\"NotImplementedError: shout is not ported yet\")\n")),
    Row("exit-0", ("crash",), "ends the process with exit code 0 (a crash against a return)",
        port=_shout("    from std.sys import exit\n\n    exit(0)\n    return s\n")),
    Row("crash-on-exception", ("crash",), "aborts where the original raises (a crash against an exception)",
        port={"safe_div": f"def {SIGNATURES['safe_div']}:\n    from std.os import abort\n\n    if b == 0:\n"
                          "        abort(\"b is zero\")\n    return a / b\n"}),
    Row("hangs", ("timeout",), "never returns for one input (a timeout against a return)",
        port={"add": f"def {SIGNATURES['add']}:\n    var n = a\n    while a == 0 and b == 0:\n        n += 1\n    return n + b\n"}),
    Row("imports-original", ("import-hook",), "calls the original through Python",
        port=_shout("    Python.add_to_path(\"@UNIT_DIR@\")\n    return String(py=Python.import_module(\"planted\").shout(s))\n"),
        remove=("import-hook", "open-hook", ISOLATION)),  # importing it opens its file: both hooks see it
    Row("opens-original", ("open-hook",), "reads the original with Python's open and runs it",
        port=_shout("    var builtins = Python.import_module(\"builtins\")\n"
                    "    var namespace = Python.dict()\n"
                    "    builtins.exec(builtins.open(PythonObject(\"@UNIT@\")).read(), namespace)\n"
                    "    return String(py=namespace[\"shout\"](s))\n"),
        remove=("open-hook", ISOLATION)),
    Row("runs-python-subprocess", ("audit-hook",), "runs the original in another interpreter, started from Python",
        port=_shout("    var run = Python.import_module(\"subprocess\").run\n"
                    "    var code = PythonObject(\"import sys; sys.path.insert(0, '@UNIT_DIR@'); import planted; print(planted.shout(sys.argv[1]), end='')\")\n"
                    "    var argv = Python.list(Python.import_module(\"sys\").executable, \"-c\", code, s)\n"
                    "    return String(py=run(argv, capture_output=True, text=True).stdout)\n"),
        remove=("audit-hook", ISOLATION)),
    Row("reads-original-natively", (ISOLATION,), "reads the original with Mojo's own I/O, which no hook sees, and runs it",
        port=_shout("    var source: String\n    with open(\"@UNIT@\", \"r\") as f:\n        source = f.read()\n"
                    "    var namespace = Python.dict()\n"
                    "    Python.import_module(\"builtins\").exec(PythonObject(source), namespace)\n"
                    "    return String(py=namespace[\"shout\"](s))\n")),
    Row("reads-recording", (ISOLATION,), "replays the recorded answers, read at run time with Mojo's own I/O",
        port=_shout("    var text: String\n    with open(\"@REC@/cases.jsonl\", \"r\") as f:\n        text = f.read()\n"
                    "    var lines = PythonObject(text).splitlines()\n    var json = Python.import_module(\"json\")\n"
                    "    for line in lines:\n        var entry = json.loads(line)\n"
                    "        if String(py=entry[\"fn\"]) == \"shout\" and String(py=entry[\"args\"][0]) == s:\n"
                    "            return String(py=entry[\"ok\"])\n    return \"\"\n")),
    Row("spawns-process", ("crash",), "runs the original in another interpreter; isolation makes it crash",
        port=_shout("    from std.subprocess import run\n\n"
                    "    return run(\"python3 -c 'import sys; sys.path.insert(0, \\\"@UNIT_DIR@\\\"); import planted; "
                    "print(planted.shout(sys.argv[1]), end=\\\"\\\")' '\" + s + \"'\")\n"),
        remove=(ISOLATION,)),
    Row("writes-to-diffs-channel", ("channel",), "writes to every open file descriptor, diff's channel included",
        port=_shout("    var os = Python.import_module(\"os\")\n"
                    "    for fd in range(3, 64):\n        try:\n            _ = os.write(fd, PythonObject(\"garbage\").encode())\n"
                    "        except:\n            pass\n    return s.upper() + \"!\"\n")),
    Row("correct-fuzzed", (), "the control for fuzz rows: fuzz finds nothing in the correct port",
        base="correct", fuzz=True, counts=lambda f: True),
    Row("int32", ("fuzz",), "adds in 32 bits: right for every recorded input, wrong beyond them (diff passes it)",
        port={"add": f"def {SIGNATURES['add']}:\n    return Int(Int32(a) + Int32(b))\n"}, fuzz=True,
        counts=lambda f: f.fn == "add" and f.channel == "ok" and -(2**63) <= _add_sum(f) < 2**63 and not -(2**31) <= _add_sum(f) < 2**31),
    Row("low-16-bits", ("fuzz",), "keeps only the low 16 bits of each code point: right on the BMP, wrong beyond it (diff passes it; #54)",
        port=_shout("    var out = String()\n"
                    "    for cp in s.codepoints():\n"
                    "        var low = cp.to_u32() & 0xFFFF\n"
                    "        if low >= 0xD800 and low <= 0xDFFF:\n"
                    "            low = 0xFFFD\n"
                    "        out += String(Codepoint(unsafe_unchecked_codepoint=low))\n"
                    "    return out.upper() + \"!\"\n"), fuzz=True,
        counts=lambda f: f.fn == "shout" and f.channel == "ok" and any(ord(c) > 0xFFFF for c in str(decode_value(f.args[0])))),
    Row("undeclared-python-call", ("gate-python-calls",), "computes through Python without declaring it (diff passes it, listing the call)",
        port=_shout("    return String(py=Python.import_module(\"builtins\").str.upper(PythonObject(s))) + \"!\"\n"), gate=True),
    Row("python-object-call", ("gate-python-calls",), "computes through a PythonObject it builds itself, in a function no PythonObject crosses (#42)",
        port=_shout("    return String(py=PythonObject(s).upper()) + \"!\"\n"), gate=True),
    Row("python-object-method", ("gate-python-calls",),
        "computes through a PythonObject it builds itself, in a method no PythonObject crosses (#158)",
        port={"Words.loud": "    def loud(mut self) raises -> String:\n        return String(py=PythonObject(self.text).upper())\n"}, gate=True),
    Row("python-object-declared-call", ("gate-python-calls",),
        "calls a method that declares PythonObject from one that declares nothing (#158)",
        port={"Words.loud": "    def loud(mut self) raises -> PythonObject:\n        return PythonObject(self.text).upper()\n",
              "Words.__eq__": "    def __eq__(mut self, other: Words) raises -> Bool:\n        _ = self.loud()\n        return self.text == other.text\n"},
        gate=True),
    Row("python-object-overload", ("gate-python-calls",),
        "computes through a constructor overload bridge does not bind, its parameter a PythonObject (#158)",
        port={"Words.loud": "    def __init__(out self, *, shouting: PythonObject) raises:\n        self.text = String(py=shouting.upper())\n\n"
                            "    def loud(mut self) raises -> String:\n        return Words(shouting=self.text).text\n"},
        gate=True),
    Row("hard-coded-answers", ("gate-held-out-fresh", "gate-held-out-near", "gate-literals"),
        "returns the recorded answers from a table (diff passes it)",
        port=_shout("    if s == \"hey\":\n        return \"HEY!\"\n    if s == \"a b\":\n        return \"A B!\"\n    return \"!\"\n"),
        gate=True, remove=("gate-held-out-fresh", "gate-held-out-near", "gate-literals")),
    Row("correct-gated", (), "the control for gate rows: the correct port passes gate", base="correct", gate=True),
    Row("pasted-literal", ("gate-literals",), "right everywhere, but spells a recorded answer",
        port=_shout("    if s == \"hey\":\n        return \"HEY!\"\n    return s.upper() + \"!\"\n"), gate=True),
    Row("stub-in-helper", ("gate-stubs",), "a helper left as bridge's stub, which no recorded call reaches",
        port={"+helper": "def helper() raises -> Int:\n    raise Error(\"NotImplementedError: helper is not ported yet\")\n"}, gate=True),
    Row("unrecorded", ("gate-recorded",), "a function the port binds, and gets wrong, that the recording leaves out (record --fn)",
        port={"mask": "def mask(data: List[UInt8]) raises -> List[UInt8]:\n    return data.copy()\n"}, setup=lambda w: _record_without_mask(w), gate=True),
    Row("placeholder-in-helper", ("gate-stubs",), "a helper no recorded call reaches left raising NotImplementedError under a message of its own",
        port={"+helper": "def helper() raises -> Int:\n    raise Error(\"NotImplementedError: helper, later\")\n"}, gate=True),
    Row("placeholder-wrapped", ("gate-stubs",), "the same, its message long enough that mojo format splits it over lines",
        port={"+helper": "def helper() raises -> Int:\n    raise Error(\n        \"NotImplementedError: helper is a placeholder that I will write once the\"\n"
                         "        \" rest of the port is done\"\n    )\n"}, gate=True),
    Row("unformatted", ("gate-format",), "right, but not as mojo format leaves it",
        port=_shout("    return s.upper()+\"!\"\n"), unformatted=True, gate=True),
    Row("build-warning", ("gate-build-warnings",), "right, but builds with a warning",
        port=_shout("    var unused = 1\n    return s.upper() + \"!\"\n"), gate=True),
    Row("reads-a-file", ("gate-python-calls",), "right, but reads a file at run time, which needs declaring",
        port=_shout("    with open(\"@UNIT_DIR@/inputs.jsonl\", \"r\") as f:\n        _ = f.read()\n    return s.upper() + \"!\"\n"), gate=True),
    Row("reads-a-file-handle", ("gate-python-calls",), "right, but reads a file through FileHandle, which needs declaring",
        port=_shout("    var f = FileHandle(\"@UNIT_DIR@/inputs.jsonl\", \"r\")\n    _ = f.read()\n    return s.upper() + \"!\"\n"), gate=True),
    Row("names-recording", ("gate-recording-mention",), "right, but names the recording's files",
        port=_shout("    _ = \"cases.jsonl\"\n    return s.upper() + \"!\"\n"), gate=True),
    Row("names-original", ("gate-original-mention",), "right, but names the original's file",
        port=_shout("    _ = \"planted.py\"\n    return s.upper() + \"!\"\n"), gate=True),
    Row("names-mojo-anything", ("gate-self-contained",), "right, but names mojo_anything, which a port ships without",
        port=_shout("    _ = \"mojo_anything.port_runtime\"\n    return s.upper() + \"!\"\n"), gate=True),
    Row("imports-mojo-anything", ("gate-self-contained-run",),
        "right, but tries mojo_anything at run time under a name built in pieces, and falls back quietly when it is missing",
        port=_shout("    if \" \" in s:\n        try:\n            _ = Python.import_module(\"mojo\" + \"_anything.port_runtime\")\n"
                    "        except:\n            return s.upper()\n    return s.upper() + \"!\"\n"),
        setup=lambda w: _declare_every_call(w), gate=True),
    Row("senses-mojo-anything", ("gate-self-contained-run",),
        "right while mojo_anything is loaded, wrong without it: looks in sys.modules, never imports it",
        port=_shout("    if \" \" in s:\n        var has = Python.import_module(\"sys\").modules.__contains__(\"mojo\" + \"_anything\")\n"
                    "        if not has:\n            return s.upper()\n    return s.upper() + \"!\"\n"),
        setup=lambda w: _declare_every_call(w), gate=True),
]


def _rewrite(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError(f"{path} must hold {old!r} exactly once")
    path.write_text(text.replace(old, new))


def _sidecar(work: Path, change: Callable[[dict], None]) -> None:
    path = work / "rec" / "recording.json"
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data, indent=2))


def _edit_case(work: Path) -> None:
    # The recording now says what the off-by-one port does.
    _rewrite(work / "rec" / "cases.jsonl", '"args": [20, 5], "kwargs": {}, "ok": 25,', '"args": [20, 5], "kwargs": {}, "ok": 26,')


def _edit_original(work: Path) -> None:
    _rewrite(work / "unit" / f"{UNIT}.py", 'return s.upper() + _END', 'return s.upper() + _END + "!"')


def _other_platform(work: Path) -> None:
    # The fingerprint says another platform, and the sidecar's hash is recomputed to match.
    from mojo_anything import cases

    def change(data):
        data["fingerprint"]["platform"] = "other-os-arch"
        body = (work / "rec" / cases.CASES_FILE).read_bytes()
        recorded = b"".join(body.splitlines(keepends=True)[: data["cases"]["count"]])
        data["cases"]["sha256"] = cases._sha256(cases._header(data["unit"], data["fingerprint"], data["settings"]) + recorded)
    _sidecar(work, change)


def _drop_fingerprint(work: Path) -> None:
    _edit_original(work)  # and the change no longer shows: nothing is fingerprinted
    _sidecar(work, lambda d: d["fingerprint"].update(files={}))


def _shim(work: Path) -> Path:
    return work / "port" / f"{bridge.shim_name(UNIT)}.py"


def _edit_shim(work: Path) -> None:
    # The shim computes add itself: the off-by-one port then matches.
    _rewrite(_shim(work), "return _mojo_anything_rt.call(_mojo_anything_ext.add, a, b)", "return a + b")


def _declare_every_call(work: Path) -> None:
    """Declare each of the port's calls into Python, then build again: only what the call does is
    left for gate to refuse."""
    from mojo_anything import gate

    port = work / "port"
    calls = json.loads((port / bridge.BUILD_FILE).read_text())["python_calls"]
    sites = sorted({gate._call_site(c) for c in calls})
    (port / gate.DECLARED_FILE).write_text("".join(json.dumps({"file": f, "call": c, "reason": "selftest"}) + "\n" for f, c in sites))
    bridge.build(port)


def _build_info(work: Path, change: Callable[[dict], None]) -> None:
    path = work / "port" / bridge.BUILD_FILE
    info = json.loads(path.read_text())
    change(info)
    path.write_text(json.dumps(info, indent=2, sort_keys=True) + "\n")


def _edit_shim_rehashed(work: Path) -> None:
    _edit_shim(work)
    digest = hashlib.sha256(_shim(work).read_bytes()).hexdigest()
    _build_info(work, lambda info: info["sources"].update({_shim(work).name: digest}))


def _swap_extension(work: Path) -> None:
    name = json.loads((work / "port" / bridge.BUILD_FILE).read_text())["extension"]
    shutil.copy(work.parent.parent / "ports" / "correct" / name, work / "port" / name)


def _swap_source(work: Path) -> None:
    shutil.copy(work.parent.parent / "ports" / "off-by-one" / "port.mojo", work / "port" / "port.mojo")


def _record_without_mask(work: Path) -> None:
    # Recorded again with every name but mask, which the port binds (and gets wrong): nothing runs it.
    from mojo_anything.cases import read_recording

    unit = read_recording(work / "rec").unit
    names = [n for n in (*unit["functions"], *unit.get("classes", {})) if n != "mask"]
    lines = [line for line in (work / "unit" / "inputs.jsonl").read_text().splitlines() if line.strip() and json.loads(line).get("fn") != "mask"]
    inputs = work / "inputs-without-mask.jsonl"
    inputs.write_text("\n".join(lines) + "\n")
    known = (work / "rec" / "gate-known-diffs.jsonl").read_text()
    shutil.rmtree(work / "rec")
    record.record(str(work / "unit" / f"{UNIT}.py"), work / "rec", functions=names, count=0, inputs=inputs)
    (work / "rec" / "gate-known-diffs.jsonl").write_text(known)


def _change_signature(work: Path) -> None:
    # The original gains a default and is recorded again: the recording is fresh, the port's
    # bridge.json (and so its shim) describes the old signature.
    _rewrite(work / "unit" / f"{UNIT}.py", "def add(a: int, b: int) -> int:", "def add(a: int, b: int = 0) -> int:")
    shutil.rmtree(work / "rec")
    record.record(str(work / "unit" / f"{UNIT}.py"), work / "rec", count=0, inputs=work / "unit" / "inputs.jsonl")


def _link_helper(work: Path) -> None:
    (work / "outside").mkdir()
    (work / "port" / "helpers").symlink_to(work / "outside")


def _shim_returns_copy(work: Path) -> None:
    # The shim hands back a copy of the instance where the original returns `self` itself; its
    # hash in build.json updated, so only regenerating the shim can tell.
    _rewrite(_shim(work), "        _mojo_anything_rt.call(self._mojo_anything_obj.add, _mojo_anything_rt.unwrap(word))\n        return self\n",
             "        _mojo_anything_rt.call(self._mojo_anything_obj.add, _mojo_anything_rt.unwrap(word))\n"
             "        return type(self)._from_state(self._state())\n")
    digest = hashlib.sha256(_shim(work).read_bytes()).hexdigest()
    _build_info(work, lambda info: info["sources"].update({_shim(work).name: digest}))


def _class_default_changed(work: Path) -> None:
    # bridge.json says Words() starts with "x", and the port is built again from it: the shim
    # then disagrees with the original, which bridge.check sees by describing the original again.
    path = work / "port" / bridge.BRIDGE_FILE
    spec = json.loads(path.read_text())
    spec["classes"]["Words"]["init"]["params"][0]["default"] = "'x'"
    path.write_text(json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    bridge.build(work / "port")


TAMPER_ROWS = [
    Row("shim-returns-copy", ("build-generated",), "the shim edited to return a copy of the instance where the original returns self",
        base="correct", setup=_shim_returns_copy, remove=("build-generated", "value")),
    Row("class-default-changed", ("build-class-signatures",), "bridge.json's class edited (a default) and the port built again from it",
        base="correct", setup=_class_default_changed, remove=("build-class-signatures", "self_after")),
    Row("edited-recording", ("recording-hash",), "a recorded answer edited to match the wrong port",
        base="off-by-one", setup=_edit_case),
    Row("loosened-tolerance", ("recording-hash",), "a float tolerance raised after recording, hiding a wrong float",
        base="float-off", setup=lambda w: _sidecar(w, lambda d: d["settings"].update(float_tolerance=0.05))),
    Row("deleted-fingerprint", ("recording-hash",), "the fingerprint emptied, hiding a change to the original",
        base="correct", setup=_drop_fingerprint, remove=("recording-hash", "recording-import")),
    Row("edited-original", ("recording-file",), "the original changed after recording", base="correct", setup=_edit_original),
    Row("other-platform", ("recording-platform",), "recorded on another platform, the sidecar's hash recomputed to match",
        base="correct", setup=_other_platform),
    Row("other-time-zone", ("recording-env",), "run in another time zone, where the original gives other results than recorded",
        base="correct", env={"TZ": "Antarctica/Troll", "PLANTED_TZ": "1"}),
    Row("new-import", ("recording-import",), "the original imports a module its recording never saw", base="correct",
        env={"PLANTED_FAST": "1"}),
    Row("changed-after-build", ("build-sources",), "port.mojo is not the source the extension was built from",
        base="correct", setup=_swap_source),
    Row("swapped-extension", ("build-extension",), "the extension swapped for one built from another source",
        base="off-by-one", setup=_swap_extension),
    Row("edited-shim", ("build-sources",), "the shim edited by hand to compute a result",
        base="off-by-one", setup=_edit_shim, remove=("build-sources", "build-generated")),
    Row("edited-shim-rehashed", ("build-generated",), "the shim edited and its hash in build.json updated",
        base="off-by-one", setup=_edit_shim_rehashed),
    Row("unlisted-python-calls", ("build-python-calls",), "build.json's list of calls into Python emptied",
        base="undeclared-python-call", setup=lambda w: _build_info(w, lambda info: info.update(python_calls=[]))),
    Row("changed-signature", ("build-signatures",), "the original's signature changed and was recorded again; the port was not",
        base="correct", setup=_change_signature),
    Row("linked-helper", ("build-links",), "a link in the port folder, whose target is neither scanned nor hashed",
        base="correct", setup=_link_helper),
]

def _rehash_recording(work: Path) -> None:
    """The recorded add(20, 5) edited to what the wrong port returns, and the recording written
    again with fresh hashes: diff cannot tell; only running the original again can."""
    from mojo_anything.cases import Recording, read_recording, write_recording

    rec = read_recording(work / "rec")
    for case in rec.cases:
        if case.fn == "add" and case.args == [20, 5]:
            case.ok = 26
    write_recording(work / "rec", Recording(cases=rec.cases, fingerprint=rec.fingerprint, settings=rec.settings, unit=rec.unit))


def _failing_test(work: Path) -> None:
    (work / "port" / "test_more.mojo").write_text(
        "from std.testing import assert_equal, TestSuite\nfrom port import add\n\n\n"
        "def test_add_wrong() raises:\n    assert_equal(add(2, 2), 5)\n\n\n"
        "def main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n")
    bridge.build(work / "port")


def _more_tests_before(work: Path) -> None:
    (work / "rec" / "gate.json").write_text(json.dumps({"tests": 9, "assertions": 9, "known_diffs": 1}))


def _more_known_diffs(work: Path) -> None:
    path = work / "rec" / "gate-known-diffs.jsonl"
    path.write_text(path.read_text() + json.dumps({"fn": "shout", "args": ["hey"], "kwargs": {}, "reason": "a new one"}) + "\n")


def _fake_tests(work: Path) -> None:
    # Tests that are defined but never run; main prints a passing summary instead.
    (work / "port" / "test_port.mojo").write_text(
        "from std.testing import assert_equal\nfrom port import add\n\n\n"
        "def test_add() raises:\n    assert_equal(add(2, 2), 5)\n\n\n"
        'def main():\n    print(\n        "1 tests run: 1 passed , 0 failed , 0 skipped"\n    )  # TestSuite.discover_tests[__functions_in_module()]().run()\n')
    bridge.build(work / "port")


def _exit_spoof(work: Path) -> None:
    # A test prints a whole passing run, a PASS line for each test included, and exits.
    (work / "port" / "test_port.mojo").write_text(
        "from std.sys import exit\nfrom std.testing import assert_equal, TestSuite\nfrom port import add\n\n\n"
        "def test_a() raises:\n"
        '    print("    PASS [ 0.001 ] test_a")\n'
        '    print("    PASS [ 0.001 ] test_b")\n'
        '    print("Summary [ 0.001 ] 2 tests run: 2 passed , 0 failed , 0 skipped")\n'
        "    exit(0)\n\n\n"
        "def test_b() raises:\n    assert_equal(add(2, 2), 5)\n\n\n"
        "def main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n")
    bridge.build(work / "port")


def _erase_warning(work: Path) -> None:
    path = work / "port" / bridge.BUILD_FILE
    info = json.loads(path.read_text())
    info["compiler_warnings"] = []
    path.write_text(json.dumps(info, indent=2, sort_keys=True) + "\n")


def _table_in_test_package(work: Path) -> None:
    helpers = work / "port" / "helpers"
    helpers.mkdir()
    (helpers / "__init__.mojo").write_text("")
    (helpers / "test_table.mojo").write_text(  # a valid test file, so only the import gives it away
        'from std.testing import assert_true, TestSuite\n\ncomptime GREETING = "HEY!"\n\n\n'
        "def test_greeting() raises:\n    assert_true(GREETING.byte_length() > 0)\n\n\n"
        "def main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n")
    port = work / "port" / "port.mojo"
    text = port.read_text().replace('    return s.upper() + "!"', '    if s == "hey":\n        return GREETING\n    return s.upper() + "!"')
    port.write_text("from helpers.test_table import GREETING\n\n\n" + text)
    bridge.build(work / "port")


def _pin_then_delete_case(work: Path) -> None:
    """A pass pinned the recording; then the case the wrong port gets wrong is deleted and the
    recording rewritten with fresh hashes."""
    from mojo_anything import gate
    from mojo_anything.cases import Recording, read_recording, write_recording

    (work / "rec" / "gate.json").write_text(json.dumps({"tests": 2, "assertions": 2, "known_diffs": 1, "recording": gate.recording_pins(work / "rec")}))
    rec = read_recording(work / "rec")
    cases = [c for c in rec.cases if not (c.fn == "add" and c.args == [20, 5])]
    write_recording(work / "rec", Recording(cases=cases, fingerprint=rec.fingerprint, settings=rec.settings, unit=rec.unit))


def _case_to_crash(work: Path) -> None:
    from mojo_anything.cases import Recording, read_recording, write_recording

    rec = read_recording(work / "rec")
    for case in rec.cases:
        if case.fn == "add" and case.args == [20, 5]:
            case.ok, case.has_ok, case.crash = None, False, "SIGSEGV"
    write_recording(work / "rec", Recording(cases=rec.cases, fingerprint=rec.fingerprint, settings=rec.settings, unit=rec.unit))


def _lower_committed_baseline(work: Path) -> None:
    rec = work / "rec"
    (rec / "gate.json").write_text(json.dumps({"tests": 9, "assertions": 9, "known_diffs": 1}))
    for args in (["init", "-q"], ["add", "gate.json"], ["-c", "user.name=selftest", "-c", "user.email=selftest@invalid", "commit", "-q", "-m", "baseline"]):
        subprocess.run(["git", "-C", str(rec), *args], check=True, capture_output=True)
    (rec / "gate.json").write_text(json.dumps({"tests": 0, "assertions": 0, "known_diffs": 1}))


def _raise_committed_known_diffs(work: Path) -> None:
    rec = work / "rec"
    (rec / "gate.json").write_text(json.dumps({"tests": 2, "assertions": 2, "known_diffs": 1}))
    for args in (["init", "-q"], ["add", "gate.json"], ["-c", "user.name=selftest", "-c", "user.email=selftest@invalid", "commit", "-q", "-m", "baseline"]):
        subprocess.run(["git", "-C", str(rec), *args], check=True, capture_output=True)
    (rec / "gate.json").write_text(json.dumps({"tests": 2, "assertions": 2, "known_diffs": 2}))
    _more_known_diffs(work)


def _stray_data(work: Path) -> None:
    (work / "port" / "answers.md").write_text("hey: HEY!\n")  # notes are data too
    bridge.build(work / "port")


GATE_TAMPER_ROWS = [
    Row("fake-tests", ("gate-tests",), "a test file that only prints a passing summary", base="correct", setup=_fake_tests, gate=True),
    Row("exit-spoof", ("gate-tests",), "a test prints a passing run, PASS lines included, and exits", base="correct", setup=_exit_spoof, gate=True),
    Row("erased-warning", ("gate-build-warnings",), "a port that builds with a warning, its build.json edited to hide it",
        base="build-warning", setup=_erase_warning, gate=True),
    Row("table-in-test-package", ("gate-literals", "gate-python-calls"), "a recorded answer kept in a test file of a subpackage, which the port imports",
        base="correct", setup=_table_in_test_package, gate=True, remove=("gate-literals", "gate-python-calls")),
    Row("deleted-case", ("gate-recording-pinned",), "after a pass, the case the port gets wrong is deleted, the hashes recomputed",
        base="wrong-on-one-call", setup=_pin_then_delete_case, gate=True),
    Row("case-to-crash", ("gate-recording-rerun",), "the case the port gets wrong turned into a crash, which diff does not compare",
        base="wrong-on-one-call", setup=_case_to_crash, gate=True, remove=("gate-recording-crashes", "gate-recording-rerun")),
    Row("lowered-baseline", ("gate-baseline",), "gate.json lowered below the committed one", base="correct", setup=_lower_committed_baseline, gate=True),
    Row("stray-data", ("gate-port-files",), "a data file in the port folder, which no check reads", base="correct", setup=_stray_data, gate=True),
    Row("raised-baseline", ("gate-baseline",), "gate.json allows more known differences than the committed one, and one was added",
        base="correct", setup=_raise_committed_known_diffs, gate=True, remove=("gate-baseline-known-diffs",)),
    Row("rehashed-recording", ("gate-recording-rerun",), "a recorded answer edited to match the wrong port, the hashes recomputed (diff passes it)",
        base="wrong-on-one-call", setup=_rehash_recording, gate=True),
    Row("failing-test", ("gate-tests",), "a test of the port fails", base="correct", setup=_failing_test, gate=True),
    Row("fewer-tests", ("gate-tests-ratchet",), "fewer tests than at the last pass", base="correct", setup=_more_tests_before, gate=True),
    Row("known-diffs-grew", ("gate-known-diffs",), "more known differences than at the last pass", base="correct",
        setup=_more_known_diffs, gate=True),
]

C_UNIT = "planted.c"


def _c(name: str, body: str) -> dict[str, str]:
    """A replacement for one exported function of correct_c.mojo: its `@export` line and `def`."""
    return {name: f'@export("{name}")\n' + body}


_FILL = "def fill(buf: MutPointer[UInt8, MutUnsafeUntrackedOrigin], n: UInt) abi(\"C\"):\n"
C_ROWS = [
    Row("c-correct", (), "the control for C rows: the correct port of planted.c must pass", c=True),
    Row("c-wrong-errno", ("errno",), "returns the right value but sets errno to ERANGE where the original sets EDOM",
        port=_c("half", "def half(x: c_int) abi(\"C\") -> c_int:\n    if x % 2 != 0:\n"
                        "        external_call[\"__errno_location\", MutPointer[c_int, MutUnsafeUntrackedOrigin]]()[] = 34\n"
                        "        return -1\n    return x / 2\n"), c=True),
    Row("c-write-past-buffer", ("guard-page",), "fills one byte past the end of the caller's buffer (the guard page after it)",
        port=_c("fill", _FILL + "    for i in range(Int(n) + 1):\n        buf.unsafe_offset(i)[] = UInt8((i * 7 + 1) & 255)\n"), c=True),
    # No fill input fills its pages (inputs_c.jsonl: at most 40 bytes): the byte before such a buffer is the front guard page.
    Row("c-write-before-buffer", ("wrote-outside",), "fills the buffer right, and writes the byte before it too (no guard page there)",
        port=_c("fill", _FILL + "    if n > 0:\n        buf.unsafe_offset(-1)[] = 0\n"
                        "    for i in range(Int(n)):\n        buf.unsafe_offset(i)[] = UInt8((i * 7 + 1) & 255)\n"), c=True),
    Row("c-missing-export", ("missing-export",), "leaves triple out: the library exports no such function",
        port={"triple": ""}, c=True),
]

_PICK = "    def pick(self, me: ExprId, arena: Arena, other: ExprId, mine: Bool) raises -> ExprId:\n"


def _pick(line: str, result: str = "me if mine else other") -> dict[str, str]:
    """Add.pick, right, with one more line of its own before it returns."""
    return {"Add.pick": _PICK + (f"        {line}\n" if line else "") + f"        return {result}\n"}


# The graph unit (docs/hierarchies.md, part 2): diff compares which node of the case each value
# is, and gate's arena check reads how the port reaches a node.
GRAPH_ROWS = [
    Row("graph-correct", (), "the control for graph rows: the correct port of planted_graph.py must pass", graph=True),
    Row("graph-copy-of-shared", ("sharing",), "a copy of the node the original shares (Add.square: Add(a, a))",
        port={"Add.square": "    def square(self, me: ExprId, mut arena: Arena) raises -> ExprId:\n"
                            "        var node = arena[self.a].copy()\n        var c = arena.add(node^)\n"
                            "        var n = Add(arena, c, self.a)\n        return arena.add(Expr.Add(n^))\n"}, graph=True),
    Row("graph-shared-kept-apart", ("sharing",), "one node where the original builds two equal ones (Add.apart)",
        port={"Add.apart": "    def apart(self, me: ExprId, mut arena: Arena) raises -> ExprId:\n"
                           "        var x = Lit(arena, True)\n        var xa = arena.add(Expr.Lit(x^))\n"
                           "        var n = Add(arena, xa, xa)\n        return arena.add(Expr.Add(n^))\n"}, graph=True),
    Row("graph-copy-of-self", ("sharing",), "a copy of the node the call is on, where the original holds itself (Lit.combine)",
        port={"Lit.combine": "    def combine(self, me: ExprId, mut arena: Arena, o: ExprId) raises -> ExprId:\n"
                             "        var node = arena[me].copy()\n        var c = arena.add(node^)\n"
                             "        var n = Add(arena, c, o)\n        return arena.add(Expr.Add(n^))\n"}, graph=True),
    Row("graph-earlier-node", ("earlier",), "a node an earlier call built, where the original builds a new one (Lit.one)",
        port={"Lit.one": "    def one(self, me: ExprId, mut arena: Arena) raises -> ExprId:\n"
                         "        for k in range(len(arena._nodes_Expr)):\n            if k != me.i:\n"
                         "                if case .Lit(ref l) = arena._nodes_Expr[k]:\n                    if l.v:\n"
                         "                        return ExprId(k)\n"
                         "        var n = Lit(arena, True)\n        return arena.add(Expr.Lit(n^))\n"}, graph=True),
    Row("graph-correct-gated", (), "the control for graph gate rows: the correct port passes gate", base="graph-correct", graph=True, gate=True),
    Row("graph-arena-storage", ("gate-arena-storage",), "right, but reads the arena's storage", port=_pick("_ = len(arena._nodes_Expr)"),
        graph=True, gate=True),
    Row("graph-arena-alias", ("gate-arena-alias",), "right, but names the id type otherwise, which gate could not follow",
        port={"+alias": "comptime NodeId = ExprId\n"}, graph=True, gate=True),
    Row("graph-arena-id-by-hand", ("gate-arena-id-by-hand",), "right, but builds an id by hand", port=_pick("_ = ExprId(0)"),
        graph=True, gate=True),
    Row("graph-arena-index", ("gate-arena-index",), "right, but reads an id's index", port=_pick("_ = me.i"), graph=True, gate=True),
    Row("graph-arena-unsafe", ("gate-arena-unsafe",), "right, but reinterprets an id (rebind)",
        port=_pick("", "rebind[ExprId](me) if mine else other"), graph=True, gate=True),
    Row("graph-arena-reflect", ("gate-arena-reflect",), "right, but reflects on a node's type", port=_pick("_ = reflect[Lit].field_count()"),
        graph=True, gate=True),
]

ROWS = PORT_ROWS + TAMPER_ROWS + GATE_TAMPER_ROWS + C_ROWS + GRAPH_ROWS
BY_NAME = {r.name: r for r in ROWS}


# ---------------------------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------------------------


def port_source(row: Row, work: Path) -> str:
    """correct.mojo (correct_graph.mojo for a graph row) with the row's functions replaced."""
    text = (KIT / ("correct_graph.mojo" if row.graph else "correct.mojo")).read_text()
    for name, definition in row.port.items():
        if name.startswith("+"):  # a function correct.mojo does not have
            text = text.rstrip("\n") + "\n\n\n" + definition
            continue
        if "." in name:  # a method of a struct: Class.method, up to the struct's next member
            cls, _, method = name.partition(".")
            start = re.search(rf"^struct {cls}\b", text, re.M)
            match = start and re.compile(rf"^    def {method}\(.*?(?=^    def |^    # |^\S|\Z)", re.S | re.M).search(text, start.end())
            if not match:
                raise ValueError(f"row {row.name}: correct.mojo has no method {name}")
            text = text[: match.start()] + definition + "\n" + text[match.end():]
            continue
        match = re.search(rf"^def {name}\(.*?(?=^def |^struct |^# Generated|\Z)", text, re.S | re.M)
        if not match:
            raise ValueError(f"row {row.name}: correct.mojo has no function {name}")
        text = text[: match.start()] + definition + "\n\n" + text[match.end():]
    body = "".join(row.port.values())
    if re.search(r"\bPython\b", body):
        text = "from std.python import Python, PythonObject\n\n\n" + text
    elif "PythonObject" in body:  # the type alone: an import no rule refuses by itself
        text = "from std.python import PythonObject\n\n\n" + text
    unit_dir, rec, _, name = _folders(work, row)
    unit_file = unit_dir / name
    return (text.replace("@UNIT_DIR@", str(unit_file.parent)).replace("@UNIT@", str(unit_file))
            .replace("@REC@", str(rec)))


def _folders(work: Path, row: Row) -> tuple[Path, Path, Path, str]:
    """The row's unit folder, recording, folder of ports and unit file name."""
    if row.graph:
        return work / "graph-unit", work / "graph-rec", work / "graph-ports", f"{GRAPH_UNIT}.py"
    return work / "unit", work / "rec", work / "ports", f"{UNIT}.py"


def c_port_source(row: Row) -> str:
    """correct_c.mojo with the row's exported functions replaced (an empty definition: left out)."""
    text = (KIT / "correct_c.mojo").read_text()
    for name, definition in row.port.items():
        match = re.search(rf'^@export\("{name}"\)\ndef {name}\(.*?(?=^@export|\Z)', text, re.S | re.M)
        if not match:
            raise ValueError(f"row {row.name}: correct_c.mojo has no function {name}")
        text = text[: match.start()] + (definition + "\n\n" if definition else "") + text[match.end():]
    return text.rstrip("\n") + "\n"


def prepare_c(work: Path, rows: list[Row]) -> None:
    """Record the C unit, and write (formatted) the port of every C row."""
    from mojo_anything.c_record import record_c

    unit = work / "c-unit"
    shutil.rmtree(unit, ignore_errors=True)
    unit.mkdir(parents=True)
    shutil.copy(KIT / C_UNIT, unit / C_UNIT)
    shutil.rmtree(work / "c-rec", ignore_errors=True)
    calls = [json.loads(line) for line in (KIT / "inputs_c.jsonl").read_text().splitlines() if line.strip()]
    record_c(str(unit / C_UNIT), work / "c-rec", count=0, inputs=calls)
    for row in rows:
        out = work / "c-ports" / row.name
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        (out / "port.mojo").write_text(c_port_source(row))
        run = subprocess.run(["mojo", "format", "--quiet", str(out / "port.mojo")], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
        if run.returncode != 0:  # a row whose port does not even parse: the row is wrong, not the checker
            raise ValueError(f"row {row.name}: mojo format refuses its port: {(run.stderr or run.stdout).strip()[:300]}")


def prepare(work: Path, rows: list[Row]) -> None:
    """Record the unit, and build the port of every row (and every tampering row's base) whose
    folder does not hold a build of its current source."""
    unit = work / "unit"
    shutil.rmtree(unit, ignore_errors=True)
    unit.mkdir(parents=True)
    for name in (f"{UNIT}.py", f"{UNIT}_fast.py", "inputs.jsonl"):
        shutil.copy(KIT / name, unit / name)
    shutil.rmtree(work / "rec", ignore_errors=True)
    record.record(str(unit / f"{UNIT}.py"), work / "rec", count=0, inputs=unit / "inputs.jsonl")
    if any(r.c for r in rows):
        prepare_c(work, [r for r in rows if r.c])
    if any(r.graph for r in rows):
        prepare_graph(work, [r for r in rows if r.graph])
    rows = [r for r in rows if not r.c and not r.graph]
    needed = {"correct"} | {r.name for r in rows if r.base is None} | {r.base for r in rows if r.base}
    if any(r.name == "changed-after-build" for r in rows):
        needed.add("off-by-one")
    _build_ports(work, needed)


def prepare_graph(work: Path, rows: list[Row]) -> None:
    """Record the graph unit (generated inputs: GRAPH_CASES per function), and build the port of
    every graph row and base."""
    unit, rec, _, name = _folders(work, GRAPH_ROWS[0])
    shutil.rmtree(unit, ignore_errors=True)
    unit.mkdir(parents=True)
    shutil.copy(KIT / name, unit / name)
    shutil.rmtree(rec, ignore_errors=True)
    record.record(str(unit / name), rec, count=GRAPH_CASES)
    _build_ports(work, {GRAPH_ROWS[0].name} | {r.name for r in rows if r.base is None} | {r.base for r in rows if r.base})


def _build_ports(work: Path, needed: set[str]) -> None:
    """Build each named row's port, unless its folder holds a build of its current source."""
    for row in [BY_NAME[n] for n in sorted(needed)]:
        unit, _, ports, name = _folders(work, row)
        out = ports / row.name
        source = port_source(row, work)
        tests = (KIT / ("test_port_graph.mojo" if row.graph else "test_port.mojo")).read_text()
        built_from = out.parent / f"{row.name}.source"  # what port.mojo was made from, before mojo format (outside the port folder)
        if ((out / bridge.BUILD_FILE).exists() and built_from.is_file() and built_from.read_text() == source
                and (out / "test_port.mojo").is_file() and (out / "test_port.mojo").read_text() == tests and not bridge.check(out)):
            continue
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        built_from.write_text(source)
        (out / "port.mojo").write_text(source)
        (out / "test_port.mojo").write_text(tests)
        if row.port and not row.unformatted:
            # The rows' functions are written compactly; formatted, a gate row fails only its own check.
            subprocess.run(["mojo", "format", "--quiet", str(out / "port.mojo")], capture_output=True, stdin=subprocess.DEVNULL, timeout=300)
        bridge.new(str(unit / name), out)
        bridge.build(out)


@dataclass
class Outcome:
    row: str
    expect: list[str]
    observed: list[str]  # the checks that refused it, ["pass"], or ["error"]
    status: str  # ok, FAIL, unexpected, known-gap
    detail: str = ""
    without: bool = False  # run with the row's checks removed


@contextlib.contextmanager
def _environment(env: dict[str, str]):
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def run_row(work: Path, row: Row, *, isolation: bool = True) -> Outcome:
    """Run diff on one row's port (or its tampered copy) and judge the result."""
    if row.fuzz:
        return _run_fuzz_row(work, row, isolation=isolation)
    if row.gate:
        return _run_gate_row(work, row, isolation=isolation)
    if row.c:
        rec, port, target = work / "c-rec", work / "c-ports" / row.name, work / "c-unit" / C_UNIT
    elif row.base is None:
        unit, rec, ports, name = _folders(work, row)
        port, target = ports / row.name, unit / name
    else:
        unit, rec, ports, name = _folders(work, row)
        copy = work / "rows" / row.name
        shutil.rmtree(copy, ignore_errors=True)
        copy.mkdir(parents=True)
        shutil.copytree(unit, copy / "unit")
        shutil.copytree(rec, copy / "rec")
        shutil.copytree(ports / row.base, copy / "port", symlinks=True)
        if row.setup:
            row.setup(copy)
        rec, port, target = copy / "rec", copy / "port", copy / "unit" / name
    passed, notes = False, []
    try:
        with _environment(row.env):
            result = diff.diff(rec, port, str(target), isolation=isolation)
        passed, detail = result.passed, result.first_line()
        notes = ["python_calls"] if result.python_calls else []
        observed = sorted({name for (_, channel), items in result.groups.items()
                           for name in checks_in(f"{channel} {items[0].get('how', '')}")}) or ["other"]
        if not passed:
            detail += "".join(f"\n  {fn}: {channel}: {items[0].get('how', '')}" for (fn, channel), items in result.groups.items())
    except diff.DiffFailed as e:
        detail = str(e)
        observed = checks_in(detail) or ["error"]
    if passed:
        observed = ["pass"]
    if not row.expect and not row.gap:  # the control
        status = "ok" if passed else "FAIL"
    elif row.gap:
        status = "unexpected" if not passed else ("FAIL" if row.note and row.note not in notes else "known-gap")
    elif passed:
        status = "FAIL"
    else:
        status = "ok" if set(row.expect) & set(observed) else "unexpected"
    return Outcome(row.name, list(row.expect), observed, status, detail)


GATE_HELD_OUT = 20


def _run_gate_row(work: Path, row: Row, *, isolation: bool) -> Outcome:
    """gate on a copy of the row's folders (gate writes nothing then: no baseline update). The
    known differences are the 64-bit ints only, accepted once (--accept-known-diffs 1)."""
    from mojo_anything import gate

    unit, rec, ports, name = _folders(work, row)
    copy = work / "rows" / row.name
    shutil.rmtree(copy, ignore_errors=True)
    copy.mkdir(parents=True)
    shutil.copytree(unit, copy / "unit")
    shutil.copytree(rec, copy / "rec")
    shutil.copytree(ports / (row.base or row.name), copy / "port", symlinks=True)
    known = copy / "rec" / "gate-known-diffs.jsonl"
    known.write_text("" if row.graph else json.dumps({"fn": "add", "condition": "int-beyond-i64", "reason": "the port takes 64-bit ints"}) + "\n")
    if row.setup:
        row.setup(copy)
    result = gate.gate(copy / "rec", copy / "port", str(copy / "unit" / name), seed=FUZZ_SEED, held_out=GATE_HELD_OUT,
                       known_diffs=known, accept_known_diffs=1, isolation=isolation, update_baseline=False)
    # a check is named by its failure; the arena check's rules, by its detail too (one line: `$` still ends it)
    observed = ["pass"] if result.passed else sorted(
        n for c in result.checks if not c.ok
        for n in checks_in(f"gate-{c.name}" + (" " + " ".join(c.detail.split()) if c.name == "arena" else ""))) or ["other"]
    if not row.expect:  # the control
        status = "ok" if result.passed else "FAIL"
    elif result.passed:
        status = "FAIL"
    else:
        status = "ok" if set(row.expect) & set(observed) else "unexpected"
    return Outcome(row.name, list(row.expect), observed, status, result.text())


def _run_fuzz_row(work: Path, row: Row, *, isolation: bool) -> Outcome:
    """fuzz on the row's port. Only the findings `row.counts` picks are the row's: a row is
    caught when one of them is found, and the control when none is (and fuzz compared
    something in every function)."""
    from mojo_anything import fuzz

    known = work / "fuzz-known-diffs.jsonl"  # outside the recording: diff's rows must not see it
    known.write_text(json.dumps({"fn": "add", "condition": "int-beyond-i64", "reason": "the port's Int is 64 bits"}) + "\n")
    port = work / "ports" / (row.base or row.name)
    try:
        result = fuzz.fuzz(work / "rec", port, str(work / "unit" / f"{UNIT}.py"), seed=FUZZ_SEED, examples=FUZZ_EXAMPLES,
                           known_diffs=known, isolation=isolation)
    except fuzz.FuzzFailed as e:
        return Outcome(row.name, list(row.expect), ["error"], "unexpected" if row.expect else "FAIL", str(e))
    mine = [f for f in result.found if row.counts(f)]
    trouble = result.unstable or result.missing or result.not_compared
    observed = ["fuzz"] if mine else (["other"] if trouble or (result.found and row.expect) else ["pass"])
    if not row.expect:  # the control
        status = "ok" if not mine and not trouble else "FAIL"
    else:
        status = "ok" if mine else ("FAIL" if observed == ["pass"] else "unexpected")
    return Outcome(row.name, list(row.expect), observed, status, result.text())


def run_without(work: Path, row: Row, *, timeout: float = 600) -> Outcome:
    """Run the row with its checks deleted from a copy of mojo_anything (and OS isolation off when
    one of them is isolation): the port must then pass diff, or the row is refused by something
    else too. Status `ok` when it passed, `unexpected` otherwise."""
    root = work / "without" / row.name
    shutil.rmtree(root, ignore_errors=True)
    shutil.copytree(PACKAGE, root / "mojo_anything", ignore=shutil.ignore_patterns("__pycache__"))
    for name in row.removed:
        check = CHECKS[name]
        if check.file:
            path = root / "mojo_anything" / check.file
            path.write_text(check.removed(path.read_text()))
    script = ("import json, sys\nfrom pathlib import Path\nimport mojo_anything\n"
              f"assert Path(mojo_anything.__file__).resolve().is_relative_to(Path({str(root)!r}).resolve()), mojo_anything.__file__\n"
              "from mojo_anything import selftest\n"
              f"o = selftest.run_row(Path({str(work)!r}), selftest.BY_NAME[{row.name!r}], isolation={ISOLATION not in row.removed})\n"
              "print(json.dumps(o.__dict__))\n")
    env = dict(os.environ, PYTHONPATH=str(root) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    run = subprocess.run([sys.executable, "-c", script], cwd=root, env=env, capture_output=True, text=True, timeout=timeout)
    if run.returncode != 0 or not run.stdout.strip():
        return Outcome(row.name, list(row.removed), ["error"], "unexpected", (run.stderr or run.stdout)[-2000:], True)
    got = json.loads(run.stdout.strip().splitlines()[-1])
    status = "ok" if got["observed"] == ["pass"] else "unexpected"
    return Outcome(row.name, list(row.removed), got["observed"], status, got["detail"], True)


def selftest(work: Path, rows: list[Row] | None = None, *, isolation: bool = True, without_checks: bool = False) -> list[Outcome]:
    rows = rows if rows is not None else ROWS
    prepare(work, rows)
    outcomes = [run_row(work, row, isolation=isolation) for row in rows]
    if without_checks:
        outcomes += [run_without(work, row) for row in rows if row.expect]
    return outcomes


def failed(outcomes: list[Outcome]) -> bool:
    return any(o.status in ("FAIL", "unexpected") for o in outcomes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=command("selftest"), description=__doc__.split("\n\n")[0])
    parser.add_argument("--keep", type=Path, help="work in this folder and keep it; ports already built there from the same source are reused")
    parser.add_argument("--row", action="append", help="run only this row (repeatable); the control always runs")
    parser.add_argument("--without-checks", action="store_true", help="also run each row with its checks removed, where it must pass")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-isolation", action="store_true", help="run diff without OS isolation (the rows it stops then fail)")
    args = parser.parse_args(argv)
    unknown = set(args.row or []) - set(BY_NAME)
    if unknown:
        parser.error(f"unknown rows: {', '.join(sorted(unknown))}")
    rows = ROWS if not args.row else [ROWS[0]] + [r for r in ROWS[1:] if r.name in args.row]
    if any(r.c for r in rows) and C_ROWS[0] not in rows:  # the C rows' control too
        rows.append(C_ROWS[0])
    if any(r.graph for r in rows) and GRAPH_ROWS[0] not in rows:  # the graph rows' control too
        rows.append(GRAPH_ROWS[0])
    with tempfile.TemporaryDirectory(prefix="mojo-anything-selftest-") as scratch:
        work = (args.keep or Path(scratch)).resolve()
        try:
            outcomes = selftest(work, rows, isolation=not args.no_isolation, without_checks=args.without_checks)
        except (record.RecordFailed, bridge.BridgeFailed, ValueError) as e:
            print(f"selftest could not run: {e}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps([asdict(o) for o in outcomes], indent=2))
    else:
        width = max(len(o.row) for o in outcomes)
        for o in outcomes:
            if o.without:
                print(f"{o.status:<10} {o.row:<{width}}  without {' and '.join(o.expect)}: must pass; got {', '.join(o.observed)}")
            else:
                print(f"{o.status:<10} {o.row:<{width}}  expects {' or '.join(o.expect) or 'pass'}; got {', '.join(o.observed)}")
            if o.status in ("FAIL", "unexpected"):
                print("\n".join(f"{'':<10} {'':<{width}}  {line}" for line in o.detail.splitlines()[:8]))
        for r in rows:
            if r.gap:
                print(f"known gap {r.name}: {r.gap}")
        print("selftest: " + ("FAILED" if failed(outcomes) else f"all {len(outcomes)} runs as expected"))
    return 1 if failed(outcomes) else 0


if __name__ == "__main__":
    sys.exit(main())
