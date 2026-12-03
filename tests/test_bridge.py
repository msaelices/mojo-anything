"""bridge: generated bindings and shim around a Mojo port. These tests build with mojo."""

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mojo_anything import bridge
from mojo_anything.bridge import BridgeFailed
from mojo_anything.bridge_runtime import PortCannotTake, PortError, exception_for

FIXTURES = Path(__file__).parent / "fixtures"
BRIDGEKIT = FIXTURES / "bridgekit" / "bridgekit.py"
TEXTKIT = FIXTURES / "textkit" / "textkit.py"


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def ported(tmp_path_factory):
    """bridgekit with a correct port.mojo, bridged and built once."""
    out = tmp_path_factory.mktemp("bridgekit")
    shutil.copy(FIXTURES / "bridgekit" / "port.mojo", out / "port.mojo")
    result = bridge.new(str(BRIDGEKIT), out)
    bridge.build(out)
    return out, result, load(out / "bridgekit_port.py", "bridgekit_port"), load(BRIDGEKIT, "bridgekit_original")


def outcome(fn, *args, **kwargs):
    try:
        return ("ok", fn(*args, **kwargs), type(fn(*args, **kwargs)).__name__)
    except Exception as e:  # noqa: BLE001
        return ("err", type(e).__name__, str(e))


CALLS = [
    ("describe", ("a",), {}),
    ("describe", ("a", "_"), {}),
    ("describe", ("a",), {"times": 3}),
    ("describe", ("a",), {"sep": "+", "times": None}),
    ("describe", (), {"name": "kw"}),
    ("divide", (1, 4), {}),
    ("divide", (1, 0), {}),
    ("stats", ([2.5, -1.0, 7.25],), {}),
    ("stats", ([],), {}),
    ("evens", (7,), {}),
    ("evens", (0,), {}),
    ("maybe", (True,), {}),
    ("maybe", (False,), {}),
    ("anything", ("ab",), {}),
    ("anything", (21,), {}),
    ("only_pos", (5,), {}),
    ("only_pos", (5, 1), {}),
]


@pytest.mark.parametrize(("fn", "args", "kwargs"), CALLS, ids=[f"{c[0]}{c[1]}{c[2]}" for c in CALLS])
def test_the_port_behaves_as_the_original_through_the_bridge(ported, fn, args, kwargs):
    _, _, port, original = ported
    assert outcome(getattr(port, fn), *args, **kwargs) == outcome(getattr(original, fn), *args, **kwargs)


def test_wrong_calls_fail_as_in_the_original(ported):
    _, _, port, original = ported
    for fn, args, kwargs in [("describe", (), {}), ("only_pos", (), {"a": 1}), ("describe", ("a",), {"nope": 1})]:
        with pytest.raises(TypeError) as theirs:
            getattr(original, fn)(*args, **kwargs)
        with pytest.raises(TypeError) as ours:
            getattr(port, fn)(*args, **kwargs)
        assert type(ours.value) is TypeError, "the shim must bind like the original, not the port's types"
        assert str(ours.value) == str(theirs.value)


def test_a_mutated_argument_reaches_the_callers_object(ported):
    _, _, port, _ = ported
    xs = [1, 2]
    alias = xs
    assert port.push(xs, 3) is None
    assert xs == [1, 2, 3] and alias is xs


@pytest.mark.parametrize(
    ("fn", "args", "why"),
    [
        ("divide", (1.0, 2), "a float, not an int"),
        ("divide", (True, 2), "a bool, not an int"),
        ("divide", (2**63, 1), "int-beyond-i64"),
        ("stats", ([1, 2.0],), "item 0 is an int, not a float"),
        ("stats", ((1.0,),), "a tuple, not a list"),
        ("describe", ("a",), "an int, not a str"),
    ],
)
def test_values_the_ports_types_cannot_hold_are_refused_not_converted(ported, fn, args, why):
    _, _, port, _ = ported
    kwargs = {"sep": 1} if fn == "describe" else {}
    with pytest.raises(PortCannotTake, match=why):
        getattr(port, fn)(*args, **kwargs)


def test_functions_record_leaves_out_are_not_bridged(ported):
    _, result, _, _ = ported
    assert result["skipped"] == {"callback": "calls its parameter fn (a callback)"}


def test_an_existing_port_is_never_overwritten(ported):
    out, result, _, _ = ported
    assert result["kept_port"]
    assert (out / "port.mojo").read_text() == (FIXTURES / "bridgekit" / "port.mojo").read_text()


def test_the_build_is_stale_when_a_source_changes(ported, tmp_path):
    out, _, _, _ = ported
    copy = tmp_path / "copy"
    shutil.copytree(out, copy)
    assert bridge.stale(copy) is None
    with open(copy / "port.mojo", "a") as f:
        f.write("\n# changed\n")
    assert "port.mojo" in bridge.stale(copy)


def test_stubs_fail_loudly_and_name_the_function(tmp_path):
    out = tmp_path / "textkit"
    bridge.new(str(TEXTKIT), out, functions=["slugify", "divide", "sort_in_place", "add"])
    stubs = (out / "port.mojo").read_text()
    assert "def slugify(text: String, sep: String, max_length: Optional[Int]) raises -> String:" in stubs
    assert "def sort_in_place(mut xs: List[Int]) raises:" in stubs
    assert "def add(a: PythonObject, b: PythonObject) raises -> PythonObject:" in stubs
    bridge.build(out)
    port = load(out / "textkit_port.py", "textkit_port")
    with pytest.raises(NotImplementedError, match="slugify is not ported yet"):
        port.slugify("x", max_length=2)


def test_refresh_follows_a_signature_changed_in_the_port(tmp_path):
    out = tmp_path / "textkit"
    bridge.new(str(TEXTKIT), out, functions=["divide"])
    port = (out / "port.mojo").read_text()
    port = port.replace("def divide(a: Int, b: Int) raises -> Float64:", "def divide(a: PythonObject, b: PythonObject) raises -> PythonObject:")
    port = port.replace('    raise Error("NotImplementedError: divide is not ported yet")', "    return a / b")
    (out / "port.mojo").write_text(port)
    bridge.build(out)
    shim = load(out / "textkit_port.py", "textkit_port_refreshed")
    assert shim.divide(1.5, 2) == 0.75
    with pytest.raises(PortError):  # a Python exception the port called back into loses its type
        shim.divide(1, 0)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (("def divide(a: Int, b: Int)", "def divide(a: Int)"), "takes 2 parameters"),
        (("def divide(a: Int, b: Int)", "def divide(a: Int, b: Dict[Int, Int])"), "cannot convert"),
        (("def divide(a: Int, b: Int)", "def divide(mut a: Int, b: Int)"), "cannot be written back"),
        (("def divide(", "def divided("), "divide: not defined"),
    ],
)
def test_refresh_refuses_a_port_that_does_not_match(tmp_path, change, message):
    out = tmp_path / "textkit"
    bridge.new(str(TEXTKIT), out, functions=["divide"])
    (out / "port.mojo").write_text((out / "port.mojo").read_text().replace(*change))
    with pytest.raises(BridgeFailed, match=message):
        bridge.refresh(out)


def test_a_function_named_that_cannot_be_bridged_fails(tmp_path):
    with pytest.raises(BridgeFailed, match="apply calls its parameter"):
        bridge.new(str(TEXTKIT), tmp_path / "x", functions=["apply"])


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("ValueError: bad", ValueError("bad")),
        ("ZeroDivisionError", ZeroDivisionError()),
        ("KeyError: 'k'", KeyError("'k'")),
        ("something broke", PortError("something broke")),
        ("NotAnException: x", PortError("NotAnException: x")),
        ("print: x", PortError("print: x")),
    ],
)
def test_error_messages_map_to_python_exceptions(message, expected):
    got = exception_for(message)
    assert type(got) is type(expected) and got.args == expected.args


def test_cli_new_and_build(tmp_path):
    root = Path(__file__).parent.parent
    out = tmp_path / "cli"
    for args in (["new", str(TEXTKIT), "--out", str(out), "--fn", "shout"], ["build", str(out)]):
        run = subprocess.run([sys.executable, "-m", "mojo_anything.bridge", *args], cwd=root, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
    assert json.loads((out / "bridge.json").read_text())["unit"] == "textkit.py"
