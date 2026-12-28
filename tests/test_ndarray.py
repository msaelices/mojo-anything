"""NumPy arrays at the bridge (#121, step 3b): read in place, no copy, as a memoryview is. The
dtype comes from the real calls record sees; the port takes `Span[E, _]`, a read-only span over the
array's memory, held for the call. The bridge tests build with mojo."""

import importlib.util
import json
import random
import subprocess
import sys
import typing
from pathlib import Path

import numpy as np
import numpy.typing as npt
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


def test_an_ndarray_is_recorded_with_its_dtype_and_what_cannot_be_says_why():
    assert encode_value(np.array([1, -2], dtype=np.int16)) == {"$ndarray": ["int16", [1, -2]]}
    back = decode_value({"$ndarray": ["uint64", [{"$int": str(2**64 - 1)}]]})
    assert back.dtype == np.uint64 and back.tolist() == [2**64 - 1] and back.flags.writeable
    assert decode_value({"$ndarray": ["float32", []]}).dtype == np.float32
    for bad, why in [(np.zeros((2, 2)), "of 2 dimensions"), (np.arange(4)[::2], "with strides"), (np.zeros(2, dtype=">i4"), "non-native byte order"),
                     (np.zeros(2, dtype=bool), "dtype bool"), (np.zeros(2, dtype=np.float16), "dtype float16"),
                     (np.zeros(2, dtype=np.complex128), "dtype complex128")]:
        with pytest.raises(Exception, match=why):
            encode_value(bad)
    for bad in (["bool", []], ["int8"], ["int8", "1"]):
        with pytest.raises(RecordingError, match=r"\$ndarray needs \[dtype, \[items\]\]"):
            decode_value({"$ndarray": bad})
    with pytest.raises(RecordingError, match="OverflowError"):
        decode_value({"$ndarray": ["int8", [300]]})


def test_the_dtype_comes_from_real_calls_and_fuzz_draws_it():
    def f(a: npt.NDArray[np.int32], k: int) -> int:
        return k

    def g(a: np.ndarray) -> int:
        return 0

    assert generate.shape_of(np.ndarray) == "ndarray" and generate.params_of(f)[0].shape == "ndarray"
    assert generate.array_typecodes(g, [([np.zeros(2, dtype=np.uint8)], {})]) == {"a": "uint8"}
    drawn = [args[0] for args, _ in generate.calls_for(f, 30, 0, typecodes={"a": "int32"})]
    assert all(type(v) is np.ndarray and v.dtype == np.int32 for v in drawn) and any(np.iinfo(np.int32).max in v for v in drawn)
    with pytest.raises(generate.Unrecordable, match="no real call shows its dtype"):
        generate.array_typecodes(g, [])
    with pytest.raises(generate.Unrecordable, match="NumPy arrays of dtypes int16, int8 for a"):
        generate.array_typecodes(g, [([np.zeros(1, np.int8)], {}), ([np.zeros(1, np.int16)], {})])
    with pytest.raises(generate.Unrecordable, match=r"is given a NumPy array of 2 dimensions \(only one is taken\) for a"):
        generate.array_typecodes(g, [([np.zeros((2, 2))], {})])
    # An NDArray hint's dtype is one more source, without real calls; one that clashes with theirs is refused.
    assert generate.array_typecodes(f, []) == {"a": "int32"}
    with pytest.raises(generate.Unrecordable, match=r"NumPy arrays of dtypes int32 \(its hint\), int64 for a"):
        generate.array_typecodes(f, [([np.zeros(1, np.int64), 1], {})])

    def grid(a: np.ndarray[tuple[int, int], np.dtype[np.int8]]) -> int:
        return 0

    def line(a: np.ndarray[tuple[int], np.dtype[np.int8]]) -> int:
        return 0

    with pytest.raises(generate.Unrecordable, match="hints an array of 2 dimensions"):
        generate.array_typecodes(grid, [])
    assert generate.array_typecodes(line, []) == {"a": "int8"}

    def anyshape(a: np.ndarray[tuple[typing.Any, ...], np.dtype[np.int32]], b: np.ndarray[tuple[int, ...], np.dtype[np.uint8]]) -> int:
        return 0

    assert generate.array_typecodes(anyshape, []) == {"a": "int32", "b": "uint8"}

    def h(a: list[np.ndarray]) -> None:
        pass

    with pytest.raises(generate.Unrecordable, match="has a NumPy array inside the parameter a"):
        generate.array_typecodes(h, [])
    params = {"f": [{"name": "a", "kind": "positional", "shape": "ndarray", "has_default": False}]}
    fuzz.with_typecodes(params, {"f": {"a": "float32"}})
    assert params["f"][0]["shape"] == ["ndarray", "float32"]
    seen = []

    @settings(max_examples=30, database=None)
    @given(fuzz.strategy(["ndarray", "uint16"]))
    def draw(value):
        seen.append(value)

    draw()
    assert all(type(v) is np.ndarray and v.dtype == np.uint16 for v in seen) and any(len(v) for v in seen)


def test_diff_gate_and_the_runtime_check_an_ndarray():
    first = diff.first_difference({"$ndarray": ["int32", [1, 2]]}, {"$ndarray": ["int32", [1, 3]]}, "result", None)
    assert first[0] == "result[1]" and "2 expected, got 3" in first[1]
    first = diff.first_difference({"$ndarray": ["int32", []]}, {"$ndarray": ["int64", []]}, "result", None)
    assert "a NumPy array of dtype 'int32' expected, got one of 'int64'" in first[1]
    rng = random.Random(0)
    for _ in range(10):
        changed, nudged = gate.nudge(np.array([255, 0], dtype=np.uint8), rng)
        assert changed and type(nudged) is np.ndarray and nudged.dtype == np.uint8
    t = parse("NDArray[Int32]")
    assert t.shown == "Span[Int32, _]" and parse(t.spelled) == t
    assert fits(np.zeros(2, dtype=np.int32), t) is None
    readonly = np.zeros(2, dtype=np.int32)
    readonly.flags.writeable = False
    assert fits(readonly, t) is None
    assert "Int64 items), not one of Int32 items" in fits(np.zeros(1, dtype=np.int64), t)
    assert fits([1], t) == "a list, not a NumPy array (numpy.ndarray)"
    assert fits(np.ma.zeros(2, dtype=np.int32), t).endswith("not a NumPy array (numpy.ndarray)")  # a subclass
    assert "with strides" in fits(np.zeros(4, dtype=np.int32)[::2], t)


def test_record_and_the_runtime_agree_on_which_ndarrays_a_port_takes():
    from mojo_anything.cases import NUMPY_DTYPES, ndarray_dtype
    from mojo_anything.port_runtime import ndarray_element

    values = [np.zeros(2, dtype=d) for d in NUMPY_DTYPES] + [
        np.zeros(2, dtype=bool), np.zeros(2, dtype=np.float16), np.zeros(2, dtype=np.complex64), np.zeros(2, dtype=">u2"),
        np.zeros((2, 2), dtype=np.int8), np.arange(6, dtype=np.int8)[::3], np.zeros(2, dtype="U3"), np.zeros(2, dtype=object),
        np.frombuffer(b"\x00" + bytes(16), dtype=np.int64, offset=1)]
    for value in values:
        dtype, element = ndarray_dtype(value), ndarray_element(value)
        assert isinstance(dtype, str) == isinstance(element, str), value.dtype
        if isinstance(dtype, str):
            assert element == {"i": "Int", "u": "UInt", "f": "Float"}[value.dtype.kind] + str(8 * value.dtype.itemsize)


NDARRAY_UNIT = """\
import numpy as np
import numpy.typing as npt


def isum(xs: np.ndarray) -> int:
    return sum(int(x) for x in xs)


def first(xs: npt.NDArray[np.int64]) -> int:
    return int(xs[0])


def nonneg(xs: np.ndarray, ys: np.ndarray) -> int:
    if len(xs) != len(ys):
        raise ValueError("lengths differ")
    return sum(1 for x, y in zip(xs, ys) if x >= 0 and y >= 0)


def stash(xs: np.ndarray, into: bytearray) -> int:
    into.append(1)
    return len(xs)
"""

NDARRAY_PORT = """\
def isum(xs: Span[Int16, _]) raises -> Int:
    var t = 0
    for x in xs:
        t += Int(x)
    return t


def first(xs: Span[Int64, _]) raises -> Int:
    if len(xs) == 0:
        raise Error("IndexError: index 0 is out of bounds for axis 0 with size 0")
    return Int(xs[0])


def nonneg(xs: Span[Float64, _], ys: Span[Float64, _]) raises -> Int:
    if len(xs) != len(ys):
        raise Error("ValueError: lengths differ")
    var n = 0
    for i in range(len(xs)):
        if xs[i] >= 0 and ys[i] >= 0:
            n += 1
    return n


def stash(xs: Span[UInt8, _], mut into: List[UInt8]) raises -> Int:
    into.append(1)
    return len(xs)
"""


def test_an_ndarray_is_read_in_place_and_released_after_the_call(tmp_path):
    unit = tmp_path / "nd.py"
    unit.write_text(NDARRAY_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    stub = (out / "port.mojo").read_text()
    assert "def isum(xs: PythonObject) raises -> Int:" in stub and "NumPy array: xs; declare each `Span[E, _]`" in stub
    (out / "port.mojo").write_text(NDARRAY_PORT)
    assert bridge.refresh(out) == []
    bridge.build(out)
    port = load(out / "nd_port.py", "nd_port")
    for data in ([], [1], list(range(-300, 300)), [7] * 1_000_000):
        assert port.isum(np.array(data, dtype=np.int16)) == sum(data)
    readonly = np.arange(10, dtype=np.int16)
    readonly.flags.writeable = False
    assert port.isum(readonly) == 45
    # Nothing stays held after the call, nor after the port raised: the array's references are
    # what they were, and a resize that checks them succeeds (refcheck=False would pass anyway).
    a = np.array([-7, 1], dtype=np.int64)
    before = sys.getrefcount(a)
    assert port.first(a) == -7 and sys.getrefcount(a) == before
    a.resize(3)
    with pytest.raises(IndexError):
        port.first(np.zeros(0, dtype=np.int64))
    xs = np.array([1.0, -1.0, 2.0])
    before = sys.getrefcount(xs)
    with pytest.raises(ValueError, match="lengths differ"):
        port.nonneg(xs, np.zeros(1))
    assert sys.getrefcount(xs) == before
    xs.resize(4)
    unaligned = np.frombuffer(b"\x00" + bytes(16), dtype=np.int64, offset=1)
    with pytest.raises(TypeError, match="not aligned"):
        port.first(unaligned)
    assert port.nonneg(np.array([1.0, -1.0, np.nan]), np.ones(3)) == 1
    with pytest.raises(TypeError, match=r"takes xs: Span\[Int16, _\], got a NumPy array of dtype int32"):
        port.isum(np.zeros(1, dtype=np.int32))
    with pytest.raises(TypeError, match="with strides"):
        port.isum(np.zeros(4, dtype=np.int16)[::2])
    with pytest.raises(TypeError, match="of 2 dimensions"):
        port.isum(np.zeros((2, 2), dtype=np.int16))
    with pytest.raises(TypeError, match=r"not a NumPy array \(numpy.ndarray\)"):
        port.isum(memoryview(b"ab").cast("h"))
    held = bytearray(b"abc")
    with pytest.raises(TypeError, match="gets a NumPy array over into for xs"):
        port.stash(np.frombuffer(held, dtype=np.uint8), held)
    other = bytearray(b"xy")
    assert port.stash(np.zeros(3, dtype=np.uint8), other) == 3 and other == bytearray(b"xy\x01")
    # Called without the shim, the runtime checks the array before holding it.
    with pytest.raises(Exception, match="a NumPy array of Int16 items expected"):
        port._mojo_anything_ext.isum(np.zeros(1, dtype=np.int32))
    with pytest.raises(Exception, match="a NumPy array of Float64 items expected"):
        port._mojo_anything_ext.nonneg(np.zeros(1), memoryview(b"x"))
    (out / "port.mojo").write_text(NDARRAY_PORT.replace("def isum(xs: Span", "def isum(mut xs: Span"))
    with pytest.raises(BridgeFailed, match="not mut: the port reads the caller's memory"):
        bridge.refresh(out)
    (out / "port.mojo").write_text(NDARRAY_PORT.replace("isum(xs: Span[Int16, _])", "isum(xs: List[Int16])"))
    with pytest.raises(BridgeFailed, match=r"a NumPy array parameter is `Span\[E, _\]`, E its dtype's element type"):
        bridge.refresh(out)


def test_record_diff_and_fuzz_check_a_port_and_record_refuses_what_no_port_can_match(tmp_path):
    unit = tmp_path / "nd.py"
    unit.write_text(NDARRAY_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    (out / "port.mojo").write_text(NDARRAY_PORT)
    bridge.refresh(out)
    bridge.build(out)
    inputs = tmp_path / "in.jsonl"
    calls = [("isum", [["int16", [1]]]), ("first", [["int64", [3]]]), ("nonneg", [["float64", [1.0]], ["float64", [2.0]]])]
    inputs.write_text("".join(json.dumps({"fn": fn, "args": [{"$ndarray": a} for a in args], "kwargs": {}}) + "\n" for fn, args in calls))
    rec = tmp_path / "rec"
    report = record.record(str(unit), rec, inputs=inputs, count=60, require_named=False)
    assert read_recording(rec).unit["arrays"] == {"isum": {"xs": "int16"}, "first": {"xs": "int64"}, "nonneg": {"xs": "float64", "ys": "float64"}}
    assert "no real call shows its dtype" in report.skipped["stash"]
    run = subprocess.run([sys.executable, "-m", "mojo_anything.diff", str(rec), str(out), "--target", str(unit)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    run = subprocess.run([sys.executable, "-m", "mojo_anything.fuzz", str(rec), str(out), "--target", str(unit), "--examples", "60"],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    one = tmp_path / "in1.jsonl"
    one.write_text(json.dumps({"fn": "f", "args": [{"$ndarray": ["uint8", [5, 6]]}], "kwargs": {}}) + "\n")
    for body, why in [("xs[0:1] = 0\n    return 0", "wrote into its memoryview or NumPy array argument #0"),
                      ("return xs", "returned its NumPy array argument"), ("return xs[1:]", "returned its NumPy array argument"),
                      ("return [xs[:1]]", "returned its NumPy array argument"), ("return xs.data", "returned its NumPy array argument")]:
        other = tmp_path / "other.py"
        other.write_text(f"import numpy as np\n\n\ndef f(xs: np.ndarray) -> object:\n    {body}\n")
        with pytest.raises(record.RecordFailed, match=why):
            record.record(str(other), tmp_path / "rec2", inputs=one, count=5)


def test_describe_and_analyze_take_an_ndarray_parameter_and_refuse_a_method_s(tmp_path):
    from mojo_anything import analyze, capabilities

    unit = tmp_path / "nd.py"
    unit.write_text("import numpy as np\n\n\ndef total(xs: np.ndarray) -> int:\n    return len(xs)\n\n\n"
                    "def rows(rs: list[np.ndarray]) -> int:\n    return len(rs)\n\n\n"
                    "class Box:\n    def __init__(self):\n        self.n: int = 0\n\n    def put(self, v: np.ndarray) -> int:\n        return self.n\n")
    module = load(unit, "nd_describe")
    assert describe.describe(module.total, module)["params"][0].get("ndarray")
    grid = tmp_path / "grid.py"
    grid.write_text("import numpy as np\n\n\ndef grid(xs: np.ndarray[tuple[int, int], np.dtype[np.int8]]) -> int:\n    return 0\n")
    assert "hints an array of 2 dimensions" in json.dumps(analyze.analyze_unit(str(grid), None, matrix=capabilities.load("1.3.0")))
    with pytest.raises(generate.Unrecordable, match=r"a method takes a NumPy array \(v\)"):
        describe.describe(module.Box().put, module, method=True)
    report = analyze.analyze_unit(str(unit), ["total"], matrix=capabilities.load("1.3.0"))
    assert report["ported"] == ["total"] and "ndarray-span" in [f["what"] for f in report["findings"]]
    assert not [f for f in report["findings"] if "no Mojo form" in f["why"]]
    text = json.dumps(analyze.analyze_unit(str(unit), None, matrix=capabilities.load("1.3.0")), default=str)
    assert "has a NumPy array inside the parameter rs" in text and "a method takes a NumPy array (v)" in text
