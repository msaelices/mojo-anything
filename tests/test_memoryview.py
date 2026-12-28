"""memoryview at the bridge (#121, step 3a): read in place, no copy. Its format comes from the
real calls record sees, as an array.array's typecode does; the port takes `Span[E, _]`, a
read-only span over the caller's memory, held for the call. The bridge tests build with mojo."""

import array
import importlib.util
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest
from hypothesis import given, settings

from mojo_anything import bridge, describe, diff, fuzz, gate, generate, record
from mojo_anything.bridge import BridgeFailed
from mojo_anything.cases import RecordingError, decode_value, encode_value, read_recording
from mojo_anything.port_runtime import fits, parse


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_memoryview_is_recorded_with_its_format_and_what_cannot_be_says_why():
    view = memoryview(array.array("h", [1, -2]))
    assert encode_value(view) == {"$memoryview": ["h", [1, -2]]}
    back = decode_value({"$memoryview": ["h", [1, -2]]})
    assert type(back) is memoryview and back.format == "h" and back.tolist() == [1, -2]
    assert encode_value(memoryview(b"ab")) == {"$memoryview": ["B", [97, 98]]}
    released = memoryview(b"x")
    released.release()
    for bad, why in [(memoryview(b"abcd")[::2], "with strides"), (memoryview(b"abcd").cast("B", (2, 2)), "of 2 dimensions"),
                     (memoryview(b"ab").cast("c"), "of format 'c'"), (released, "a released memoryview")]:
        with pytest.raises(Exception, match=why):
            encode_value(bad)
    for bad in (["u", []], ["i"], ["i", "1"]):
        with pytest.raises(RecordingError, match=r"\$memoryview needs \[numeric format"):
            decode_value({"$memoryview": bad})


def test_the_format_comes_from_real_calls_and_fuzz_draws_it():
    def f(m: memoryview, k: int) -> int:
        return k

    assert generate.array_typecodes(f, [([memoryview(array.array("h", [1])), 1], {})]) == {"m": "h"}
    drawn = [args[0] for args, _ in generate.calls_for(f, 30, 0, typecodes={"m": "h"})]
    assert all(type(v) is memoryview and v.format == "h" for v in drawn) and any(len(v) > 0 for v in drawn)
    with pytest.raises(generate.Unrecordable, match="no real call shows its format"):
        generate.array_typecodes(f, [])
    with pytest.raises(generate.Unrecordable, match="memoryviews of formats B, h for m"):
        generate.array_typecodes(f, [([memoryview(b"a"), 1], {}), ([memoryview(array.array("h")), 1], {})])
    with pytest.raises(generate.Unrecordable, match=r"is given a memoryview with strides \(only a C-contiguous one is taken\) for m"):
        generate.array_typecodes(f, [([memoryview(b"abcd")[::2], 1], {})])

    def g(m: list[memoryview]) -> None:
        pass

    with pytest.raises(generate.Unrecordable, match="has a memoryview inside the parameter m"):
        generate.array_typecodes(g, [])
    params = {"f": [{"name": "m", "kind": "positional", "shape": "memoryview", "has_default": False}]}
    fuzz.with_typecodes(params, {"f": {"m": "d"}})
    assert params["f"][0]["shape"] == ["memoryview", "d"]
    seen = []

    @settings(max_examples=30, database=None)
    @given(fuzz.strategy(["memoryview", "d"]))
    def draw(value):
        seen.append(value)

    draw()
    assert all(type(v) is memoryview and v.format == "d" for v in seen) and any(len(v) for v in seen)
    with pytest.raises(fuzz.FuzzFailed, match=r"takes a memoryview \(m\) whose typecode the recording does not hold"):
        fuzz.with_typecodes({"f": [{"name": "m", "kind": "positional", "shape": "memoryview", "has_default": False}]}, {})


def test_diff_gate_and_the_runtime_check_a_memoryview():
    first = diff.first_difference({"$memoryview": ["i", [1, 2]]}, {"$memoryview": ["i", [1, 3]]}, "result", None)
    assert first[0] == "result[1]" and "2 expected, got 3" in first[1]
    first = diff.first_difference({"$memoryview": ["i", []]}, {"$memoryview": ["q", []]}, "result", None)
    assert "a memoryview of format 'i' expected, got one of 'q'" in first[1]
    rng = random.Random(0)
    for _ in range(10):
        changed, nudged = gate.nudge(memoryview(array.array("B", [255, 0])), rng)
        assert changed and type(nudged) is memoryview and nudged.format == "B"
    t = parse("View[UInt8]")
    assert t.shown == "Span[UInt8, _]" and parse(t.spelled) == t
    assert fits(memoryview(b"ab"), t) is None
    assert "Int32 items), not one of UInt8 items" in fits(memoryview(array.array("i")), t)
    assert fits(b"ab", t) == "a bytes, not a memoryview"
    assert "with strides" in fits(memoryview(b"abcd")[::2], t)


def test_describe_marks_a_memoryview_parameter_and_refuses_one_in_a_method(tmp_path):
    unit = tmp_path / "vs.py"
    unit.write_text("class C:\n    def m(self, v: memoryview) -> int:\n        return 0\n\n\n"
                    "def f(v: memoryview, w: memoryview = None) -> int:\n    return 0\n")
    module = load(unit, "vs_describe")
    params = describe.describe(module.f, module)["params"]
    assert params[0].get("view") and "view" not in params[1]
    with pytest.raises(generate.Unrecordable, match=r"a method takes a memoryview \(v\)"):
        describe.describe(module.C().m, module, method=True)


VIEW_UNIT = """\
def total(data: memoryview) -> float:
    return float(sum(data))


def dot(a: memoryview, b: memoryview) -> int:
    if len(a) != len(b):
        raise ValueError("lengths differ")
    return sum(1 for x, y in zip(a, b) if x == y)


def first(data: memoryview) -> int:
    return data[0]


def stash(data: memoryview, into: bytearray) -> int:
    into.append(1)
    return len(data)
"""

VIEW_PORT = """\
def total(data: Span[UInt8, _]) raises -> Float64:
    var t: Float64 = 0
    for x in data:
        t += Float64(x)
    return t


def dot(a: Span[Float64, _], b: Span[Float64, _]) raises -> Int:
    if len(a) != len(b):
        raise Error("ValueError: lengths differ")
    var same = 0
    for i in range(len(a)):
        if a[i] == b[i]:
            same += 1
    return same


def first(data: Span[Int32, _]) raises -> Int:
    if len(data) == 0:
        raise Error("IndexError: index out of bounds on axis 0 with size 0")
    return Int(data[0])


def stash(data: Span[UInt8, _], mut into: List[UInt8]) raises -> Int:
    into.append(1)
    return len(data)
"""


def test_a_memoryview_is_read_in_place_and_released_after_the_call(tmp_path):
    unit = tmp_path / "views.py"
    unit.write_text(VIEW_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    stub = (out / "port.mojo").read_text()
    assert "def total(data: PythonObject) raises -> Float64:" in stub and "declare each `Span[E, _]`" in stub
    (out / "port.mojo").write_text(VIEW_PORT)
    assert bridge.refresh(out) == []
    bridge.build(out)
    port = load(out / "views_port.py", "views_port")
    for data in (b"", b"\x00", bytes(range(256)), bytes(1_000_000)):
        assert port.total(memoryview(data)) == float(sum(data))
    big = bytearray(b"\x01" * 5_000_000)
    assert port.total(memoryview(big)) == 5_000_000.0
    big.append(1)  # nothing stays held after the call
    a, b = array.array("d", [1.5, 2.0]), array.array("d", [2.0, 4.0])
    assert port.dot(memoryview(a), memoryview(b)) == 0 and port.dot(memoryview(a), memoryview(a)) == 2
    view = memoryview(a)
    with pytest.raises(ValueError, match="lengths differ"):
        port.dot(view, memoryview(array.array("d")))
    view.release()  # released after the port raised too: nothing holds it
    a.append(1.0)
    with pytest.raises(IndexError):
        port.first(memoryview(array.array("i")))
    assert port.first(memoryview(array.array("i", [-7, 1]))) == -7
    with pytest.raises(TypeError, match="not aligned"):  # the bindings refuse what a span cannot read
        port.first(memoryview(bytearray(5))[1:].cast("i"))
    with pytest.raises(TypeError, match=r"takes data: Span\[UInt8, _\], got a memoryview of format 'i'"):
        port.total(memoryview(array.array("i", [1])))
    with pytest.raises(TypeError, match="with strides"):
        port.total(memoryview(b"abcd")[::2])
    with pytest.raises(TypeError, match="not a memoryview"):
        port.total(b"ab")
    held = bytearray(b"abc")
    with pytest.raises(TypeError, match="gets a memoryview over into for data"):
        port.stash(memoryview(held), held)
    other = bytearray(b"xy")
    assert port.stash(memoryview(b"abc"), other) == 3 and other == bytearray(b"xy\x01")
    # Called without the shim, the runtime checks the view before holding it, and holds nothing.
    with pytest.raises(Exception, match="a memoryview of UInt8 items expected"):
        port._mojo_anything_ext.total(memoryview(array.array("i", [1])))
    with pytest.raises(Exception, match="a memoryview of Float64 items expected"):
        port._mojo_anything_ext.dot(memoryview(a), memoryview(b"x"))
    a.append(2.0)
    # `mut`, a List, or an element type no format has: refresh refuses with what it takes.
    (out / "port.mojo").write_text(VIEW_PORT.replace("def total(data: Span", "def total(mut data: Span"))
    with pytest.raises(BridgeFailed, match="not mut: the port reads the caller's memory"):
        bridge.refresh(out)
    (out / "port.mojo").write_text(VIEW_PORT.replace("total(data: Span[UInt8, _])", "total(data: List[UInt8])"))
    with pytest.raises(BridgeFailed, match=r"a memoryview parameter is `Span\[E, _\]`"):
        bridge.refresh(out)
    (out / "port.mojo").write_text(VIEW_PORT.replace("total(data: Span[UInt8, _])", "total(data: Span[Int, _])"))
    with pytest.raises(BridgeFailed, match=r"a memoryview parameter is `Span\[E, _\]`"):
        bridge.refresh(out)


def test_record_refuses_writing_into_a_memoryview_and_diff_and_fuzz_check_a_port(tmp_path):
    unit = tmp_path / "views.py"
    unit.write_text(VIEW_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    (out / "port.mojo").write_text(VIEW_PORT)
    bridge.refresh(out)
    bridge.build(out)
    inputs = tmp_path / "in.jsonl"
    calls = [("total", [["B", [1]]]), ("dot", [["d", [1.0]], ["d", [2.0]]]), ("first", [["i", [3]]])]
    inputs.write_text("".join(json.dumps({"fn": fn, "args": [{"$memoryview": a} if isinstance(a, list) else a for a in args], "kwargs": {}}) + "\n"
                              for fn, args in calls))
    rec = tmp_path / "rec"
    report = record.record(str(unit), rec, inputs=inputs, count=60, require_named=False)
    assert read_recording(rec).unit["arrays"] == {"total": {"data": "B"}, "dot": {"a": "d", "b": "d"}, "first": {"data": "i"}}
    assert "no real call shows its format" in report.skipped["stash"]
    run = subprocess.run([sys.executable, "-m", "mojo_anything.diff", str(rec), str(out), "--target", str(unit)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    run = subprocess.run([sys.executable, "-m", "mojo_anything.fuzz", str(rec), str(out), "--target", str(unit), "--examples", "60"],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    writer = tmp_path / "writer.py"
    writer.write_text("def clear(data: memoryview) -> int:\n    if len(data):\n        data[0] = 0\n    return len(data)\n")
    inputs.write_text(json.dumps({"fn": "clear", "args": [{"$memoryview": ["B", [5, 6]]}], "kwargs": {}}) + "\n")
    with pytest.raises(record.RecordFailed, match=r"wrote into its memoryview or NumPy array argument #0: the port reads it only"):
        record.record(str(writer), tmp_path / "rec2", inputs=inputs, count=10)


def test_analyze_gives_a_memoryview_its_risk_and_blocks_what_record_refuses(tmp_path):
    from mojo_anything import analyze, capabilities

    unit = tmp_path / "mv.py"
    unit.write_text("def total(data: memoryview) -> int:\n    return len(data)\n\n\n"
                    "def rows(rs: list[memoryview]) -> int:\n    return len(rs)\n\n\n"
                    "class Box:\n    def __init__(self):\n        self.n: int = 0\n\n    def put(self, v: memoryview) -> int:\n        return self.n\n")
    report = analyze.analyze_unit(str(unit), ["total"], matrix=capabilities.load("1.3.0"))
    assert report["ported"] == ["total"] and "memoryview-span" in [f["what"] for f in report["findings"]]
    assert not [f for f in report["findings"] if "no Mojo form" in f["why"]]
    text = json.dumps(analyze.analyze_unit(str(unit), None, matrix=capabilities.load("1.3.0")), default=str)
    assert "has a memoryview inside the parameter rs" in text and "a method takes a memoryview (v)" in text


def test_record_keeps_the_originals_own_memoryview_behavior_and_refuses_returning_its_view(tmp_path):
    unit = tmp_path / "pk.py"
    unit.write_text("import copy\nimport pickle\n\n\ndef f(n: int) -> str:\n    try:\n        pickle.dumps(memoryview(b'ab'))\n        return 'pickled'\n"
                    "    except TypeError as e:\n        return 'TypeError: ' + str(e)\n\n\n"
                    "def g(n: int) -> str:\n    try:\n        copy.copy(memoryview(b'ab'))\n        return 'copied'\n    except TypeError as e:\n        return 'TypeError: ' + str(e)\n")
    record.record(str(unit), tmp_path / "rec", count=5)
    oks = {json.loads(line)["ok"] for line in (tmp_path / "rec" / "cases.jsonl").read_text().splitlines()}
    assert oks == {"TypeError: cannot pickle memoryview objects"}, oks
    for body in ("return v", "return v[1:]", "return (len(v), memoryview(v))", "return v.obj", "return [v.obj]"):
        shares = tmp_path / "shares.py"
        shares.write_text(f"def ident(v: memoryview) -> object:\n    {body}\n")
        inputs = tmp_path / "in.jsonl"
        inputs.write_text(json.dumps({"fn": "ident", "args": [{"$memoryview": ["B", [1, 2]]}], "kwargs": {}}) + "\n")
        with pytest.raises(record.RecordFailed, match="returned its memoryview argument, a view over the same memory or the object behind it"):
            record.record(str(shares), tmp_path / "rec2", inputs=inputs, count=5)


def test_record_and_the_runtime_agree_on_which_memoryviews_a_port_takes():
    from mojo_anything.cases import view_typecode
    from mojo_anything.port_runtime import array_element, view_element

    released = memoryview(b"x")
    released.release()
    views = [memoryview(array.array(tc, [1])) for tc in "bBhHiIlLqQfd"] + [
        memoryview(b"ab"), memoryview(b"ab").cast("c"), memoryview(b"abcd")[::2], memoryview(b"abcd").cast("B", (2, 2)),
        memoryview(b"abcdefgh").cast("e"), memoryview(b"abcdefgh").cast("?"), memoryview(b"abcdefgh").cast("P"), released]
    for view in views:
        typecode, element = view_typecode(view), view_element(view)
        assert isinstance(typecode, str) == isinstance(element, str), view
        if isinstance(typecode, str):
            assert array_element(typecode) == element
