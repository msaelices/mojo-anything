"""gate: the definition of done. Uses selftest's kit (a unit, its correct port with tests);
builds ports with mojo. The planted violations, each refused by its own check, are selftest's
gate rows (tests/test_selftest.py); these test the gate's own behavior."""

import json
import random
import shutil

import pytest
from pathlib import Path

from mojo_anything import bridge, gate, selftest
from mojo_anything.cases import Case

SEED = 20261203


@pytest.fixture(scope="module")
def kit(tmp_path_factory):
    work = tmp_path_factory.mktemp("gate")
    selftest.prepare(work, [selftest.BY_NAME["correct"], selftest.BY_NAME["undeclared-python-call"]])
    return work


@pytest.fixture
def copy(kit, tmp_path):
    for name in ("unit", "rec"):
        shutil.copytree(kit / name, tmp_path / name)
    for name in ("correct", "undeclared-python-call"):
        shutil.copytree(kit / "ports" / name, tmp_path / "ports" / name)
    (tmp_path / "rec" / "known-diffs.jsonl").write_text(
        json.dumps({"fn": "add", "condition": "int-beyond-i64", "reason": "the port takes 64-bit ints"}) + "\n")
    return tmp_path


def _gate(copy, port="correct", **kw):
    kw.setdefault("held_out", 15)
    return gate.gate(copy / "rec", copy / "ports" / port, str(copy / "unit" / "planted.py"), seed=SEED, **kw)


def test_the_correct_port_passes_and_sets_the_baseline(copy):
    first = _gate(copy, accept_known_diffs=1)
    assert first.passed, first.text()
    assert first.updated and json.loads((copy / "rec" / gate.BASELINE_FILE).read_text())["tests"] == 2
    assert "no gate.json yet" in first.first_line() and "--accept-known-diffs 1" in first.first_line()
    assert {c.name for c in first.checks} == {"baseline", "recording", "recorded", "recording-pinned", "recording-rerun", "known-diffs", "held-out-fresh",
                                              "held-out-near", "format", "build-warnings", "tests", "tests-ratchet", "stubs", "class-fields", "python-calls",
                                              "port-files", "literals", "recording-mention", "original-mention", "self-contained", "self-contained-run"}
    assert json.loads((copy / "rec" / gate.BASELINE_FILE).read_text())["recording"]["recorded"] == 33  # 16 calls of functions, 8 on Words, 9 on Shape and Square
    # With the baseline, the one known difference no longer needs the flag.
    second = _gate(copy)
    assert second.passed and "no gate.json yet" not in second.first_line(), second.text()


def test_a_new_known_difference_needs_the_users_flag(copy):
    failed = _gate(copy)
    assert failed.failed == ["known-diffs"] and "--accept-known-diffs" in failed.text()


def test_a_declared_call_into_python_passes_and_is_on_the_first_line(copy):
    port = copy / "ports" / "undeclared-python-call"
    calls = json.loads((port / bridge.BUILD_FILE).read_text())["python_calls"]
    sites = [gate._call_site(c) for c in calls]
    (port / gate.DECLARED_FILE).write_text("".join(json.dumps({"file": f, "call": c, "reason": "test"}) + "\n" for f, c in sites))
    bridge.build(port)
    result = _gate(copy, "undeclared-python-call", accept_known_diffs=1)
    assert result.passed, result.text()
    assert f"{len(calls)} declared calls into Python" in result.first_line()
    # A declaration needs a reason.
    (port / gate.DECLARED_FILE).write_text(json.dumps({"file": sites[0][0], "call": sites[0][1], "reason": " "}) + "\n")
    bridge.build(port)
    assert "python-calls" in _gate(copy, "undeclared-python-call", accept_known_diffs=1).failed


def test_a_literal_escape_needs_a_reason_and_is_counted(copy):
    port = copy / "ports" / "correct"
    text = (port / "port.mojo").read_text()
    shout = 'return s.upper() + "!"'
    (port / "port.mojo").write_text(text.replace(shout, 'if s == "hey":\n        return "HEY!"  # gate: literal: the greeting the spec names\n    ' + shout))
    bridge.build(port)
    result = _gate(copy, accept_known_diffs=1)
    assert result.passed and "1 literal let through by `# gate: literal`" in result.first_line(), result.text()
    (port / "port.mojo").write_text(text.replace(shout, 'if s == "hey":\n        return "HEY!"  # gate: literal\n    ' + shout))
    bridge.build(port)
    assert "literals" in _gate(copy, accept_known_diffs=1).failed


def test_a_port_importing_a_test_file_is_refused(copy):
    port = copy / "ports" / "correct"
    (port / "test_table.mojo").write_text('comptime GREETING = "HEY!"\n')
    (port / "port.mojo").write_text("from test_table import GREETING\n\n\n" + (port / "port.mojo").read_text())
    bridge.build(port)
    result = _gate(copy, accept_known_diffs=1)
    assert "literals" in result.failed and "imports a test file" in result.text()


def test_a_stale_recording_stops_the_gate_at_the_first_check(copy):
    path = copy / "unit" / "planted.py"
    path.write_text(path.read_text() + "\n# changed\n")
    result = _gate(copy, accept_known_diffs=1)
    assert [c.name for c in result.checks] == ["baseline", "recording"] and not result.passed
    assert "could not run" in result.checks[1].detail and "the recording cannot be trusted" in result.checks[1].detail


def test_a_check_that_cannot_run_fails(copy):
    result = _gate(copy, accept_known_diffs=1, mojo="/nonexistent/mojo")
    for name in ("format", "tests"):
        check = next(c for c in result.checks if c.name == name)
        assert not check.ok and "could not run" in check.detail
    assert not result.passed and not result.updated


def test_a_broken_baseline_fails(copy):
    (copy / "rec" / gate.BASELINE_FILE).write_text('{"tests": "many"}')
    result = _gate(copy)
    assert result.failed == ["baseline"]


def test_comments_may_name_the_original_and_the_recording(copy):
    port = copy / "ports" / "correct"
    (port / "port.mojo").write_text("# A port of planted.py, checked against its cases.jsonl.\n" + (port / "port.mojo").read_text())
    bridge.build(port)
    result = _gate(copy, accept_known_diffs=1)
    assert result.passed, result.text()


def test_numbers_compare_by_magnitude_in_any_spelling():
    text = "def f() -> Int:\n    return -150\n\n\ndef g() -> Int:\n    return 0x96 + 1_500\n"
    assert [(n, v) for n, _, v in gate.numeric_literals(text)] == [(2, 150), (6, 150), (6, 1500)]


def test_a_recording_appended_to_by_fuzz_stays_pinned(copy):
    first = _gate(copy, accept_known_diffs=1)
    assert first.passed
    from mojo_anything.cases import append_fuzz_cases

    append_fuzz_cases(copy / "rec", [Case.returned("add", [7, 8], {}, 15, args_after=[7, 8], kwargs_after={}, src="fuzz")])
    assert _gate(copy).passed  # cases only added: still the pinned recording
    (copy / "rec" / "cases.jsonl").write_text((copy / "rec" / "cases.jsonl").read_text())  # unchanged rewrite is fine
    assert _gate(copy).passed


def test_near_calls_change_one_argument_and_keep_its_type():
    cases = [Case("f", [3, "ab", [1.0, 2.0]], {"flag": True}, [], {}), Case("g", [], {}, [], {})]
    calls = gate.near_calls(cases, 1)
    assert gate.near_calls(cases, 1) == calls  # seeded
    assert len(calls) == 1 and calls[0][0] == "f"
    from mojo_anything.cases import decode_value

    args = [decode_value(a) for a in calls[0][1]]
    kwargs = {k: decode_value(v) for k, v in calls[0][2].items()}
    changed = [a != b for a, b in zip(args, cases[0].args)] + [kwargs["flag"] != True]  # noqa: E712
    assert sum(changed) == 1 and [type(a) for a in args] == [int, str, list] and type(kwargs["flag"]) is bool
    rng = random.Random(0)
    assert gate.nudge((1, "a"), rng)[1].__class__ is tuple and len(gate.nudge((1, "a"), rng)[1]) == 2  # a tuple keeps its shape


def test_cli_exit_codes_and_held_out_cannot_be_off(copy, capsys):
    args = [str(copy / "rec"), str(copy / "ports" / "correct"), "--target", str(copy / "unit" / "planted.py"), "--seed", "1", "--held-out", "10"]
    assert gate.main(args + ["--json"]) == 1  # the known difference, without the flag
    data = json.loads(capsys.readouterr().out)
    assert data["verdict"] == "fail" and [c["name"] for c in data["checks"] if not c["ok"]] == ["known-diffs"]
    assert gate.main(args + ["--accept-known-diffs", "1"]) == 0
    assert capsys.readouterr().out.startswith("gate: PASS")
    assert gate.main(args[:-1] + ["0"]) == 1  # held-out inputs cannot be turned off


def test_every_module_of_an_import_statement_is_read_for_test_files(tmp_path):
    from mojo_anything import gate as gate_module

    code = "import std.math, test_up\nfrom std import (\n    test_down,\n)\nimport std.os, \\\n    test_side\n"
    found = [(m.group(0), code.count("\n", 0, m.start()) + 1) for m in gate_module.IMPORT_STATEMENT.finditer(code)]
    assert [line for _, line in found] == [1, 2, 5] and "test_down" in found[1][0] and "test_side" in found[2][0]


def test_a_failing_test_is_counted_and_named(tmp_path):
    """TestSuite ends the run with an error when a test fails, before gate's end marker: gate
    reports the suite's counts and the failing test, not "0 passed, the run did not finish"."""
    port = tmp_path / "port"
    port.mkdir()
    (port / "test_two.mojo").write_text(
        "from std.testing import TestSuite, assert_equal\n\n\n"
        "def test_good() raises:\n    assert_equal(1, 1)\n\n\n"
        "def test_bad() raises:\n    assert_equal(1, 2)\n\n\n"
        "def main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n")
    got = gate.run_tests(port)
    assert (got["tests"], got["passed"], got["failed"]) == (2, 1, 1)
    (failure,) = got["failures"]
    assert failure.startswith("test_two.mojo: 1 of 2 failed: test_bad") and "AssertionError" in failure, failure


def test_a_port_test_imports_its_runtime_and_not_mojo_anything(tmp_path, monkeypatch):
    """A port using python_call imports its own copy of the runtime: its tests find it, and do not
    find mojo-anything, even when the PYTHONPATH gate inherits holds it (the port ships without it)."""
    root = str(Path(gate.__file__).resolve().parent.parent)
    monkeypatch.setenv("PYTHONPATH", root)
    port = tmp_path / "port"
    port.mkdir()
    shutil.copy(bridge.RUNTIME_SOURCE, port / "_mojo_kept_rt.py")
    (port / "test_kept.mojo").write_text(
        "from std.python import Python\nfrom std.testing import TestSuite, assert_equal, assert_true\n\n\n"
        "def test_kept() raises:\n"
        '    var rt = Python.import_module("_mojo_kept_rt")\n'
        '    var operator = Python.import_module("operator")\n'
        "    assert_equal(Int(py=rt.python_call(operator.add, 1, 2)), 3)\n"
        '    assert_true(Python.import_module("importlib.util").find_spec("mojo_anything") is None)\n\n\n'
        "def main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n")
    got = gate.run_tests(port, timeout=600)
    assert (got["tests"], got["passed"]) == (1, 1), got


def test_a_fake_failing_summary_is_not_reported_as_counts(tmp_path):
    """A test printing a failing run of tests the file does not define, then exiting, gets the old
    message: gate repeats only counts that match the file's own tests."""
    port = tmp_path / "port"
    port.mkdir()
    (port / "test_one.mojo").write_text(
        "from std.sys import exit\nfrom std.testing import TestSuite\n\n\n"
        "def test_one() raises:\n"
        '    print("    FAIL [ 0.0 ] test_flaky_network")\n'
        '    print("Summary [ 0.0 ] 500 tests run: 499 passed , 1 failed , 0 skipped")\n'
        "    exit(1)\n\n\n"
        "def main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n")
    got = gate.run_tests(port)
    assert got["passed"] == 0 and "did not finish" in got["failures"][0], got


def _alone_port(tmp_path, body: str) -> Path:
    port = tmp_path / "alone"
    port.mkdir()
    (port / bridge.BRIDGE_FILE).write_text(json.dumps({"module": "m"}))
    (port / "m_port.py").write_text(body)
    return port


@pytest.mark.parametrize(("body", "recorded", "refused"), [
    ("def f(n):\n    return 'x' * n\n", "x" * 200_000, None),  # beyond a pipe's buffer: no deadlock
    ("def f(n):\n    return ('x',)\n", "x", "gives a value of another type (tuple) on its own"),  # recorded plain
    ("def f(n):\n    return -0.0\n", 0.0, "not what was recorded"),
    ("def f(n):\n    try:\n        import mojo_anything\n    except ImportError:\n        pass\n    return 'x' * n\n", "x" * 3, "looks for mojo_anything"),
])
def test_the_standalone_run_compares_each_call_with_the_recording(tmp_path, body, recorded, refused):
    port = _alone_port(tmp_path, body)
    n = len(recorded) if isinstance(recorded, str) else 1
    case = Case.returned("f", [n], {}, recorded, args_after=[n], kwargs_after={})
    got = gate.loads_alone(port, gate.alone_calls([case]), timeout=60)
    assert (got is None) if refused is None else (refused in (got or "")), got


def test_the_standalone_run_takes_a_port_folder_given_relative_to_the_working_directory(tmp_path, monkeypatch):
    port = _alone_port(tmp_path, "def f(n):\n    return n\n")
    monkeypatch.chdir(tmp_path)
    case = Case.returned("f", [1], {}, 1, args_after=[1], kwargs_after={})
    assert gate.loads_alone(Path("alone"), gate.alone_calls([case]), timeout=60) is None


ACC = '''class Acc:
    def __init__(self, n: int) -> None:
        self.n: int = n

    def pick(self, other: "Acc", k: int) -> "Acc":
        if k != 0:
            return other  # the caller's own instance: only on what the recording never tries
        return Acc(other.n)

    def take(self, other: "Acc", k: int) -> None:
        if k != 0:
            o = other
            o.n = 0  # changes the caller's instance: only on what the recording never tries
'''
ACC_PORT = '''struct Acc(Copyable, Movable, Writable):
    var n: Int

    def __init__(out self, n: Int) raises:
        self.n = n

    def __init__(out self, *, from_state: FromState, var n: Int):
        self.n = n

    def pick(mut self, other: Acc, k: Int) raises -> Acc:
        return Acc(other.n)

    def take(mut self, other: Acc, k: Int) raises:
        pass

    def write_to(self, mut writer: Some[Writer]):
        writer.write("Acc")
'''


def test_held_out_inputs_where_the_original_shares_an_instance_fail_the_gate(tmp_path):
    from mojo_anything import record

    unit = tmp_path / "acc.py"
    unit.write_text(ACC)
    bridge.new(str(unit), tmp_path / "port")
    stub = (tmp_path / "port" / "port.mojo").read_text()
    (tmp_path / "port" / "port.mojo").write_text(stub[: stub.index("struct Acc(")] + ACC_PORT)
    bridge.build(tmp_path / "port")
    seq = {"seq": {"cls": "Acc", "init": [[1], {}],
                   "steps": [["pick", [{"$new": ["Acc", [2], {}]}, 0], {}], ["take", [{"$new": ["Acc", [3], {}]}, 0], {}]]}}
    (tmp_path / "inputs.jsonl").write_text(json.dumps(seq) + "\n")
    record.record(str(unit), tmp_path / "rec", inputs=tmp_path / "inputs.jsonl", count=0)  # only k = 0
    (tmp_path / "rec" / "known-diffs.jsonl").write_text("".join(
        json.dumps({"fn": fn, "condition": "int-beyond-i64", "reason": "64-bit ints"}) + "\n" for fn in ("Acc.__init__", "Acc.pick", "Acc.take")))
    result = gate.gate(tmp_path / "rec", tmp_path / "port", str(unit), seed=1, update_baseline=False)
    checks = {c.name: c for c in result.checks}
    assert not result.passed
    for name in ("held-out-fresh", "held-out-near"):
        check = checks[name]
        assert not check.ok, (name, check.detail)
        assert "returns an instance it was given" in check.detail and "changes an instance passed to it" in check.detail, (name, check.detail)
        assert "cannot be ported as is" in check.fix, (name, check.fix)


def test_a_function_bridged_and_not_recorded_fails_the_gate(tmp_path):
    """#155: diff and fuzz only run recorded names, so a bridged one never recorded is never run."""
    from mojo_anything import record

    unit = tmp_path / "two.py"
    unit.write_text("def f(s: str) -> str:\n    return s + \"!\"\n\n\ndef g(s: str) -> str:\n    return s + s\n")
    bridge.new(str(unit), tmp_path / "port")
    port = (tmp_path / "port" / "port.mojo").read_text()
    port = port.replace('raise Error("NotImplementedError: f is not ported yet")', 'return s + "!"')
    port = port.replace('raise Error("NotImplementedError: g is not ported yet")', "return s")  # wrong, and never recorded
    (tmp_path / "port" / "port.mojo").write_text(port)
    bridge.build(tmp_path / "port")
    record.record(str(unit), tmp_path / "rec", functions=["f"])
    result = gate.gate(tmp_path / "rec", tmp_path / "port", str(unit), seed=1, update_baseline=False)
    checks = {c.name: c for c in result.checks}
    assert {c.name for c in result.checks if not c.ok} == {"recorded", "tests"}, result.text()  # tests: the port has none
    assert checks["recorded"].detail == "bridged but not recorded: g", checks["recorded"].detail
    assert checks["held-out-fresh"].ok  # what the check is for: fuzz does not reach g


# ---------------------------------------------------------------------------------------------
# Classes whose fields hold instances: recording@4 and the arena (docs/hierarchies.md, part 2)
# ---------------------------------------------------------------------------------------------


def test_near_calls_of_a_numbered_case_keep_the_nodes_self_and_the_arguments_share():
    from mojo_anything.cases import Obj

    lit = Obj.of("m.Lit", {"v": True})
    case = Case("Add.pick", [lit, False], {}, [], {}, self_={"a": lit, "b": lit}, self_after={"a": lit, "b": lit})
    case.numbered = True
    (fn, args, kwargs, self_), = gate.near_calls([case], 1)
    # Encoded as one case, self first: the argument is self's node again, not a copy of it.
    assert (fn, self_, args, kwargs) == ("Add.pick", {"a": {"$obj": ["m.Lit", {"v": True}, 0]}, "b": {"$ref": 0}}, [{"$ref": 0}, True], {})


def _arena_port(tmp_path, body: str, ids=("ExprId",)) -> Path:
    """A port folder holding only what the arena check reads: bridge.json's classes, each with its
    node type, and port.mojo, the block bridge generates first."""
    from mojo_anything import bridge_classes

    port = tmp_path / "port"
    port.mkdir()
    # One hierarchy per id: its root (`Expr` for ExprId, its union, the root's struct `Expr_`)
    # and, for ExprId, the cases Lit and Add.
    classes = {node.removesuffix("Id"): {"base": None, "node": node} for node in ids}
    if "ExprId" in ids:
        classes |= {"Lit": {"base": "Expr", "node": "ExprId"}, "Add": {"base": "Expr", "node": "ExprId"}}
    (port / bridge.BRIDGE_FILE).write_text(json.dumps({"module": "m", "functions": {}, "classes": classes}))
    roots = [(node, node.removesuffix("Id"), node.removesuffix("Id")) for node in ids]
    (port / bridge.PORT_FILE).write_text(bridge_classes.arena_stub(roots) + "\n\n" + body)
    return port


_GOOD = ("def eval(me: ExprId, arena: Arena) raises -> Int:\n"
         "    # arena._nodes_Expr and ExprId(0) in a comment are fine\n"
         "    var s = \"_nodes_Expr ExprId(1) x.i\"\n"
         "    ref node = arena[me]\n"
         "    return node.eval(me, arena)\n\n\n"
         "def build(mut arena: Arena) raises -> ExprId:\n"
         "    var a: ExprId = arena.add(Expr(1))\n"
         "    var xs = List[ExprId]()\n"
         "    xs.append(a)\n"
         "    return arena.add(Expr(xs[0] == a))\n")


def test_a_port_reaching_nodes_only_through_the_arena_passes_the_arena_check(tmp_path):
    assert gate.arena_misuse(_arena_port(tmp_path, _GOOD)) == []


def test_a_port_without_classes_holding_instances_has_no_arena_check(tmp_path):
    port = tmp_path / "port"
    port.mkdir()
    (port / bridge.BRIDGE_FILE).write_text(json.dumps({"module": "m", "functions": {}, "classes": {"Box": {}}}))
    (port / bridge.PORT_FILE).write_text("def f(x: Int) -> Int:\n    return x.i\n")
    assert gate.arena_misuse(port) is None


@pytest.mark.parametrize(("body", "why"), [
    ("def f(arena: Arena) -> Int:\n    return len(arena._nodes_Expr)\n", "reads the arena's storage"),
    ("def f(arena: Arena) -> ExprId:\n    return ExprId(3)\n", "builds an id (ExprId) by hand"),
    ("def f(arena: Arena) -> ExprId:\n    return ExprId(i=3)\n", "builds an id (ExprId) by hand"),
    # Another name for an id type or the arena: the rules follow names, so none is allowed.
    ("from port import ExprId as E\n\n\ndef f() -> E:\n    return E(1)\n", "names an id type or the arena otherwise"),
    ("from port import (\n    Arena as A,\n)\n", "names an id type or the arena otherwise"),
    ("comptime A = Arena\n\n\ndef f(me: ExprId, a: A) -> Int:\n    var p = Pointer(to=a[me])\n    return 0\n",
     "names an id type or the arena otherwise"),
    ("comptime Mk = ExprId\n", "names an id type or the arena otherwise"),
    ("comptime Mk: AnyType = ExprId\n", "names an id type or the arena otherwise"),
    ("def f(me: ExprId) -> Int:\n    return me.i\n", "reads an id's index"),
    ("def f(me: ExprId, arena: Arena) -> Int:\n    var p = Pointer(to=arena[me])\n    return 0\n", "takes a pointer"),
    # Split over lines by mojo format: one statement.
    ("def f(me: ExprId, arena: Arena) -> Int:\n    var p = Pointer(\n        to=arena[me]\n    )\n    return 0\n", "takes a pointer"),
    # Through a reference bound to a node, under another name for the arena.
    ("def f(me: ExprId, nodes: Arena) -> Int:\n    ref n = nodes[me]\n    var p = Pointer(to=n)\n    return 0\n", "takes a pointer"),
    ("def f(k: Int) -> ExprId:\n    return rebind[ExprId](k)\n", "reinterprets"),
    ("def f(me: ExprId, arena: Arena):\n    var m = arena[me].unsafe_mut_cast[True]()\n", "casts an origin"),
    # No pointer at all in a graph port: through a helper given a node (`ref` or not), a node
    # struct's own method, a generic helper, a closure, a `ref[_] self` (review of #169).
    ("def g(ref n: Expr) -> Int:\n    var p = Pointer(to=n)\n    return 0\n\n\n"
     "def f(me: ExprId, a: Arena) -> Int:\n    return g(a[me])\n", "takes a pointer"),
    ("def g(n: Lit) -> Int:\n    return Int(UnsafePointer(to=n))\n", "takes a pointer"),
    ("struct Lit(Copyable, Movable):\n    var v: Bool\n\n    def addr(self) -> Int:\n        var p = Pointer(to=self)\n        return 0\n",
     "takes a pointer"),
    ("def g[T: AnyType](ref x: T) -> Int:\n    var p = Pointer(to=x)\n    return 0\n", "takes a pointer"),
    ("def f(ref n: Expr) -> Int:\n    def inner() {ref n} -> Int:\n        var p = Pointer(to=n)\n        return 0\n\n    return inner()\n",
     "takes a pointer"),
    ("struct Lit(Copyable, Movable):\n    var v: Bool\n\n    def addr(ref[_] self) -> Int:\n        var p = Pointer(to=self)\n        return 0\n",
     "takes a pointer"),
    ("def f(x: Int) -> Int:\n    return rebind[Int](x)\n", "reinterprets"),
    # A parametric alias of an id type, and an alias naming it inside its value.
    ("comptime Mk[T: AnyType] = ExprId\n\n\ndef f() -> ExprId:\n    return Mk[Int](1)\n", "names an id type or the arena otherwise"),
    ("comptime Ids = List[ExprId]\n", "names an id type or the arena otherwise"),
    # Reflection writes the storage or reads an index by field number; raw MLIR is below the rules.
    ("def f(me: ExprId, mut arena: Arena):\n    ref store = reflect[Arena].field_ref[0](arena)\n    store[0] = Expr(99)\n", "reflects"),
    ("def f(me: ExprId) -> Int:\n    return reflect[ExprId].field_ref[0](me)\n", "reflects"),
    ("def g[T: AnyType](ref x: T) -> Int:\n    return Int(reflect[T].field_ref[0](x))\n", "reflects"),
    ("from std.reflection import Reflected\n", "reflects"),
    ("def f(x: Int) -> Int:\n    return __mlir_op.`pop.cast`(x)\n", "reflects"),
])
def test_the_arena_check_refuses_each_way_past_arena_id_and_add(tmp_path, body, why):
    found = gate.arena_misuse(_arena_port(tmp_path, body))
    assert found and why in " ".join(found) and all(f.startswith("port.mojo:") for f in found), found


def test_the_arena_check_passes_names_that_only_look_unsafe(tmp_path):
    body = ("def f(me: ExprId, a: Arena) -> Bool:\n    ref n = a[me]\n    return True\n\n\n"
            # A parameter and a variable named like a pointer, and a comptime of no id type.
            "def g(me: ExprId, data_ptr: Int) -> Int:\n    var my_ptr = data_ptr\n    return my_ptr\n\n\n"
            "comptime N = 3\n")
    assert gate.arena_misuse(_arena_port(tmp_path, body)) == []


def test_the_arena_check_reads_every_own_mojo_file_and_names_its_line(tmp_path):
    port = _arena_port(tmp_path, _GOOD)
    (port / "helpers.mojo").write_text("from port import ExprId\n\n\ndef forge() -> ExprId:\n    return ExprId(0)\n")
    assert gate.arena_misuse(port) == ["helpers.mojo:5: builds an id (ExprId) by hand: return ExprId(0)"]


def test_gate_runs_every_check_on_a_recording_of_graph_classes(graph_kit, monkeypatch):
    root, target = graph_kit
    monkeypatch.setattr(bridge, "GRAPH_BINDINGS", True)
    result = gate.gate(root / "rec", root / "port", target, seed=SEED, held_out=10, update_baseline=False)
    checks = {c.name: c for c in result.checks}
    assert result.failed == ["tests"], result.text()  # the kit's port has no tests of its own
    for name in ("recording", "recording-rerun", "held-out-fresh", "held-out-near", "arena"):
        assert checks[name].ok, result.text()
    assert "near-recorded calls compared" in checks["held-out-near"].detail


def test_gate_refuses_a_port_reaching_past_the_arena(graph_kit, monkeypatch):
    root, target = graph_kit
    monkeypatch.setattr(bridge, "GRAPH_BINDINGS", True)
    result = gate.gate(root / "rec", root / "wrong", target, seed=SEED, held_out=10, update_baseline=False)
    arena = next(c for c in result.checks if c.name == "arena")
    assert not arena.ok and "reads the arena's storage" in arena.detail and "builds an id (ExprId) by hand" in arena.detail, result.text()
    assert "arena" in result.failed, result.failed
