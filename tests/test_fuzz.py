"""fuzz: fresh inputs through the original and the port. Uses selftest's kit (a unit, its correct
port, and rows of wrong ones); builds ports with mojo."""

import json
import shutil
from pathlib import Path

import pytest

from mojo_anything import bridge, fuzz, record, selftest
from mojo_anything.cases import BACKUP_SUFFIX, CASES_FILE, SIDECAR_FILE, decode_value, read_recording
from mojo_anything.diff import diff

# Right for every recorded input (small ints), wrong once a sum leaves 32 bits.
INT32 = selftest.Row("int32", ("value",), "adds in 32 bits",
                     port={"add": f"def {selftest.SIGNATURES['add']}:\n    return Int(Int32(a) + Int32(b))\n"})
SEED = 20261203
GRAPH_SHARE = Path(__file__).parent / "fixtures" / "hierarchies" / "graph_share.py"


@pytest.fixture(scope="module")
def kit(tmp_path_factory):
    work = tmp_path_factory.mktemp("fuzz")
    selftest.prepare(work, [selftest.BY_NAME["correct"]])
    out = work / "ports" / "int32"
    out.mkdir(parents=True)
    (out / "port.mojo").write_text(selftest.port_source(INT32, work))
    bridge.new(str(work / "unit" / "planted.py"), out)
    bridge.build(out)
    return work


@pytest.fixture
def rec(kit, tmp_path):
    shutil.copytree(kit / "rec", tmp_path / "rec")
    return tmp_path / "rec"


def _known_i64(rec):
    # The port's Int is 64 bits: ints beyond are a known difference, so only the 32-bit bug shows.
    (rec / "known-diffs.jsonl").write_text(json.dumps({"fn": "add", "condition": "int-beyond-i64", "reason": "64-bit ints"}) + "\n")


def test_the_correct_port_passes_and_the_seed_is_printed(kit, rec):
    _known_i64(rec)
    result = fuzz.fuzz(rec, kit / "ports" / "correct", str(kit / "unit" / "planted.py"), seed=SEED, examples=60)
    assert result.passed, result.text()
    assert all(n > 0 for n in result.compared.values()) and set(result.compared) == {
        "add", "greet", "scale", "safe_div", "shout", "Words.__init__", "Words.add", "Words.loud", "Words.__eq__", "mask", "invert",
        "Shape.__init__", "Shape.label", "Shape.grown", "Shape.kind", "Square.__init__", "Square.label", "Square.grown", "Square.kind"}
    assert result.text().startswith(f"fuzz: seed {SEED},")


def test_a_port_wrong_only_beyond_the_recorded_inputs_is_caught_on_a_fixed_seed(kit, rec):
    _known_i64(rec)
    unit = str(kit / "unit" / "planted.py")
    assert diff(rec, kit / "ports" / "int32", unit).passed  # the recording does not cover it
    results = [fuzz.fuzz(rec, kit / "ports" / "int32", unit, seed=SEED, examples=100) for _ in range(2)]
    # Two kinds: the 32-bit sum, and the overflow check the port left out.
    for result in results:
        assert sorted(f.channel for f in result.found) == ["ok", "outcome: OverflowError expected, got a return"], result.text()
    first, again = ([f for f in r.found if f.channel == "ok"][0] for r in results)
    assert (first.args, first.kwargs) == (again.args, again.kwargs)  # same seed, same input
    a, b = first.args
    assert all(type(v) is int for v in (a, b))  # plain JSON ints: within 64 bits
    assert not -(2**31) <= a + b < 2**31 and -(2**63) <= a + b < 2**63  # the 32-bit bug, not the 64-bit overflow
    assert json.loads(results[0].text().split("inputs.jsonl: ")[1].splitlines()[0]) == {"fn": "add", "args": first.args, "kwargs": {}}


def test_without_known_differences_each_kind_of_difference_is_reported(kit, rec):
    result = fuzz.fuzz(rec, kit / "ports" / "int32", str(kit / "unit" / "planted.py"), seed=SEED, examples=100)
    kinds = {fuzz._kind_of(f.channel) for f in result.found if f.fn == "add"}
    assert kinds == {"ok", "outcome", "port refused (PortCannotTake)"}, result.text()


def test_append_adds_the_difference_to_the_recording_and_diff_then_replays_it(kit, rec):
    _known_i64(rec)
    unit = str(kit / "unit" / "planted.py")
    before = len(read_recording(rec).cases)
    result = fuzz.fuzz(rec, kit / "ports" / "int32", unit, seed=SEED, examples=100, append=True)
    assert [f.appended for f in result.found] == [True, True]
    cases = read_recording(rec).cases
    assert len(cases) == before + 2 and {c.src for c in cases[-2:]} == {"fuzz"} and [c.args for c in cases[-2:]] == [[decode_value(a) for a in f.args] for f in result.found]
    verdict = diff(rec, kit / "ports" / "int32", unit)
    assert not verdict.passed and {channel.split(":")[0] for _, channel in verdict.groups} == {"ok", "outcome"}
    assert diff(rec, kit / "ports" / "correct", unit).passed
    # Once in the recording, the same differences are not appended twice.
    again = fuzz.fuzz(rec, kit / "ports" / "int32", unit, seed=SEED, examples=100, append=True)
    assert not any(f.appended for f in again.found) and len(read_recording(rec).cases) == before + 2


def test_an_interrupted_append_is_undone_before_fuzz_runs(kit, rec):
    good = {name: (rec / name).read_bytes() for name in (CASES_FILE, SIDECAR_FILE)}
    for name, data in good.items():
        (rec / (name + BACKUP_SUFFIX)).write_bytes(data)
    (rec / CASES_FILE).write_bytes(good[CASES_FILE] + b'{"fn": "add", "args": [1, 1], "kwargs": {}, "ok": 2, "stdout": "", "args_after": [1, 1], "kwargs_after": {}, "src": "fuzz"}\n')
    result = fuzz.fuzz(rec, kit / "ports" / "correct", str(kit / "unit" / "planted.py"), seed=SEED, examples=5)
    assert "undone" in result.warnings[0]
    assert {name: (rec / name).read_bytes() for name in good} == good and not list(rec.glob("*" + BACKUP_SUFFIX))


def test_a_failed_append_leaves_the_recording_as_it_was(kit, rec, monkeypatch):
    _known_i64(rec)
    good = {name: (rec / name).read_bytes() for name in (CASES_FILE, SIDECAR_FILE)}
    real = fuzz.append_fuzz_cases

    def interrupted(directory, cases):
        from mojo_anything import cases as cases_module

        original_write = cases_module._atomic_write
        calls = []

        def write(path, data):
            calls.append(path)
            if path.name == SIDECAR_FILE:
                raise KeyboardInterrupt  # cases.jsonl replaced, recording.json not yet
            original_write(path, data)

        monkeypatch.setattr(cases_module, "_atomic_write", write)
        try:
            real(directory, cases)
        finally:
            monkeypatch.setattr(cases_module, "_atomic_write", original_write)

    monkeypatch.setattr(fuzz, "append_fuzz_cases", interrupted)
    with pytest.raises(KeyboardInterrupt):
        fuzz.fuzz(rec, kit / "ports" / "int32", str(kit / "unit" / "planted.py"), seed=SEED, examples=100, append=True)
    assert {name: (rec / name).read_bytes() for name in good} == good and not list(rec.glob("*" + BACKUP_SUFFIX))


def test_comparing_nothing_is_a_failure(kit, rec, monkeypatch):
    monkeypatch.setattr(fuzz, "_fuzz_function", lambda fn, *a, result, **k: (result.compared.setdefault(fn, 0), None)[1])
    monkeypatch.setattr(fuzz, "_fuzz_classes", lambda *a, **k: [])
    with pytest.raises(fuzz.FuzzFailed, match="no input was compared"):
        fuzz.fuzz(rec, kit / "ports" / "correct", str(kit / "unit" / "planted.py"), seed=SEED, examples=5)


def test_a_function_with_nothing_compared_fails_the_verdict():
    result = fuzz.Result(seed=1, examples=5, compared={"add": 3, "greet": 0})
    assert not result.passed and result.not_compared == ["greet"] and "greet: nothing compared" in result.text()


def test_strategies_draw_only_what_the_signature_allows():
    from hypothesis import given, settings

    shapes = {"int": int, "float": float, "str": str, "bool": bool, "bytes": bytes}

    def checker(shape, kind):
        @settings(max_examples=50, database=None, deadline=None)
        @given(fuzz.strategy(shape))
        def check(value):
            assert type(value) is kind

        return check

    for shape, kind in shapes.items():
        checker(shape, kind)()

    @settings(max_examples=50, database=None, deadline=None)
    @given(fuzz.call_strategy([{"name": "xs", "kind": "positional", "shape": ["list", "float"], "has_default": False},
                               {"name": "k", "kind": "positional", "shape": ["literal", [1, "a"]], "has_default": True},
                               {"name": "flag", "kind": "keyword", "shape": "bool", "has_default": True}]))
    def call(drawn):
        args, kwargs = drawn
        assert type(args[0]) is list and all(type(x) is float for x in args[0])
        assert len(args) in (1, 2) and (len(args) == 1 or args[1] in (1, "a"))
        assert set(kwargs) <= {"flag"}

    call()


def test_cli_prints_json_and_exits_by_verdict(kit, rec, capsys):
    _known_i64(rec)
    unit = str(kit / "unit" / "planted.py")
    assert fuzz.main([str(rec), str(kit / "ports" / "correct"), "--target", unit, "--seed", str(SEED), "--examples", "20", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["verdict"] == "pass" and data["seed"] == SEED
    assert fuzz.main([str(rec), str(kit / "ports" / "int32"), "--target", unit, "--seed", str(SEED), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["found"][0]["fn"] == "add"
    assert fuzz.main([str(rec), str(kit / "ports" / "correct"), "--target", unit, "--examples", "0", "--json"]) == 2


def test_an_inconclusive_input_fails_the_verdict_and_hides_no_other_difference(kit, rec, monkeypatch):
    # The review's case: an input the original answers differently in a fresh process (it
    # iterated a set: hash order changes per process) must not make fuzz look past every other
    # difference of the same kind.
    unstable = fuzz.Found("add", [1, 1], {}, "ok", "ok", "", expected={})
    real = fuzz.Found("add", [0, 2**40], {}, "ok", "ok", "", expected={})
    rounds = []

    def fake(fn, *a, skip, skip_calls, **k):
        if fn != "add":
            k["result"].compared.setdefault(fn, 1)
            return None
        k["result"].compared["add"] = 10
        rounds.append((set(skip), set(skip_calls)))
        return [unstable, real, None][len(rounds) - 1]

    monkeypatch.setattr(fuzz, "_fuzz_function", fake)
    monkeypatch.setattr(fuzz, "confirm", lambda target, found, *a: found is real)
    result = fuzz.fuzz(rec, kit / "ports" / "correct", str(kit / "unit" / "planted.py"), seed=SEED, examples=5)
    assert result.found == [real] and result.unstable == [unstable] and not result.passed
    assert rounds[1] == (set(), {fuzz._key([1, 1], {})})  # the second round still looked for `ok` differences
    assert "1 inconclusive" in result.first_line() and "inconclusive" in result.text()


def test_append_leaves_out_a_case_that_read_what_the_recording_does_not_fingerprint(tmp_path):
    unit = tmp_path / "unit.py"
    fingerprint = {"files": {"unit.py": "x", "data/": "y", "?fast": "absent"}}
    line = {"_opened": [str(tmp_path / "other.txt"), str(tmp_path / "data"), "/etc/hostname"], "_absent": ["fast", "faster"]}
    assert fuzz.unrecorded_reads(line, fingerprint, str(unit)) == ["other.txt", "/etc/hostname", "faster"]
    assert fuzz.unrecorded_reads({"_opened": [], "_absent": []}, fingerprint, str(unit)) == []


def test_the_first_line_names_what_loosened_the_verdict(kit, rec):
    _known_i64(rec)
    result = fuzz.fuzz(rec, kit / "ports" / "int32", str(kit / "unit" / "planted.py"), seed=SEED, examples=100, timeout=7)
    line = result.first_line()
    assert "accepted by known-diffs.jsonl" in line and "exception messages not compared" in line and "--timeout 7s" in line, line
    assert "  add: " in result.text()  # counts per function


def test_a_known_diffs_file_that_does_not_exist_is_refused(kit, rec, tmp_path):
    with pytest.raises(fuzz.FuzzFailed, match="does not exist"):
        fuzz.fuzz(rec, kit / "ports" / "correct", str(kit / "unit" / "planted.py"), seed=SEED, examples=5, known_diffs=tmp_path / "nope.jsonl")


HEAD = '''def head(g: list[list[bool]]) -> list[list[bool]]:
    if len(g) > 6:
        return g[:7]  # the caller's own rows, only on more rows than record draws
    return [list(r) for r in g]
'''
HEAD_PORT = '''def head(g: List[List[Bool]]) raises -> List[List[Bool]]:
    var out = List[List[Bool]]()
    for i in range(min(len(g), 7)):
        out.append(g[i].copy())
    return out^
'''


def test_an_input_where_the_original_shares_a_row_is_a_finding_not_a_skip(tmp_path):
    unit = tmp_path / "rows.py"
    unit.write_text(HEAD)
    bridge.new(str(unit), tmp_path / "port")
    (tmp_path / "port" / "port.mojo").write_text(HEAD_PORT)
    bridge.build(tmp_path / "port")
    record.record(str(unit), tmp_path / "rec", count=60, seed=1)  # at most 6 rows: no row shared
    result = fuzz.fuzz(tmp_path / "rec", tmp_path / "port", str(unit), seed=SEED, examples=100)
    assert not result.passed and result.shared and not result.found, result.text()
    assert "share a list or an instance the port copies" in result.first_line() and "no port can match" in result.first_line()
    assert result.shares == ["head: returned a list that is also inside an argument: the port would return a copy"]


GRID = '''class G:
    def __init__(self) -> None:
        self.cells: list[list[int]] = []

    def add(self, n: int) -> None:
        if n < 0 and self.cells:
            self.cells.append(self.cells[0])  # one row twice: only on what the recording never tries
        else:
            self.cells.append([n] * 1)

    def first(self) -> int:
        return self.cells[0][0] if self.cells else 0
'''
GRID_PORT = '''struct G(Copyable, Movable, Writable):
    var cells: List[List[Int]]

    def __init__(out self) raises:
        self.cells = List[List[Int]]()

    def __init__(out self, *, from_state: FromState, var cells: List[List[Int]]):
        self.cells = cells^

    def add(mut self, n: Int) raises:
        if n < 0 and len(self.cells) > 0:
            self.cells.append(self.cells[0].copy())
        else:
            var row = List[Int]()
            row.append(n)
            self.cells.append(row^)

    def first(mut self) raises -> Int:
        if len(self.cells) == 0:
            return 0
        return self.cells[0][0]

    def write_to(self, mut writer: Some[Writer]):
        writer.write("G")
'''


def test_a_fresh_sequence_that_puts_a_row_in_a_field_twice_is_a_finding(tmp_path):
    unit = tmp_path / "grid.py"
    unit.write_text(GRID)
    bridge.new(str(unit), tmp_path / "port")
    stub = (tmp_path / "port" / "port.mojo").read_text()
    (tmp_path / "port" / "port.mojo").write_text(stub[: stub.index("struct G(")] + GRID_PORT)
    bridge.build(tmp_path / "port")
    seq = {"seq": {"cls": "G", "init": [[], {}], "steps": [["add", [n], {}] for n in (1, 2, 3)] + [["first", [], {}]]}}
    (tmp_path / "inputs.jsonl").write_text(json.dumps(seq) + "\n")
    record.record(str(unit), tmp_path / "rec", inputs=tmp_path / "inputs.jsonl", count=0)  # never a negative n
    (tmp_path / "rec" / "known-diffs.jsonl").write_text(
        json.dumps({"fn": "G.add", "condition": "int-beyond-i64", "reason": "64-bit ints"}) + "\n")
    result = fuzz.fuzz(tmp_path / "rec", tmp_path / "port", str(unit), seed=SEED, examples=100)
    assert not result.passed and result.shared, result.text()
    assert any("row of it twice" in s for s in result.shares), result.shares


ACC = '''class Acc:
    def __init__(self, n: int) -> None:
        self.n: int = n

    def pick(self, other: "Acc") -> "Acc":
        if self.n < 0:
            return other  # the caller's own instance: only on what the recording never tries
        return Acc(other.n)

    def take(self, other: "Acc") -> None:
        if self.n < 0:
            o = other
            o.n = 0  # changes the caller's instance: only on what the recording never tries
'''
ACC_PORT = '''struct Acc(Copyable, Movable, Writable):
    var n: Int

    def __init__(out self, n: Int) raises:
        self.n = n

    def __init__(out self, *, from_state: FromState, var n: Int):
        self.n = n

    def pick(mut self, other: Acc) raises -> Acc:
        return Acc(other.n)

    def take(mut self, other: Acc) raises:
        pass

    def write_to(self, mut writer: Some[Writer]):
        writer.write("Acc")
'''


def test_a_fresh_sequence_that_returns_or_changes_an_instance_it_was_given_is_a_finding(tmp_path):
    unit = tmp_path / "acc.py"
    unit.write_text(ACC)
    bridge.new(str(unit), tmp_path / "port")
    stub = (tmp_path / "port" / "port.mojo").read_text()
    (tmp_path / "port" / "port.mojo").write_text(stub[: stub.index("struct Acc(")] + ACC_PORT)
    bridge.build(tmp_path / "port")
    seq = {"seq": {"cls": "Acc", "init": [[1], {}], "steps": [["pick", [{"$new": ["Acc", [2], {}]}], {}], ["take", [{"$new": ["Acc", [3], {}]}], {}]]}}
    (tmp_path / "inputs.jsonl").write_text(json.dumps(seq) + "\n")
    record.record(str(unit), tmp_path / "rec", inputs=tmp_path / "inputs.jsonl", count=0)  # never a negative n
    (tmp_path / "rec" / "known-diffs.jsonl").write_text("".join(
        json.dumps({"fn": fn, "condition": "int-beyond-i64", "reason": "64-bit ints"}) + "\n" for fn in ("Acc.__init__", "Acc.pick", "Acc.take")))
    result = fuzz.fuzz(tmp_path / "rec", tmp_path / "port", str(unit), seed=SEED, examples=100)
    assert not result.passed and result.shared, result.text()
    assert any("returns an instance it was given" in s for s in result.shares), result.shares
    assert any("changes an instance passed to it" in s for s in result.shares), result.shares


FIRST = '''def first(xs: list[int]) -> list[int]:
    if len(xs) > 6:
        return xs  # the caller's own list, only on more items than record draws
    return list(xs)
'''
FIRST_PORT = '''def first(xs: List[Int]) raises -> List[Int]:
    return xs.copy()
'''


def test_an_input_where_the_original_returns_its_own_argument_is_a_finding(tmp_path):
    unit = tmp_path / "first.py"
    unit.write_text(FIRST)
    bridge.new(str(unit), tmp_path / "port")
    (tmp_path / "port" / "port.mojo").write_text(FIRST_PORT)
    bridge.build(tmp_path / "port")
    record.record(str(unit), tmp_path / "rec", count=60, seed=1)
    (tmp_path / "rec" / "known-diffs.jsonl").write_text(json.dumps({"fn": "first", "condition": "int-beyond-i64", "reason": "64-bit ints"}) + "\n")
    result = fuzz.fuzz(tmp_path / "rec", tmp_path / "port", str(unit), seed=SEED, examples=100)
    assert not result.passed and result.shared, result.text()
    assert any("returned its list argument itself" in s for s in result.shares), result.shares


BOX = '''G: list[int] = []


def _keep(xs: list[int], k: int) -> None:
    xs.append(k)


class Box:
    def __init__(self, n: int) -> None:
        self.n: int = n

    def get(self, k: int) -> int:
        if k > 5:
            _keep(G, k)  # changes a module global: only on what the recording never tries
        return self.n
'''
BOX_PORT = '''struct Box(Copyable, Movable, Writable):
    var n: Int

    def __init__(out self, n: Int) raises:
        self.n = n

    def __init__(out self, *, from_state: FromState, var n: Int):
        self.n = n

    def get(mut self, k: Int) raises -> Int:
        return self.n

    def write_to(self, mut writer: Some[Writer]):
        writer.write("Box")
'''


def test_a_fresh_sequence_that_changes_a_module_global_is_a_finding(tmp_path):
    """The fields are all the state a port has: a change elsewhere is one no port can match (#106)."""
    unit = tmp_path / "box.py"
    unit.write_text(BOX)
    bridge.new(str(unit), tmp_path / "port", functions=["Box"])
    stub = (tmp_path / "port" / "port.mojo").read_text()
    (tmp_path / "port" / "port.mojo").write_text(stub[: stub.index("struct Box(")] + BOX_PORT)
    bridge.build(tmp_path / "port")
    seq = {"seq": {"cls": "Box", "init": [[1], {}], "steps": [["get", [k], {}] for k in (0, 1, 2)]}}
    (tmp_path / "inputs.jsonl").write_text(json.dumps(seq) + "\n")
    record.record(str(unit), tmp_path / "rec", functions=["Box"], inputs=tmp_path / "inputs.jsonl", count=0)  # k never above 5
    (tmp_path / "rec" / "known-diffs.jsonl").write_text("".join(
        json.dumps({"fn": fn, "condition": "int-beyond-i64", "reason": "64-bit ints"}) + "\n" for fn in ("Box.__init__", "Box.get")))
    result = fuzz.fuzz(tmp_path / "rec", tmp_path / "port", str(unit), seed=1, examples=100)
    assert not result.passed and result.shared, result.text()
    assert any("changes a class attribute or a module global" in s for s in result.shares), result.shares


WRAP = '''def _wrap(k: int):
    return [k]


class Box:
    def __init__(self, n: int) -> None:
        self.n: int = n

    def get(self, k: int) -> int:
        if k > 5:
            self.n = _wrap(k)  # a list in an int field: only on what the recording never tries
        return {result}
'''


def test_a_class_whose_methods_take_instances_counts_as_typed(tmp_path):
    """`other: "Box"` and `__eq__(self, other: object)` are built from the class, never drawn."""
    import importlib.util
    import sys

    from mojo_anything import _classes_worker as cw

    src = WRAP.format(result="1") + ('''
    def same(self, other: "Box") -> bool:
        return self.n == other.n

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Box) and self.n == other.n
''')
    path = tmp_path / "_typed_probe_unit.py"
    try:
        path.write_text(src)
        spec = importlib.util.spec_from_file_location("_typed_probe_unit", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["_typed_probe_unit"] = module
        spec.loader.exec_module(module)
        assert cw.typed_only(module.Box)
        classes = cw.Classes(module)
        classes.register(module.Box)
        assert classes.typed[module.Box]
    finally:
        sys.modules.pop("_typed_probe_unit", None)


@pytest.mark.parametrize(("result", "why"), [
    ("1", "analyze judged it to hold an immutable value"),  # typed throughout: the class's own doing
    ("self.n", "hands out one of its fields' containers itself"),
])
def test_a_fresh_sequence_doing_what_no_port_can_is_a_finding(tmp_path, result, why):
    unit = tmp_path / "box.py"
    unit.write_text(WRAP.format(result=result))
    bridge.new(str(unit), tmp_path / "port", functions=["Box"])
    stub = (tmp_path / "port" / "port.mojo").read_text()
    (tmp_path / "port" / "port.mojo").write_text(stub[: stub.index("struct Box(")] + BOX_PORT)
    bridge.build(tmp_path / "port")
    seq = {"seq": {"cls": "Box", "init": [[1], {}], "steps": [["get", [k], {}] for k in (0, 1, 2)]}}
    (tmp_path / "inputs.jsonl").write_text(json.dumps(seq) + "\n")
    record.record(str(unit), tmp_path / "rec", functions=["Box"], inputs=tmp_path / "inputs.jsonl", count=0)
    (tmp_path / "rec" / "known-diffs.jsonl").write_text("".join(
        json.dumps({"fn": fn, "condition": "int-beyond-i64", "reason": "64-bit ints"}) + "\n" for fn in ("Box.__init__", "Box.get")))
    found = fuzz.fuzz(tmp_path / "rec", tmp_path / "port", str(unit), seed=1, examples=100)
    assert not found.passed and found.shared, found.text()
    assert any(why in s for s in found.shares), found.shares


def test_a_refusal_in_a_later_step_counts_against_that_step(tmp_path):
    """The worker names the step that broke a rule; fuzz counts it there, not on the constructor."""
    unit = tmp_path / "blame.py"
    unit.write_text(WRAP.format(result="1").replace("def get(self, k: int)", "def get(self, k)"))  # untyped: a skip, not a finding
    seq = {"cls": "Box", "init": [[1], {}], "steps": [["get", [1], {}], ["get", [9], {}]]}
    real = fuzz.Original(str(unit), 5.0, 30.0)
    try:
        real.request(("register_classes", ["Box"]), 30)
        status, answer = real.request(("run_seq", seq), 30)
    finally:
        real.close()
    assert status == "ok" and answer["fn"] == "Box.get" and not answer.get("shares"), answer

    class Original:  # the real worker's answer, for planned sequences
        def request(self, req, timeout=None):
            if req[0] == "plan_classes":
                return "ok", {"classes": {"Box": {"sequences": [seq] * 3}}}
            return "ok", answer if req[0] == "run_seq" else None

    result = fuzz.Result(seed=1, examples=3)
    fuzz._fuzz_classes(["Box"], {"classes": {"Box": {"methods": ["get"]}}}, Original(), None, seed=1, examples=3, settings={},
                       known=[], counter=[0], result=result, per_call=1.0, load_timeout=1.0)
    assert result.undefined == {"Box.__init__": 0, "Box.get": 3}, result.undefined


def test_a_frozenset_hint_draws_frozensets():
    from hypothesis import find

    from mojo_anything import generate

    shape = generate.shape_of(frozenset[int])
    assert shape == ("frozenset", "int")
    drawn = find(fuzz.strategy(shape), lambda v: len(v) >= 2)
    assert type(drawn) is frozenset, drawn


# ---------------------------------------------------------------------------------------------
# Classes whose fields hold instances: recording@4 (docs/hierarchies.md, part 2)
# ---------------------------------------------------------------------------------------------


def test_fresh_graphs_are_numbered_as_the_recording_and_wrong_sharing_is_found(graph_kit):
    root, target = graph_kit
    right = fuzz.fuzz(root / "rec", root / "port", target, seed=7, examples=20)
    assert right.passed and sum(right.compared.values()) > 0, right.text()

    wrong = fuzz.fuzz(root / "rec", root / "wrong", target, seed=7, examples=20)
    found = {(f.fn, f.channel) for f in wrong.found}
    assert not wrong.unstable, wrong.text()  # each confirmed on the original again, its state's classes registered
    for fn, channel in [("Lit.one", "a node built by an earlier call"), ("Lit.combine", "ok"), ("Add.square", "ok")]:
        assert (fn, channel) in found, wrong.text()
        assert (fn, f"on one instance through the sequence: {channel}") in found, wrong.text()  # the chain, numbered step by step
    assert "Lit(v=" in wrong.text()  # a numbered call reads back whole


def test_a_sequence_on_one_node_gives_its_self_nodes_to_the_steps_that_name_them(graph_kit):
    """In a chain, each step's recorded self is the sequence's node: an argument that is one of
    self's nodes again (a `$ref` into the walk of self) is that node in the port, as in the
    original, never a copy rebuilt from its recorded value."""
    from mojo_anything import diff as diff_module

    root, target = graph_kit
    port_dir = root / "port"
    lit = {"$obj": ["graph_share.Lit", {"v": True}, 0]}
    steps = [["Add.__init__", [lit, {"$ref": 0}], {}],
             ["Add.pick", [{"$ref": 0}, False], {}, {"a": lit, "b": {"$ref": 0}}],
             ["Add.square", [], {}, {"a": lit, "b": {"$ref": 0}}]]
    port = diff_module.Port(port_dir / f"{bridge.shim_name('graph_share')}.py", "graph_share", target, port_dir, root / "rec", None, 30, 120)
    try:
        answers = diff_module.run_chain(port, 0, steps, 30, numbering=True)
    finally:
        port.close()
    assert [a.get("ok") for a in answers] == [None, {"$ref": 0}, {"$obj": ["graph_share.Add", {"a": {"$ref": 0}, "b": {"$ref": 0}}, 1]}], answers
    assert answers[1]["walked"] == {"self": {"a": lit, "b": {"$ref": 0}}, "args": [{"$ref": 0}, False], "kwargs": {}}, answers[1]
    assert not any(a.get("earlier") for a in answers), answers


def test_a_step_is_given_its_own_node_or_one_of_its_nodes_again(tmp_path):
    """docs/hierarchies.md, part 2: a fresh sequence gives a step, now and then, the node it is on
    (`$self`) or one of its fields' nodes (`$of_self`) again, so a chained step meets sharing with
    self as the original has it; a field holding no instance of the parameter's class leaves the
    step out. Each such step runs on the original, its argument recorded as self or a node of
    self's walk."""
    import importlib.util
    import sys

    from mojo_anything import _classes_worker as cw

    path = tmp_path / "graph_share.py"
    shutil.copy(GRAPH_SHARE, path)
    spec = importlib.util.spec_from_file_location("graph_share", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["graph_share"] = module
    try:
        spec.loader.exec_module(module)
        plans = {name: cw.plan(getattr(module, name), 40, 1) for name in ("Add", "Lit")}
        steps = [(name, step) for name, plan in plans.items() for seq in plan["sequences"] for step in seq["steps"]]
        given = {(name, m, json.dumps(a[0])) for name, (m, a, _) in steps if m in ("pick", "combine") and a and "$new" not in a[0]}
        assert {("Lit", "combine", '{"$self": true}'), ("Add", "pick", '{"$self": true}'), ("Add", "pick", '{"$of_self": ["a", "Expr"]}'),
                ("Add", "pick", '{"$of_self": ["b", "Expr"]}')} <= given, given
        assert not any("$of_self" in json.dumps(step) for name, step in steps if name == "Lit")  # Lit holds no node
        classes = cw.Classes(module)
        lines = [ln for seq in plans["Add"]["sequences"] for ln in cw.run(module, classes, {**seq, "numbered": True})]
        picks = [ln for ln in lines if ln["fn"] == "Add.pick"]
        assert any(ln["args"][0] == {"$self": True} for ln in picks), picks
        refs = [ln for ln in picks if set(ln["args"][0]) == {"$ref"}]  # one of self's nodes: numbered in self's walk
        assert refs and all(ln["args"][0]["$ref"] in {v["$obj"][2] for v in ln["self"].values() if "$obj" in v} | {
            v["$ref"] for v in ln["self"].values() if "$ref" in v} for ln in refs), refs
    finally:
        sys.modules.pop("graph_share", None)
