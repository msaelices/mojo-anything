"""array.array at the bridge (#121, step 2b): the typecode comes from the real calls record sees,
the recording keeps it, fuzz draws that one, and the port takes `mut List[E]`, copied in and
written back into the caller's array. The bridge tests build with mojo."""

import array
import importlib.util
import json
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

from mojo_anything import bridge, describe, diff, fuzz, generate, mojo_types, record
from mojo_anything.bridge import BridgeFailed
from mojo_anything.cases import RecordingError, decode_value, encode_value, read_recording


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_an_array_is_recorded_with_its_typecode():
    for value in (array.array("i", [1, -2]), array.array("Q", [2**64 - 1]), array.array("d", [1.5, float("inf")]), array.array("f")):
        encoded = encode_value(value)
        assert encoded["$array"][0] == value.typecode and decode_value(encoded) == value
    assert encode_value(array.array("b", [-1])) == {"$array": ["b", [-1]]}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # `u` is deprecated, still a character array
        chars = array.array("u", "ab")
    with pytest.raises(Exception, match="only the numeric ones"):
        encode_value(chars)
    for bad in ({"$array": ["u", []]}, {"$array": ["i"]}, {"$array": ["i", [1.5]]}, {"$array": ["b", [300]]}):
        with pytest.raises(RecordingError):
            decode_value(bad)


def f(xs: array.array, k: int) -> int:
    return len(xs) * k


def nested(rows: list[array.array]) -> int:
    return len(rows)


def test_the_typecode_comes_from_real_calls_and_each_array_drawn_has_it():
    assert generate.params_of(f)[0].shape == "array"
    assert generate.array_typecodes(f, [([array.array("h", [1]), 2], {}), ([], {"xs": array.array("h"), "k": 1})]) == {"xs": "h"}
    with pytest.raises(generate.Unrecordable, match="no real call shows its typecode"):
        generate.array_typecodes(f, [([[1, 2], 3], {})])
    with pytest.raises(generate.Unrecordable, match="typecodes h, i for xs: the port takes one element type"):
        generate.array_typecodes(f, [([array.array("h"), 1], {}), ([array.array("i"), 1], {})])
    with pytest.raises(generate.Unrecordable, match="inside the parameter rows"):
        generate.array_typecodes(nested, [])
    with pytest.raises(generate.Unrecordable, match="no real call shows its typecode"):
        generate.calls_for(f, 3, 0)
    for typecode in "bBhHiIlLqQfd":
        values = [args[0] for args, _ in generate.calls_for(f, 120, 0, typecodes={"xs": typecode})]
        assert all(type(v) is array.array and v.typecode == typecode for v in values)
        items = [x for v in values for x in v]
        if typecode not in "fd":
            bits = 8 * array.array(typecode).itemsize
            assert max(items) == (1 << (bits - (1 if typecode.islower() else 0))) - 1  # the range's end is drawn
        assert any(len(v) == 0 for v in values) and any(len(v) > 3 for v in values)


def test_fuzz_draws_the_recorded_typecode_and_refuses_a_recording_without_one():
    from hypothesis import given, settings

    params = {"f": [{"name": "xs", "kind": "positional", "shape": "array", "has_default": False}]}
    fuzz.with_typecodes(params, {"f": {"xs": "H"}})
    assert params["f"][0]["shape"] == ["array", "H"]
    seen = []

    @settings(max_examples=60, database=None)
    @given(fuzz.strategy(["array", "H"]))
    def draw(value):
        seen.append(value)

    draw()
    assert all(type(v) is array.array and v.typecode == "H" for v in seen) and any(65535 in v for v in seen)
    with pytest.raises(fuzz.FuzzFailed, match="whose typecode the recording does not hold"):
        fuzz.with_typecodes({"f": [{"name": "xs", "kind": "positional", "shape": "array", "has_default": False}]}, {})


def test_diff_names_the_item_or_the_typecode_that_differs():
    def where(a, b):
        return diff.first_difference(encode_value(a), encode_value(b), "args_after[0]", None)

    assert where(array.array("i", [1, 2]), array.array("i", [1, 5])) == ("args_after[0][1]", "2 expected, got 5")
    assert where(array.array("i", [1]), array.array("q", [1])) == ("args_after[0]", "an array of typecode 'i' expected, got one of 'q'")
    assert where(array.array("d", [1.0]), [1.0]) == ("args_after[0]", "an array expected, got a list")
    assert where(array.array("d", [-0.0]), array.array("d", [0.0])) is not None


def test_an_array_parameter_is_mut_list_of_its_typecodes_element():
    t = mojo_types.parse("mut Array[Int32]")
    assert t.name == "Array" and str(t) == "List[Int32]" and t.spelled == "mut Array[Int32]" and t.shown == "mut List[Int32]"
    int32 = next(c for c in "il" if array.array(c).itemsize == 4)
    assert mojo_types.fits(array.array(int32, [1]), t) is None
    assert "typecode 'd' (Float64 items), not one of Int32 items" in mojo_types.fits(array.array("d"), t)
    assert "not an array.array" in mojo_types.fits([1], t) and "not an array.array" in mojo_types.fits(b"a", t)
    with pytest.raises(mojo_types.UnsupportedType):
        mojo_types.parse("List[Int32]")  # only for a parameter the original hints array.array


def test_describe_marks_an_array_parameter_and_record_refuses_returning_it(tmp_path):
    unit = tmp_path / "arrs.py"
    unit.write_text("from array import array\n\n\ndef same(xs: array) -> array:\n    return xs\n\n\n"
                    "def opt(xs: array = None) -> int:\n    return 0\n\n\nclass C:\n    def m(self, xs: array) -> int:\n        return 0\n")
    module = load(unit, "arrs_describe")
    assert describe.describe(module.same, module)["params"][0] == {"name": "xs", "kind": "positional", "mojo": "PythonObject", "default": None, "array": True}
    assert "array" not in describe.describe(module.opt, module)["params"][0]
    with pytest.raises(generate.Unrecordable, match="a method takes an array.array"):
        describe.describe(module.C().m, module, method=True)
    inputs = tmp_path / "in.jsonl"
    inputs.write_text(json.dumps({"fn": "same", "args": [{"$array": ["i", [1]]}], "kwargs": {}}) + "\n")
    with pytest.raises(record.RecordFailed, match="returned its array argument itself"):
        record.record(str(unit), tmp_path / "rec", inputs=inputs, count=5, functions=["same"])


ARRAY_UNIT = """\
from array import array


def scale(xs: array, k: int) -> int:
    for i in range(len(xs)):
        xs[i] = xs[i] * k
    return len(xs)


def total(xs: array) -> float:
    return float(sum(xs))


def grow(xs: array, n: int) -> None:
    xs.extend([7] * max(0, min(n, 5)))


def halve_until_three(xs: array) -> None:
    for i in range(len(xs)):
        if i == 3:
            raise ValueError("stop")
        xs[i] = xs[i] / 2


def pair(a: array, b: array) -> None:
    a[:] = b
"""

ARRAY_PORT = """\
from std.python import PythonObject


def scale(mut xs: List[Int64], k: Int) raises -> Int:
    for i in range(len(xs)):
        xs[i] = xs[i] * Int64(k)
    return len(xs)


def total(mut xs: List[UInt8]) raises -> Float64:
    var t: Float64 = 0
    for x in xs:
        t += Float64(x)
    return t


def grow(mut xs: List[Int16], n: Int) raises:
    for _ in range(max(0, min(n, 5))):
        xs.append(7)


def halve_until_three(mut xs: List[Float32]) raises:
    for i in range(len(xs)):
        if i == 3:
            raise Error("ValueError: stop")
        xs[i] = xs[i] / 2


def pair(mut a: List[Float64], mut b: List[Float64]) raises:
    a = b.copy()
"""


def test_an_array_is_copied_in_and_written_back_into_the_callers(tmp_path):
    unit = tmp_path / "arrs.py"
    unit.write_text(ARRAY_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    stub = (out / "port.mojo").read_text()
    assert "def scale(xs: PythonObject, k: Int) raises -> Int:" in stub and "declare each `mut List[E]`" in stub
    (out / "port.mojo").write_text(ARRAY_PORT)
    assert bridge.refresh(out) == []
    bridge.build(out)
    port = load(out / "arrs_port.py", "arrs_port")
    for data in ([], [1], list(range(-5, 5)), list(range(100_000))):
        mine = array.array("q", data)
        same = mine
        assert port.scale(mine, 3) == len(data) and mine is same and mine == array.array("q", [3 * x for x in data])
    assert port.total(array.array("B", [1, 2, 255])) == 258.0
    xs = array.array("h", [1])
    assert port.grow(xs, 3) is None and xs == array.array("h", [1, 7, 7, 7])  # resized: written back by Python
    ys = array.array("f", [2.0, 4.0, 6.0, 8.0, 10.0])
    with pytest.raises(ValueError, match="stop"):
        port.halve_until_three(ys)
    assert ys == array.array("f", [1.0, 2.0, 3.0, 8.0, 10.0])  # the changes before the exception reach the caller
    original = load(unit, "arrs_original")
    view = memoryview(xs)  # a resize fails while it is held: the same BufferError as the original's
    for module in (original, port):
        with pytest.raises(BufferError):
            module.grow(xs, 1)
    port.scale(array.array("q"), 1)
    view.release()
    a = array.array("d", [1.0, 2.0])
    port.pair(a, array.array("d", [5.0]))
    assert a == array.array("d", [5.0])
    with pytest.raises(TypeError, match="the same array for a and b"):
        port.pair(a, a)
    with pytest.raises(TypeError, match=r"takes xs: mut List\[Int64\], got an array of typecode 'd'"):
        port.scale(array.array("d", [1.0]), 2)
    with pytest.raises(TypeError, match="not an array.array"):
        port.scale([1, 2], 2)
    # Called without the shim, the bindings check the array themselves before copying.
    small = array.array("b", [1])
    with pytest.raises(Exception, match="an array.array of Int64 items expected"):
        port._mojo_anything_ext.scale(small, 2)
    assert small == array.array("b", [1])
    # Without `mut`, or an element type no typecode has, refresh refuses with what it takes.
    (out / "port.mojo").write_text(ARRAY_PORT.replace("def total(mut xs", "def total(xs"))
    with pytest.raises(BridgeFailed, match=r"an array.array parameter is `mut List\[UInt8\]`"):
        bridge.refresh(out)
    (out / "port.mojo").write_text(ARRAY_PORT.replace("mut xs: List[UInt8]", "mut xs: List[Int]"))
    with pytest.raises(BridgeFailed, match=r"`mut List\[E\]`, E its typecode's element type"):
        bridge.refresh(out)


def test_record_diff_and_fuzz_check_a_port_taking_arrays(tmp_path):
    unit = tmp_path / "arrs.py"
    unit.write_text(ARRAY_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    (out / "port.mojo").write_text(ARRAY_PORT)
    bridge.refresh(out)
    bridge.build(out)
    inputs = tmp_path / "in.jsonl"
    calls = [("scale", [["q", [1, 2]], 2]), ("total", [["B", [1]]]), ("grow", [["h", []], 2]), ("halve_until_three", [["f", [1.0]]]),
             ("pair", [["d", [1.0]], ["d", [2.0]]])]
    inputs.write_text("".join(json.dumps({"fn": fn, "args": [{"$array": a} if isinstance(a, list) else a for a in args], "kwargs": {}}) + "\n"
                              for fn, args in calls))
    rec = tmp_path / "rec"
    record.record(str(unit), rec, inputs=inputs, count=60)
    arrays = read_recording(rec).unit["arrays"]
    assert arrays == {"scale": {"xs": "q"}, "total": {"xs": "B"}, "grow": {"xs": "h"}, "halve_until_three": {"xs": "f"}, "pair": {"a": "d", "b": "d"}}
    run = subprocess.run([sys.executable, "-m", "mojo_anything.diff", str(rec), str(out), "--target", str(unit)], capture_output=True, text=True)
    # scale's items overflow: the original raises OverflowError, the port's Int64 wraps
    assert "scale" in run.stdout and "total" not in run.stdout.split("\n\n", 1)[-1], run.stdout + run.stderr
    run = subprocess.run([sys.executable, "-m", "mojo_anything.fuzz", str(rec), str(out), "--target", str(unit), "--examples", "60"],
                         capture_output=True, text=True)
    assert "scale: outcome: OverflowError expected" in run.stdout, run.stdout + run.stderr
    found = [line for line in run.stdout.splitlines() if line.split(":")[0] in ("total", "grow", "halve_until_three", "pair")]
    assert all(line.endswith("port refused (PortCannotTake)") for line in found), run.stdout  # ints beyond 64 bits only


def test_what_cannot_take_an_array_says_why(tmp_path):
    from mojo_anything import analyze

    unit = tmp_path / "acc.py"
    unit.write_text("from array import array\n\n\ndef kw(n: int, *, xs: array) -> int:\n    return n\n\n\n"
                    "def maybe(xs: array | None) -> int:\n    return 0\n\n\n"
                    "class Acc:\n    def __init__(self):\n        self.n: int = 0\n\n    def add(self, xs: array) -> int:\n        return self.n\n")
    from mojo_anything import capabilities

    matrix = capabilities.load("1.3.0")
    text = json.dumps(analyze.analyze_unit(str(unit), None, matrix=matrix), default=str)
    assert "a method takes an array.array (xs): not supported yet" in text and "array-items" in text
    report = analyze.analyze_unit(str(unit), None, matrix=matrix)
    found = report["findings"] if isinstance(report, dict) and "findings" in report else []
    assert not [f for f in found if "kw" in (f.get("functions") or []) and "no Mojo form" in f["why"]]  # it has one now
    for line, why in [({"fn": "kw", "args": [1], "kwargs": {"xs": {"$array": ["i", [1.5]]}}}, "line 1: malformed value"),
                      ({"fn": "kw", "args": [1], "kwargs": {"xs": {"$array": ["u", []]}}}, r"line 1: \$array needs \[numeric typecode")]:
        inputs = tmp_path / "in.jsonl"
        inputs.write_text(json.dumps(line) + "\n")
        with pytest.raises(record.RecordFailed, match=why):
            record.record(str(unit), tmp_path / "rec", inputs=inputs, count=5, functions=["kw"])
    inputs.write_text(json.dumps({"fn": "kw", "args": [1], "kwargs": {"xs": {"$array": ["h", [1]]}}}) + "\n")
    rep = record.record(str(unit), tmp_path / "rec2", inputs=inputs, count=5, require_named=False)
    assert "array.array inside the parameter xs" in rep.skipped["maybe"]
    assert rep.skipped["Acc"] == "a method takes an array.array (xs): not supported yet (a function's parameter is)"


def test_analyze_blocks_what_record_refuses(tmp_path):
    from mojo_anything import analyze, capabilities

    unit = tmp_path / "nest.py"
    unit.write_text("from array import array\n\n\ndef rows(rs: list[array]) -> int:\n    return len(rs)\n\n\n"
                    "def maybe(xs: array | None) -> int:\n    return 0\n\n\n"
                    "class Box:\n    def __init__(self):\n        self.n: int = 0\n\n    def put(self, rs: list[array]) -> int:\n        return self.n\n\n\n"
                    "class Box2:\n    def __init__(self, xs: array | None = None):\n        self.n: int = 0\n")
    report = analyze.analyze_unit(str(unit), None, matrix=capabilities.load("1.3.0"))
    text = json.dumps(report, default=str)
    assert report["verdict"].startswith("not portable"), report["verdict"]
    for why in ("inside the parameter rs", "inside the parameter xs", "a method takes an array.array (rs)", "a method takes an array.array (xs)"):
        assert why in text, why


def test_gate_nudges_an_array_within_its_typecode():
    import random

    from mojo_anything import gate

    rng = random.Random(0)
    for typecode, items in (("B", [255, 0, 7]), ("b", [-128, 127]), ("d", [1.5])):
        for _ in range(20):
            changed, value = gate.nudge(array.array(typecode, items), rng)
            assert changed and type(value) is array.array and value.typecode == typecode and value != array.array(typecode, items)
    assert gate.nudge(array.array("i"), rng) == (False, array.array("i"))
