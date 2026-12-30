"""bridge: generated bindings and shim around a Mojo port. These tests build with mojo."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mojo_anything import bridge, mojo_types
from mojo_anything.bridge import BridgeFailed
from mojo_anything.port_runtime import PortError, exception_for

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parent.parent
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
    ("main", (1,), {}),
    ("quoted", ("a",), {}),
    ("lookup", ({"a": 1}, "a"), {}),
    ("lookup", ({"a": 1}, "b"), {}),  # KeyError('b'), through python_call
    ("lookup", ({}, []), {}),  # TypeError: unhashable type
]


@pytest.mark.parametrize(("fn", "args", "kwargs"), CALLS, ids=[f"{c[0]}{c[1]}{c[2]}" for c in CALLS])
def test_the_port_behaves_as_the_original_through_the_bridge(ported, fn, args, kwargs):
    _, _, port, original = ported
    assert outcome(getattr(port, fn), *args, **kwargs) == outcome(getattr(original, fn), *args, **kwargs)


def test_a_python_exception_keeps_its_class_only_through_python_call(ported):
    _, _, port, _ = ported
    with pytest.raises(KeyError) as kept:
        port.lookup({"a": 1}, "b")
    assert kept.value.args == ("b",)
    with pytest.raises(port._mojo_anything_rt.PortError, match="unsupported operand"):  # x * 2 straight on a PythonObject
        port.anything(None)


class _BadStr(ValueError):
    def __str__(self):
        raise RuntimeError("no text")


class _Raising:
    """A table whose lookup raises the exception it was given."""

    def __init__(self, exception):
        self.exception = exception

    def __getitem__(self, key):
        raise self.exception


@pytest.mark.parametrize("exception", [ValueError("lone \ud800 surrogate"), _BadStr("x"), ValueError("a\0b")],
                         ids=["surrogate", "str-raises", "nul"])
def test_an_exception_mojo_cannot_read_still_reaches_the_caller_as_itself(ported, exception):
    """Mojo aborts on the first two and cuts the third at the NUL (#89): python_call hands Mojo a
    text it reads whole, and the shim raises the original."""
    _, _, port, _ = ported
    with pytest.raises(type(exception)) as raised:
        port.lookup(_Raising(exception), 0)
    assert raised.value is exception
    with pytest.raises(port._mojo_anything_rt.PortError):  # not an Exception: not kept, and no abort either
        port.lookup(_Raising(KeyboardInterrupt("\ud800")), 0)


class _ReadOnce(ValueError):
    """A text that reads once: Mojo must not read it a second time."""

    def __str__(self):
        self.reads = getattr(self, "reads", 0) + 1
        if self.reads > 1:
            raise RuntimeError("read twice")
        return "once"


def test_an_exception_text_is_read_once(ported):
    _, _, port, _ = ported
    exception = _ReadOnce()
    with pytest.raises(_ReadOnce) as raised:
        port.lookup(_Raising(exception), 0)
    assert raised.value is exception


_ALONE = """
import sys
sys.path.insert(0, sys.argv[1])
import bridgekit_port as port
assert port.divide(1, 4) == 0.25, port.divide(1, 4)
try:
    port.lookup({"a": 1}, "b")
except KeyError as e:
    assert e.args == ("b",), e.args
else:
    raise AssertionError("no KeyError")
assert not [m for m in sys.modules if m.startswith("mojo_anything")]
print("alone")
"""


def test_a_port_folder_copied_anywhere_runs_without_mojo_anything(ported, tmp_path):
    """The port ships as its folder: copied out of the repository, with only Python's standard
    library (no site packages, no PYTHONPATH), its shim imports, a call returns and a kept
    exception keeps its class."""
    out, _, _, _ = ported
    copy = tmp_path / "shipped"
    shutil.copytree(out, copy, ignore=shutil.ignore_patterns("__pycache__"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    run = subprocess.run([sys.executable, "-I", "-S", "-c", _ALONE, str(copy)], capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
    assert run.returncode == 0 and run.stdout.strip() == "alone", run.stdout + run.stderr


def test_two_copies_of_one_port_share_one_runtime(ported, tmp_path):
    """Two folders of the same port in one process, or one whose extension is not built, leave the
    first one's python_call working; a copy with another runtime is refused, not mixed in."""
    out, _, port, _ = ported
    for name in ("b", "unbuilt", "other"):
        shutil.copytree(out, tmp_path / name, ignore=shutil.ignore_patterns("__pycache__"))
    other = load(tmp_path / "b" / "bridgekit_port.py", "bridgekit_port_b")
    (tmp_path / "unbuilt" / "_mojo_bridgekit.so").unlink()
    with pytest.raises(ImportError, match="not built"):
        load(tmp_path / "unbuilt" / "bridgekit_port.py", "bridgekit_port_unbuilt")
    for shim in (port, other):
        with pytest.raises(KeyError):
            shim.lookup({"a": 1}, "b")
    runtime = tmp_path / "other" / "_mojo_bridgekit_rt.py"
    runtime.write_text(runtime.read_text() + "\n# another version\n")
    with pytest.raises(ImportError, match="differs from"):
        load(tmp_path / "other" / "bridgekit_port.py", "bridgekit_port_other")
    with pytest.raises(KeyError):
        port.lookup({"a": 1}, "b")


def test_two_unreadable_exceptions_are_not_taken_for_each_other():
    from mojo_anything import port_runtime as rt

    def unreadable():
        raise _BadStr("x")

    def port_lets_the_first_through():
        try:
            rt.python_call(unreadable)
        except Exception as first:
            try:
                rt.python_call(unreadable)
            except Exception:
                pass
            raise Exception(str(first)) from None

    with pytest.raises(PortError):  # the second one is kept; the first one's text is its own
        rt.call(port_lets_the_first_through)

    def port_handles_one_then_lets_an_interrupt_through():
        try:
            rt.python_call(int, "zz")
        except Exception as handled:
            text = str(handled)

        def interrupt():
            raise KeyboardInterrupt(text)  # same text as the handled one

        try:
            rt.python_call(interrupt)
        except Exception as e:
            raise Exception(str(e)) from None

    with pytest.raises(PortError):
        rt.call(port_handles_one_then_lets_an_interrupt_through)


def test_a_kept_exception_is_raised_only_for_the_same_error():
    from mojo_anything import port_runtime as rt

    def port_lets_it_through():
        try:
            rt.python_call(int, "zz")
        except Exception as e:  # what the port sees: a PythonError with the text
            raise Exception(str(e)) from None  # what the extension raises: the Mojo error's text

    def port_handles_it_then_fails():
        try:
            rt.python_call(int, "zz")
        except Exception:
            pass
        raise Exception("KeyError: k")

    def port_fails_with_the_same_text():
        raise Exception("invalid literal for int() with base 10: 'zz'")

    def chained():
        try:
            {}["inner"]
        except KeyError as inner:
            raise ValueError("outer") from inner

    def port_lets_a_chained_one_through():
        try:
            rt.python_call(chained)
        except Exception as e:
            raise Exception(str(e)) from None

    with pytest.raises(ValueError, match="invalid literal"):
        rt.call(port_lets_it_through)
    with pytest.raises(KeyError):
        rt.call(port_handles_it_then_fails)
    with pytest.raises(PortError):  # what an earlier call kept is gone: only this call's own count
        rt.call(port_fails_with_the_same_text)
    with pytest.raises(ValueError) as outer:
        rt.call(port_lets_a_chained_one_through)
    assert isinstance(outer.value.__cause__, KeyError)  # its own chain, as the original raised it


def test_wrong_calls_fail_as_in_the_original(ported):
    _, _, port, original = ported
    for fn, args, kwargs in [("describe", (), {}), ("only_pos", (), {"a": 1}), ("describe", ("a",), {"nope": 1})]:
        with pytest.raises(TypeError) as theirs:
            getattr(original, fn)(*args, **kwargs)
        with pytest.raises(TypeError) as ours:
            getattr(port, fn)(*args, **kwargs)
        assert type(ours.value) is TypeError, "the shim must bind like the original, not the port's types"
        assert str(ours.value) == str(theirs.value)


def test_changes_before_an_error_reach_the_caller_as_in_the_original(ported):
    _, _, port, original = ported
    theirs, ours = [0], [0]
    with pytest.raises(ValueError):
        original.push_then_fail(theirs)
    with pytest.raises(ValueError):
        port.push_then_fail(ours)
    assert ours == theirs == [0, 1]


def test_the_same_list_for_two_parameters_is_refused(ported):
    _, _, port, _ = ported
    xs = [0]
    with pytest.raises(port._mojo_anything_rt.PortCannotTake, match="same list for xs and ys"):
        port.twice(xs, xs)
    ys = [0]
    port.twice(xs, ys)
    assert (xs, ys) == ([0, 1], [0, 2])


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
        ("quoted", ("\udc80",), "lone surrogates"),
    ],
)
def test_values_the_ports_types_cannot_hold_are_refused_not_converted(ported, fn, args, why):
    _, _, port, _ = ported
    kwargs = {"sep": 1} if fn == "describe" else {}
    with pytest.raises(port._mojo_anything_rt.PortCannotTake, match=why):
        getattr(port, fn)(*args, **kwargs)


def test_functions_record_leaves_out_are_not_bridged(ported):
    _, result, _, _ = ported
    assert result["skipped"] == {"callback": "calls its parameter fn (a callback)"}


def test_an_existing_port_is_never_overwritten(ported):
    out, result, _, _ = ported
    assert result["kept_port"]
    assert (out / "port.mojo").read_text() == (FIXTURES / "bridgekit" / "port.mojo").read_text()


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        (lambda d: open(d / "port.mojo", "a").write("\n# changed\n"), "changed since the last build: port.mojo"),
        (lambda d: (d / "helpers").mkdir() or (d / "helpers" / "h.mojo").write_text("def h(): pass\n"), "helpers/h.mojo"),
        (lambda d: (d / "hp.mojoc").write_bytes(b"precompiled"), "hp.mojoc"),
        (lambda d: _edit(d / "bridgekit_port.py", "def maybe(flag):", "def maybe(flag):\n    return 1 if flag else None"), "bridgekit_port.py"),
        (lambda d: _edit(d / "bridge.json", '"default": "\'-\'"', '"default": "\'+\'"'), "bridge.json"),
        (lambda d: (d / "_mojo_bridgekit.so").write_bytes(b"not it"), "_mojo_bridgekit.so is missing or was not made"),
        (lambda d: (d / "build.json").unlink(), "not built"),
        (lambda d: (d / "bridgekit_port.py").unlink(), "bridgekit_port.py"),
    ],
    ids=["port", "new-helper", "precompiled", "shim", "bridge.json", "extension", "no-build", "deleted"],
)
def test_check_refuses_a_folder_that_is_not_what_was_built(ported, tmp_path, tamper, message):
    out, _, _, _ = ported
    copy = tmp_path / "copy"
    shutil.copytree(out, copy)
    assert bridge.check(copy) is None
    tamper(copy)
    assert message in bridge.check(copy)


def test_check_refuses_a_shim_edited_and_rehashed(ported, tmp_path):
    out, _, _, _ = ported
    copy = tmp_path / "copy"
    shutil.copytree(out, copy)
    _edit(copy / "bridgekit_port.py", "def maybe(flag):", "def maybe(flag):\n    return 1 if flag else None")
    info = json.loads((copy / "build.json").read_text())
    info["sources"] = bridge.sources(copy, info["extension"])
    (copy / "build.json").write_text(json.dumps(info))
    assert "bridgekit_port.py is not what bridge generates" in bridge.check(copy)


def test_check_recomputes_the_calls_into_python(ported, tmp_path):
    out, _, _, _ = ported
    copy = tmp_path / "copy"
    shutil.copytree(out, copy)
    info = json.loads((copy / "build.json").read_text())
    info["python_calls"] = ["port.mojo:1: made up"]
    (copy / "build.json").write_text(json.dumps(info))
    assert "calls into Python" in bridge.check(copy)


def test_check_with_the_target_sees_a_changed_original(ported, tmp_path):
    out, _, _, _ = ported
    copy = tmp_path / "copy"
    shutil.copytree(out, copy)
    unit = tmp_path / "bridgekit.py"
    unit.write_text(BRIDGEKIT.read_text().replace('sep: str = "-"', 'sep: str = "+"'))
    assert bridge.check(copy, str(BRIDGEKIT)) is None
    assert "no longer describes" in bridge.check(copy, str(unit))


def test_only_the_built_extension_is_loaded(ported, tmp_path):
    out, _, _, _ = ported
    copy = tmp_path / "copy"
    shutil.copytree(out, copy)
    shutil.copy(copy / "_mojo_bridgekit.so", copy / "_mojo_bridgekit.cpython-313-x86_64-linux-gnu.so")
    (copy / "_mojo_bridgekit.so").unlink()
    with pytest.raises(ImportError, match="_mojo_bridgekit.so is not built"):
        load(copy / "bridgekit_port.py", "bridgekit_port_planted")


def test_direct_calls_into_python_are_reported(tmp_path):
    out = tmp_path / "textkit"
    bridge.new(str(TEXTKIT), out, functions=["divide"])
    _edit(out / "port.mojo", '    raise Error("NotImplementedError: divide is not ported yet")',
          '    var m = Python.import_module("textkit")  # "Python.evaluate" in a comment is not a call\n    return Float64(py=m.divide(a, b))')
    _edit(out / "port.mojo", "# Other .mojo files", "from std.python import Python\n# Other .mojo files")
    info = bridge.build(out)
    lines = (out / "port.mojo").read_text().splitlines()
    imp = next(i for i, text in enumerate(lines, start=1) if "import Python" in text)
    call = next(i for i, text in enumerate(lines, start=1) if "import_module" in text)
    assert info["python_calls"] == [f"port.mojo:{imp}: from std.python import", f"port.mojo:{call}: Python.import_module"]
    assert any("reaches Python or native code directly" in w for w in info["warnings"])


@pytest.mark.parametrize(
    "line",
    [
        "from std.python import Python as P",
        "from std.python import PythonObject, Python",
        "import std.python",
        "from std import python",
        'var f = external_call["getenv", Int]()',
        "var h = OwnedDLHandle()",
    ],
)
def test_other_ways_into_python_or_native_code_are_reported(tmp_path, line):
    (tmp_path / "helper.mojo").write_text(f"# a helper\n{line}\n")
    assert len(bridge.python_calls(tmp_path, set())) == 1


def test_compiled_mojo_cannot_be_scanned_and_is_reported(tmp_path):
    (tmp_path / "hp.mojoc").write_bytes(b"precompiled")
    assert bridge.python_calls(tmp_path, set()) == ["hp.mojoc: compiled Mojo, which cannot be checked for calls into Python"]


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
    port = "from std.python import PythonObject\n" + port
    (out / "port.mojo").write_text(port)
    bridge.build(out)
    shim = load(out / "textkit_port.py", "textkit_port_refreshed")
    assert shim.divide(1.5, 2) == 0.75
    with pytest.raises(shim._mojo_anything_rt.PortError):  # a Python exception the port called back into loses its type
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


def test_refresh_knows_a_bytes_from_a_list(tmp_path):
    unit = tmp_path / "mixed.py"
    unit.write_text("def first(data: bytes, xs: list[int]) -> int:\n    return data[0] + xs[0]\n")
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    stub = (out / "port.mojo").read_text()
    assert "def first(data: List[UInt8], xs: List[Int]) raises -> Int:" in stub
    (out / "port.mojo").write_text(stub.replace("data: List[UInt8]", "mut data: List[UInt8]"))
    # A bytearray now: every bytes is refused at the call, so refresh says to drop `mut`.
    assert any("takes a bytes for data, which `mut data: List[UInt8]` refuses" in w for w in bridge.refresh(out))
    assert '_mojo_anything_rt.check(data, "mut List[UInt8]", "first", "data")' in (out / "mixed_port.py").read_text()
    (out / "port.mojo").write_text(stub.replace("xs: List[Int]", "xs: List[UInt8]"))
    assert any("xs is List[UInt8], which takes a bytes" in w for w in bridge.refresh(out))


def test_a_parameter_named_like_the_shims_helpers_is_refused(tmp_path):
    unit = tmp_path / "shadow.py"
    unit.write_text("def shadow(_mojo_anything_rt: int) -> int:\n    return 1\n")
    with pytest.raises(BridgeFailed, match="cannot be used"):
        bridge.new(str(unit), tmp_path / "out")


def test_a_default_the_ports_type_cannot_hold_warns(tmp_path):
    unit = tmp_path / "big.py"
    unit.write_text("def big(x: int = 2**70) -> int:\n    return x\n")
    result = bridge.new(str(unit), tmp_path / "out")
    assert any("default of x" in w and "int-beyond-i64" in w for w in result["warnings"])


def test_parse_port_reads_odd_but_valid_signatures():
    port = bridge.parse_port(
        'def one(x: Int) -> Int: return x\n'
        'def two(sep: String = "#(", n: Int = 1) raises -> String:\n    return sep\n'
        'comptime doc = """\ndef three(x: Int) -> Int:\n"""\n'
        "def four[T: AnyType](x: T) raises -> Int:\n    return 1\n"
    )
    assert port["one"]["params"] == [("x", False, "Int")] and port["one"]["returns"] == "Int"
    assert port["two"]["params"] == [("sep", False, "String"), ("n", False, "Int")]
    assert "three" not in port
    assert port["four"]["parametric"]


def test_a_function_named_that_cannot_be_bridged_fails(tmp_path):
    with pytest.raises(BridgeFailed, match="apply calls its parameter"):
        bridge.new(str(TEXTKIT), tmp_path / "x", functions=["apply"])


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("ValueError: bad", ValueError("bad")),
        ("ZeroDivisionError", ZeroDivisionError()),
        ("KeyError: k", KeyError("k")),
        ("something broke", PortError("something broke")),
        ("SystemExit: 0", PortError("SystemExit: 0")),
        ("KeyboardInterrupt", PortError("KeyboardInterrupt")),
        ("UnicodeDecodeError: x", PortError("UnicodeDecodeError: x")),
        ("ExceptionGroup: x", PortError("ExceptionGroup: x")),
        ("PortCannotTake: x", PortError("PortCannotTake: x")),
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


def test_a_python_object_the_port_builds_itself_is_a_call(tmp_path):
    """#42: only a PythonObject parameter or result of a bridged function declares Python."""
    (tmp_path / "bridge.json").write_text(json.dumps({"functions": {"f": {}, "g": {}, "h": {}}}))
    (tmp_path / "port.mojo").write_text(
        "from std.python import PythonObject\n"
        "\n"
        "comptime TABLE = PythonObject\n"  # module level
        "\n"
        "\n"
        "def f(x: PythonObject) raises -> Int:\n"  # declared: its body may use Python
        "    return Int(py=PythonObject(x).bit_length())\n"
        "\n"
        "\n"
        "def g(x: Int) raises -> Int:\n"  # nothing crosses as PythonObject
        "    return Int(py=PythonObject(x).bit_length())\n"
        "\n"
        "\n"
        "def h(x: Int) raises -> Int:\n"  # reaches Python through a declared function
        "    return f(x)\n"
        "\n"
        "\n"
        "def helper(x: PythonObject) -> PythonObject:\n"  # not bridged: declares nothing
        "    return x\n"
    )
    hits = bridge.python_calls(tmp_path, set())
    assert hits == ["port.mojo:3: PythonObject", "port.mojo:11: PythonObject", "port.mojo:15: f",
                    "port.mojo:18: PythonObject"], hits


def _calls(tmp_path, port: str, bridged=("f", "g"), **helpers) -> list[str]:
    (tmp_path / "bridge.json").write_text(json.dumps({"functions": {n: {} for n in bridged}}))
    (tmp_path / "port.mojo").write_text(port)
    for name, text in helpers.items():
        (tmp_path / f"{name}.mojo").write_text(text)
    return bridge.python_calls(tmp_path, set())


DECLARED = "def f(a: PythonObject, b: Int) raises -> Int:\n    return Int(py=a) + b\n\n\n"


def test_a_python_object_in_a_default_does_not_declare_the_function(tmp_path):
    port = "def g(s: String = String(PythonObject())) raises -> String:\n    return String(py=PythonObject(s).upper())\n"
    assert _calls(tmp_path, port) == ["port.mojo:1: PythonObject", "port.mojo:2: PythonObject"]


def test_a_declared_function_reached_by_reference_or_a_split_call_is_a_call(tmp_path):
    assert _calls(tmp_path, DECLARED + "def g(n: Int) raises -> Int:\n    var h = f\n    return h(n, 0)\n") == ["port.mojo:6: f"]
    assert _calls(tmp_path, DECLARED + "def g(n: Int) raises -> Int:\n    return (f\n        (n, 0))\n") == ["port.mojo:6: f"]


def test_a_helper_file_calling_a_declared_function_is_a_call(tmp_path):
    helper = "from port import f\n\n\ndef h(n: Int) raises -> Int:\n    return f(n, 0)\n"
    assert _calls(tmp_path, DECLARED, helper=helper) == ["helper.mojo:1: f", "helper.mojo:5: f"]


def test_a_declared_function_with_a_signature_over_several_lines_is_declared(tmp_path):
    port = "def f(\n    a: PythonObject,\n    b: Int,\n) raises -> Int:\n    var t: PythonObject = a.upper()\n    return Int(py=t) + b\n"
    assert _calls(tmp_path, port) == []


def test_a_declared_function_reached_as_an_attribute_of_the_port_is_a_call(tmp_path):
    helper = "import port\n\n\ndef h(n: Int) raises -> Int:\n    return port.f(n, 0)\n"
    assert _calls(tmp_path, DECLARED, helper=helper) == ["helper.mojo:5: f"]


def test_the_ports_own_tests_may_call_a_declared_function(tmp_path):
    tests = "from port import f\n\n\ndef test_f() raises:\n    _ = f(PythonObject(1), 2)\n"
    assert _calls(tmp_path, DECLARED, test_port=tests) == []
    # The other ways into Python are still listed in tests.
    assert _calls(tmp_path, DECLARED, test_port='from std.python import Python\n\n\ndef test_f() raises:\n    _ = Python.import_module("os")\n') == [
        "test_port.mojo:1: from std.python import", "test_port.mojo:5: Python.import_module"]


def test_an_overloaded_bridged_function_is_refused():
    overloaded = DECLARED + "def f(a: Int, b: Int) raises -> Int:\n    return a + b\n"
    with pytest.raises(bridge.BridgeFailed, match="defines f more than once"):
        bridge.parse_port(overloaded, {"f"})
    assert "f" in bridge.parse_port(overloaded, {"g"})  # an overloaded helper is fine


def test_port_code_that_reaches_a_test_file_is_listed(tmp_path):
    tests = "def up(s: String) raises -> String:\n    return String(py=PythonObject(s).upper())\n"
    port = "import std.math, test_up\n\n\ndef g(s: String) raises -> String:\n    return test_up.up(s)\n"
    assert _calls(tmp_path, port, test_up=tests) == ["port.mojo:1: test_up", "port.mojo:5: test_up"]


def test_a_quote_inside_a_backtick_name_hides_nothing(tmp_path):
    port = "def g(s: String) raises -> String:\n    var `q'` = String(py=PythonObject(s).upper())\n    return `q'` + \"!\"\n"
    assert _calls(tmp_path, port) == ["port.mojo:2: PythonObject"]


def test_ports_build_without_fusing_float_operations(ported, monkeypatch):
    """Python rounds a*b + c twice; mojo build fuses it into one FMA unless told not to."""
    out = ported[0]
    seen = []

    def record(args, **kwargs):
        seen.append(args)
        return subprocess.CompletedProcess(args, 1, "", "stopped by the test")

    monkeypatch.setattr(bridge.subprocess, "run", record)
    with pytest.raises(bridge.BridgeFailed):
        bridge.build(out)
    assert seen and all(list(bridge.FP_MODE) == a[2:4] for a in seen if a[1] == "build"), seen


def test_a_tuple_may_hold_python_objects():
    """A result that is sometimes the caller's own value (an int or a float) comes back as it was."""
    t = mojo_types.parse("Tuple[Float64, PythonObject]")
    assert str(t) == "Tuple[Float64, PythonObject]"
    assert mojo_types.to_python(t, "r") == "Python.tuple(PythonObject(r[0]), r[1])"
    with pytest.raises(mojo_types.UnsupportedType):
        mojo_types.parse("List[PythonObject]")


NESTED = FIXTURES / "nested" / "grid.py"


@pytest.fixture(scope="module")
def nested(tmp_path_factory):
    out = tmp_path_factory.mktemp("nested")
    bridge.new(str(NESTED), out)
    shutil.copy(FIXTURES / "nested" / "port.mojo", out / "port.mojo")
    bridge.build(out)
    return out, load(out / "grid_port.py", "grid_port"), load(NESTED, "grid_original")


NESTED_REFUSED = [
    ([[1, 2], (3, 4)], "item 1 is a tuple, not a list"),  # converted only when exactly a list
    ([[1, 2], [3, 2**64]], "item 1 is item 1 is an int beyond 64 bits"),
]
NESTED_CALLS = [
    ("transpose", ([[1, 2, 3], [4, 5, 6]],)),
    ("transpose", ([[1, 2], [3]],)),
    ("transpose", ([],)),
    ("transpose", ([[]],)),
    ("total", ([[1.5, 2.25], [], [-0.5]],)),
    ("cube", (2,)),
    ("cube", (0,)),
]


@pytest.mark.parametrize(("fn", "args"), NESTED_CALLS, ids=[f"{c[0]}{c[1]}" for c in NESTED_CALLS])
def test_lists_of_lists_cross_the_bridge(nested, fn, args):
    _, port, original = nested
    assert outcome(getattr(port, fn), *args) == outcome(getattr(original, fn), *args)


@pytest.mark.parametrize(("value", "why"), NESTED_REFUSED)
def test_a_list_of_lists_the_port_cannot_hold_is_refused_at_any_depth(nested, value, why):
    _, port, _ = nested
    with pytest.raises(port._mojo_anything_rt.PortCannotTake, match=why):
        port.transpose(value)


def test_a_list_of_lists_field_reads_as_a_read_only_view_all_the_way_down(nested):
    _, port, _ = nested
    g = port.Grid()
    g.fill(2, 3)
    assert (g.cells, g.width(), g._state()) == ([[0, 1, 2], [3, 4, 5]], 3, {"cells": [[0, 1, 2], [3, 4, 5]]})
    assert port.Grid._from_state({"cells": [[1], [2, 3]]}).width() == 2
    with pytest.raises(AttributeError):
        g.cells.append([9])
    with pytest.raises(AttributeError):
        g.cells[0].append(9)  # an inner list is a view too: the instance would not see the change
    import copy
    import pickle

    for twin in (copy.deepcopy(g.cells), pickle.loads(pickle.dumps(g.cells))):
        twin[-1].append(6)  # a deep copy is the caller's own, to change
        assert twin == [[0, 1, 2], [3, 4, 5, 6]] and type(twin) is list
    shallow = copy.copy(g.cells)
    shallow.append([7])  # the outer list is the caller's; its rows are still the instance's views
    with pytest.raises(AttributeError):
        shallow[0].append(9)  # in the original this would change the instance: here it fails loudly
    assert g.cells == [[0, 1, 2], [3, 4, 5]]


def test_a_list_the_port_changes_inside_another_argument_is_refused():
    from mojo_anything import port_runtime as rt

    row = [5]
    with pytest.raises(rt.PortCannotTake, match="same list for row and inside g"):
        rt.distinct(([row], row), ["row"], ["g", "row"], "push_and_sum")
    with pytest.raises(rt.PortCannotTake):
        rt.distinct(([[[row]]], row), ["row"], ["g", "row"], "push_and_sum")
    rt.distinct(([[5]], row), ["row"], ["g", "row"], "push_and_sum")  # an equal list is another list


def test_a_field_read_converts_that_field_only(nested):
    out, port, _ = nested
    shim = (out / "grid_port.py").read_text()
    assert "_state()[" not in shim  # a getter reads its field, not the whole state (#101)
    g = port.Grid()
    g.fill(3, 2)
    assert g._mojo_anything_obj._mojo_anything_get0() == g._state()["cells"] == g.cells


def test_each_field_reads_its_own_value_through_its_getter(tmp_path):
    """Three fields of two types, read after a method and after a setter: each getter is its field's."""
    shutil.copytree(ROOT / "demo" / "edit_distance" / "port", tmp_path / "port",
                    ignore=shutil.ignore_patterns("*.so", "__pycache__", ".mojo-anything.lock"))
    bridge.build(tmp_path / "port")
    port = _load(tmp_path / "port" / "edit_distance_port.py")
    e = port.EditDistance()
    e.min_dist_bottom_up("ab", "b")
    for _ in range(2):
        state = e._state()
        assert [e.word1, e.word2, e.dp] == [state["word1"], state["word2"], state["dp"]]
        e.word2 = "xyz"  # a setter rebuilds the instance; the getters read the new one
    assert (e.word1, e.word2, e.dp) == ("ab", "xyz", [[0, 1], [1, 1], [2, 1]])


def test_frozen_knows_how_deep_the_lists_go():
    from mojo_anything import port_runtime as rt

    rows = rt.frozen([[1, 2], [3]], 2)
    assert rows == [[1, 2], [3]] and all(type(r) is rt.FrozenList for r in [rows, *rows])
    flat = rt.frozen([1, 2], 1)
    assert type(flat) is rt.FrozenList and flat == [1, 2]
    with pytest.raises(AttributeError):
        rows[1].append(4)


def test_a_list_of_lists_cannot_be_mut(tmp_path):
    unit = tmp_path / "rows.py"
    unit.write_text("def clear(g: list[list[int]]) -> None:\n    g[0].clear()\n")
    bridge.new(str(unit), tmp_path / "port")
    port = tmp_path / "port" / "port.mojo"
    port.write_text(port.read_text().replace("def clear(g: List[List[Int]])", "def clear(mut g: List[List[Int]])"))
    with pytest.raises(BridgeFailed, match="inner lists would be replaced"):
        bridge.refresh(tmp_path / "port")


def test_nested_list_types_parse_at_any_depth_and_only_over_scalars():
    assert str(mojo_types.parse("List[List[List[String]]]")) == "List[List[List[String]]]"
    assert mojo_types.from_shape(("list", ("list", "int"))) == "List[List[Int]]"
    assert mojo_types.from_shape(("list", ("list", ("list", ("list", "int"))))) == "PythonObject"  # deeper than record fills
    for text in ("List[List[PythonObject]]", "Optional[List[Int]]", "List[Optional[Int]]", "List[Tuple[Int, Int]]", "List[List[List[List[Int]]]]"):
        with pytest.raises(mojo_types.UnsupportedType):
            mojo_types.parse(text)


def test_bytes_is_a_list_of_bytes_that_is_never_a_list():
    t = mojo_types.parse("List[UInt8]")
    assert t.name == "Bytes" and str(t) == "List[UInt8]" and mojo_types.from_shape("bytes") == "List[UInt8]"
    assert mojo_types.fits(b"\x00\xff", t) is None and mojo_types.fits(b"", t) is None
    assert "not a bytes" in mojo_types.fits(bytearray(b"a"), t) and "not a bytes" in mojo_types.fits([1, 2], t)
    assert "`mut List[UInt8]`" in mojo_types.fits(bytearray(b"a"), t)
    assert mojo_types.from_shape(("list", "bytes")) == "PythonObject"
    for text in ("List[List[UInt8]]", "Optional[List[UInt8]]", "List[UInt16]"):
        with pytest.raises(mojo_types.UnsupportedType):
            mojo_types.parse(text)


def test_a_bytearray_is_a_mut_list_of_bytes():
    t = mojo_types.parse("mut  List[UInt8]")
    assert t.name == "ByteArray" and str(t) == "List[UInt8]" and t.spelled == "mut List[UInt8]"
    assert mojo_types.parse(t.spelled) == t and mojo_types.parse("List[UInt8]").spelled == "List[UInt8]"
    assert mojo_types.fits(bytearray(b"\x00\xff"), t) is None and mojo_types.fits(bytearray(), t) is None
    assert "immutable" in mojo_types.fits(b"a", t) and "not a bytearray" in mojo_types.fits([1], t)
    for text in ("mut List[Int]", "mut Int", "mut List[List[UInt8]]"):
        with pytest.raises(mojo_types.UnsupportedType):
            mojo_types.parse(text)
    # One copy of the helpers for both.
    both = mojo_types.helpers({t, mojo_types.parse("List[UInt8]")})
    assert both.count("def _to_Bytes") == 1 and mojo_types.to_mojo(t, "p0") == "_to_Bytes(p0)"


def test_describe_makes_a_bytearray_parameter_mut_and_leaves_its_result_python(tmp_path):
    from mojo_anything import describe

    unit = tmp_path / "ba.py"
    unit.write_text("def f(buf: bytearray, data: bytes) -> bytearray:\n    return bytearray(data) + buf\n")
    module = load(unit, "ba_describe")
    fn = describe.describe(module.f, module)
    assert [p["mojo"] for p in fn["params"]] == ["List[UInt8]", "List[UInt8]"] and fn["mutates"] == ["buf"]
    # A result a bytearray: List[UInt8] would give a bytes back.
    assert fn["returns"] == "PythonObject"
    assert describe.describe(module.f, module, method=True)["params"][0]["mojo"] == "PythonObject"
    # A default is never a bytearray: that parameter takes something else too.
    unit.write_text("def g(buf: bytearray = None) -> int:\n    return len(buf or b'')\n")
    module = load(unit, "ba_describe_default")
    fn = describe.describe(module.g, module)
    assert fn["params"][0]["mojo"] == "PythonObject" and fn["mutates"] == []


BYTEARRAY_UNIT = """\
def invert(buf: bytearray) -> None:
    for i in range(len(buf)):
        buf[i] = 255 - buf[i]


def grow(buf: bytearray, tail: str) -> int:
    buf.extend(tail.encode())
    return len(buf)


def total(buf: bytearray) -> int:
    return sum(buf)


def zero_until_three(buf: bytearray) -> None:
    for i in range(len(buf)):
        if i == 3:
            raise ValueError("stop")
        buf[i] = 0


def copy_into(dst: bytearray, src: bytearray) -> None:
    dst[:] = src


class Holder:
    def __init__(self, n: int):
        self.n: int = n

    def fill(self, buf: bytearray) -> int:
        return self.n
"""

BYTEARRAY_PORT = """\
from std.python import PythonObject


def invert(mut buf: List[UInt8]) raises:
    for i in range(len(buf)):
        buf[i] = 255 - buf[i]


def grow(mut buf: List[UInt8], tail: String) raises -> Int:
    for b in tail.as_bytes():
        buf.append(b)
    return len(buf)


def total(mut buf: List[UInt8]) raises -> Int:
    var s = 0
    for b in buf:
        s += Int(b)
    return s


def zero_until_three(mut buf: List[UInt8]) raises:
    for i in range(len(buf)):
        if i == 3:
            raise Error("ValueError: stop")
        buf[i] = 0


def copy_into(mut dst: List[UInt8], mut src: List[UInt8]) raises:
    dst = src.copy()


# Generated by bridge: the marker of the initializer it uses to build an instance from a
# recorded state. Keep it as it is.
struct FromState(ImplicitlyCopyable, Movable):
    def __init__(out self):
        pass


struct Holder(Copyable, Movable, Writable):
    var n: Int

    def __init__(out self, n: Int) raises:
        self.n = n

    # Generated by bridge from the fields above: builds an instance from a recorded state.
    # Keep it as it is; after changing a field, bridge refresh says what it must be.
    def __init__(out self, *, from_state: FromState, var n: Int):
        self.n = n

    def fill(mut self, buf: PythonObject) raises -> Int:
        return self.n

    def write_to(self, mut writer: Some[Writer]):
        writer.write("Holder(", self.n, ")")
"""


def test_a_bytearray_is_written_back_into_the_callers(tmp_path):
    from mojo_anything import record

    unit = tmp_path / "bufs.py"
    unit.write_text(BYTEARRAY_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    stub = (out / "port.mojo").read_text()
    # Every bytearray parameter is `mut`, changed or not; a method's stays PythonObject.
    assert "def total(mut buf: List[UInt8]) raises -> Int:" in stub and "def invert(mut buf: List[UInt8]) raises:" in stub
    assert "def fill(mut self, buf: PythonObject) raises -> Int:" in stub
    (out / "port.mojo").write_text(BYTEARRAY_PORT)
    assert bridge.refresh(out) == []
    bridge.build(out)
    port = load(out / "bufs_port.py", "bufs_port")
    big = bytearray(range(256)) * 4096
    for data in (b"", b"\x00", bytes(range(256)), bytes(big)):
        mine = bytearray(data)
        same = mine
        assert port.invert(mine) is None and mine is same and mine == bytes(255 - b for b in data)
    buf = bytearray(b"ab")
    assert port.grow(buf, "é\x00") == 5 and buf == b"ab\xc3\xa9\x00"
    assert port.total(bytearray(b"\x01\x02")) == 3
    buf = bytearray(b"abcdef")
    with pytest.raises(ValueError, match="stop"):
        port.zero_until_three(buf)
    assert buf == b"\x00\x00\x00def"  # the changes before the exception reach the caller
    original = load(unit, "bufs_original")
    view = memoryview(buf)  # a resize fails while it is held: the same BufferError as the original's
    for module in (original, port):
        with pytest.raises(BufferError):
            module.grow(buf, "x")
    port.invert(buf)  # the length is unchanged: written in place, seen through the view
    assert bytes(view) == b"\xff\xff\xff\x9b\x9a\x99"
    view.release()
    dst = bytearray(b"xyz")
    port.copy_into(dst, bytearray(b"1"))
    assert dst == b"1"
    with pytest.raises(TypeError, match="the same bytearray for dst and src"):
        port.copy_into(dst, dst)
    with pytest.raises(TypeError, match="a bytes, which is immutable"):
        port.invert(b"ab")
    with pytest.raises(TypeError, match="not a bytearray"):
        port.invert([1, 2])
    assert port.Holder(4).fill(bytearray(b"x")) == 4
    rec = tmp_path / "rec"
    record.record(str(unit), rec, count=40)
    run = subprocess.run([sys.executable, "-m", "mojo_anything.diff", str(rec), str(out), "--target", str(unit)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    # A bytearray declared without `mut` would refuse every call: refresh says so.
    (out / "port.mojo").write_text(BYTEARRAY_PORT.replace("def total(mut buf", "def total(buf"))
    assert any("takes a bytearray for buf, which only `mut buf: List[UInt8]` takes" in w for w in bridge.refresh(out))


BYTES_UNIT = """\
def checksum(data: bytes) -> int:
    total = 0
    for i, b in enumerate(data):
        total = (total + (i + 1) * b) % 65521
    return total


def flip(data: bytes) -> bytes:
    return bytes(255 - b for b in reversed(data))
"""

BYTES_PORT = """\
def checksum(data: List[UInt8]) raises -> Int:
    var total = 0
    for i in range(len(data)):
        total = (total + (i + 1) * Int(data[i])) % 65521
    return total


def flip(data: List[UInt8]) raises -> List[UInt8]:
    var out = List[UInt8](capacity=len(data))
    for i in range(len(data) - 1, -1, -1):
        out.append(255 - data[i])
    return out^
"""


def test_bytes_cross_both_ways_whole(tmp_path):
    unit = tmp_path / "sums.py"
    unit.write_text(BYTES_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    assert "def flip(data: List[UInt8]) raises -> List[UInt8]:" in (out / "port.mojo").read_text()
    (out / "port.mojo").write_text(BYTES_PORT)
    bridge.build(out)
    port, original = load(out / "sums_port.py", "sums_port"), load(unit, "sums_original")
    big = bytes(range(256)) * 4096 + b"\x00tail"
    for data in (b"", b"\x00", b"\x00\x00", bytes(range(256)), big):
        assert port.checksum(data) == original.checksum(data)
        got = port.flip(data)
        assert type(got) is bytes and got == original.flip(data)
    with pytest.raises(TypeError, match="not a bytes"):  # PortCannotTake
        port.flip(bytearray(b"ab"))


MORE_BYTES_UNIT = """\
def encode(s: str) -> bytes:
    return s.encode()


def pad(data: bytes = b"") -> bytes:
    return data + b"\\x00\\x00"


class Box:
    def __init__(self, data: bytes):
        self.data: bytes = data

    def size(self) -> int:
        return len(self.data)

    def joined(self, more: bytes) -> bytes:
        return self.data + more
"""

MORE_BYTES_PORT = """\
def encode(s: String) raises -> List[UInt8]:
    var out = List[UInt8]()
    for b in s.as_bytes():
        out.append(b)
    return out^


def pad(data: List[UInt8]) raises -> List[UInt8]:
    var out = data.copy()
    out.append(0)
    out.append(0)
    return out^


# Generated by bridge: the marker of the initializer it uses to build an instance from a
# recorded state. Keep it as it is.
struct FromState(ImplicitlyCopyable, Movable):
    def __init__(out self):
        pass


struct Box(Copyable, Movable, Writable):
    var data: List[UInt8]

    def __init__(out self, data: List[UInt8]) raises:
        self.data = data.copy()

    # Generated by bridge from the fields above: builds an instance from a recorded state.
    # Keep it as it is; after changing a field, bridge refresh says what it must be.
    def __init__(out self, *, from_state: FromState, var data: List[UInt8]):
        self.data = data^

    def size(mut self) raises -> Int:
        return len(self.data)

    def joined(mut self, more: List[UInt8]) raises -> List[UInt8]:
        var out = self.data.copy()
        out.extend(more.copy())
        return out^

    def write_to(self, mut writer: Some[Writer]):
        writer.write("Box(", len(self.data), ")")
"""


def test_bytes_results_defaults_and_fields_pass_diff_and_run_alone(tmp_path):
    from mojo_anything import cases, gate, record

    unit = tmp_path / "more.py"
    unit.write_text(MORE_BYTES_UNIT)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    (out / "port.mojo").write_text(MORE_BYTES_PORT)
    bridge.build(out)
    port = load(out / "more_port.py", "more_port")
    assert port.pad() == b"\x00\x00" and port.pad(b"ab") == b"ab\x00\x00"
    box = port.Box(b"\x01\x02")
    assert box.size() == 2 and box.joined(b"\xff") == b"\x01\x02\xff" and box.data == b"\x01\x02"
    with pytest.raises(TypeError, match="not a bytes"):
        box.data = bytearray(b"x")
    rec = tmp_path / "rec"
    record.record(str(unit), rec, count=40)
    run = subprocess.run([sys.executable, "-m", "mojo_anything.diff", str(rec), str(out), "--target", str(unit)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    # gate's run with only the port folder: results that are bytes, from plain arguments (encode, pad())
    alone = gate.alone_calls(cases.read_recording(rec).cases)
    assert any(type(c.ok) is bytes for c in alone)
    assert gate.loads_alone(out, alone) is None


GUARD = """\
class guard:
    def __init__(self, word: str):
        self.word: str = word

    def plus(self, other: "guard") -> "guard":
        return guard(self.word + other.word)

    def __eq__(self, other: "guard") -> bool:
        return self.word == other.word
"""

GUARD_TEST = """\
from std.testing import assert_equal, assert_true, TestSuite

from port import guard_


def test_plus() raises:
    var a = guard_("ab")
    var b = guard_("c")
    var c = a.plus(b)
    assert_equal(c.word, "abc")
    assert_true(c == guard_("abc"))


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()
"""


def test_a_class_named_like_a_mojo_keyword_is_a_renamed_struct_and_passes_gate(tmp_path):
    """#125: the struct is `guard_`, in the stub, its methods' types and the bindings; Python still sees `guard`."""
    from mojo_anything import gate, record

    unit = tmp_path / "guard.py"
    unit.write_text(GUARD)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    stub = (out / "port.mojo").read_text()
    assert "struct guard_(Copyable, Movable, Writable):" in stub and "def plus(mut self, other: guard_) raises -> guard_:" in stub
    for method, body in (("__init__", "self.word = word"), ("plus", "return guard_(self.word + other.word)"), ("__eq__", "return self.word == other.word")):
        stub = stub.replace(f'raise Error("NotImplementedError: guard.{method} is not ported yet")', body)
    (out / "port.mojo").write_text(stub)
    (out / "test_guard.mojo").write_text(GUARD_TEST)
    bridge.build(out)
    port = load(out / "guard_port.py", "guard_port")
    assert port.guard.__name__ == "guard" and port.guard("a").plus(port.guard("b")) == port.guard("ab")
    record.record(str(unit), tmp_path / "rec")
    result = gate.gate(tmp_path / "rec", out, str(unit), seed=1, update_baseline=False)
    assert result.passed, result.text()


def test_gate_finds_a_loose_field_in_a_renamed_struct(tmp_path):
    from mojo_anything import gate

    unit = tmp_path / "guard.py"
    unit.write_text(GUARD)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    stub = (out / "port.mojo").read_text()
    (out / "port.mojo").write_text(stub.replace("var word: String", "var word: PythonObject"))
    assert gate.loose_fields(out) == ["guard.word"]


@pytest.mark.parametrize("other", ["class guard_:\n    def __init__(self, n: int):\n        self.n: int = n\n",
                                   "def guard_(n: int) -> int:\n    return n\n"])
def test_two_names_that_are_one_in_mojo_are_refused(tmp_path, other):
    unit = tmp_path / "two.py"
    unit.write_text(GUARD + "\n\n" + other)
    with pytest.raises(BridgeFailed, match="would both be `guard_` in the port"):
        bridge.new(str(unit), tmp_path / "port")
    assert not (tmp_path / "port" / "port.mojo").exists()


def test_a_class_named_self_is_refused_and_a_function_named_fromstate_is_not(tmp_path):
    unit = tmp_path / "odd.py"
    unit.write_text("class self:\n    def __init__(this, n: int):\n        this.n: int = n\n")
    with pytest.raises(BridgeFailed, match="cannot be used"):
        bridge.new(str(unit), tmp_path / "a")
    unit.write_text("def FromState(n: int) -> int:\n    return n\n")
    assert bridge.new(str(unit), tmp_path / "b")["functions"] == ["FromState"]


@pytest.mark.parametrize("source", [
    "class Box:\n    def __init__(self, _mojo_anything_type_Box: int):\n        self.n: int = _mojo_anything_type_Box\n",
    "def _mojo_anything_type_Box(n: int) -> int:\n    return n\n",
    "class _mojo_anything_type_Box:\n    def __init__(self, n: int):\n        self.n: int = n\n",
])
def test_a_name_with_the_shims_prefix_is_refused(tmp_path, source):
    """The shim's own names all start with `_mojo_anything_` (`_mojo_anything_type_Box` holds the
    Mojo type): a parameter so named would shadow it and a function or class would overwrite it."""
    unit = tmp_path / "pre.py"
    unit.write_text(source)
    with pytest.raises(BridgeFailed, match="cannot be used|the shim uses the name"):
        bridge.new(str(unit), tmp_path / "out", functions=None if source.startswith("class Box") else ["_mojo_anything_type_Box"])


def test_match_and_case_are_renamed_in_the_port():
    assert bridge.mojo_name("match") == "match_" and bridge.mojo_name("case") == "case_"


# ---------------------------------------------------------------------------------------------
# Classes (docs/classes.md, #64)
# ---------------------------------------------------------------------------------------------

STACK = FIXTURES / "classes" / "stack.py"


def test_a_class_gets_a_struct_stub_with_its_fields_and_the_from_state_initializer(tmp_path):
    bridge.new(str(STACK), tmp_path, functions=["Counter"])
    port = (tmp_path / "port.mojo").read_text()
    assert "struct FromState(" in port and "struct Counter(Copyable, Movable, Writable):" in port
    assert "    var name: String\n    var count: Int\n" in port
    assert "def __init__(out self, *, from_state: FromState, var name: String, var count: Int):" in port
    assert "    # Returns the instance itself: the bindings hand back the same Python object.\n    def add(mut self, n: Int) raises:" in port
    spec = json.loads((tmp_path / "bridge.json").read_text())
    assert spec["classes"]["Counter"]["fields"] == [["name", "String"], ["count", "Int"]]


def test_refresh_refuses_a_struct_whose_fields_or_initializer_do_not_match(tmp_path):
    bridge.new(str(STACK), tmp_path, functions=["Counter"])
    port = tmp_path / "port.mojo"
    text = port.read_text()
    port.write_text(text.replace("    var name: String\n    var count: Int\n", "    var count: Int\n    var name: String\n"))
    with pytest.raises(bridge.BridgeFailed, match="keep the same names, in the same order"):
        bridge.refresh(tmp_path)
    assert "        self.count = count\n" in text
    port.write_text(text.replace("        self.count = count\n", "        self.count = 0\n"))
    with pytest.raises(bridge.BridgeFailed, match="from-state initializer must be exactly"):
        bridge.refresh(tmp_path)


def test_a_ported_class_works_through_the_shim(tmp_path):
    bridge.new(str(STACK), tmp_path, functions=["Stack"])
    shutil.copy(FIXTURES / "classes" / "stack_port.mojo", tmp_path / "port.mojo")
    bridge.build(tmp_path)
    shim = _load(tmp_path / "stack_port.py")
    s = shim.Stack()
    s.push(3)
    s.push(4)
    assert (s.pop(), len(s), s.items, s._state()) == (4, 1, [3], {"items": [3]})
    assert shim.Stack._from_state({"items": [7, 8]}).peek() == 8
    with pytest.raises(IndexError):
        shim.Stack().pop()
    with pytest.raises(AttributeError):
        s.items.append(9)  # a read-only view: a change fails instead of changing a copy


def _load(path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(path.stem + "_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_unit_with_an_exception_class_still_bridges_its_functions(tmp_path):
    unit = tmp_path / "errs.py"
    unit.write_text("import enum\n\n\nclass BadInput(ValueError):\n    pass\n\n\nclass Color(enum.Enum):\n    RED = 1\n\n\n"
                    "def double(x: int) -> int:\n    return 2 * x\n")
    result = bridge.new(str(unit), tmp_path / "port", functions=["double"])
    assert result["functions"] == ["double"]


@pytest.mark.parametrize("tamper", [
    lambda t: t.replace("        self.count = count\n", "        self.count = count\n        self.count = 42\n"),
    lambda t: t.replace("        self.name = name^\n", "        self.name = name^ + \"x\"\n"),
    lambda t: t.replace("        self.count = count\n", "        self.count = 7\n").replace(
        '        raise Error("NotImplementedError: Counter.add is not ported yet")',
        '        """def __init__(out self, *, from_state: FromState, var name: String, var count: Int):\n        self.count = count"""'),
    lambda t: t.replace("struct FromState(ImplicitlyCopyable, Movable):\n    def __init__(out self):\n        pass\n",
                        "struct FromState(ImplicitlyCopyable, Movable):\n    var n: Int\n\n    def __init__(out self):\n        self.n = 1\n"),
])
def test_the_from_state_initializer_and_its_marker_cannot_be_changed(tmp_path, tamper):
    bridge.new(str(STACK), tmp_path, functions=["Counter"])
    port = tmp_path / "port.mojo"
    tampered = tamper(port.read_text())
    assert tampered != port.read_text()  # the tamper applies to what bridge writes now
    port.write_text(tampered)
    with pytest.raises(bridge.BridgeFailed, match="must be exactly"):
        bridge.refresh(tmp_path)


def test_a_ported_class_that_gains_a_subclass_is_said_to_be_left_out(tmp_path):
    """Review of #151: a class bridge now leaves out says why, not "run new again"."""
    unit = tmp_path / "stack.py"
    shutil.copy(STACK, unit)
    out = tmp_path / "port"
    bridge.new(str(unit), out, functions=["Stack"])
    shutil.copy(FIXTURES / "classes" / "stack_port.mojo", out / "port.mojo")
    bridge.build(out)
    # A subclass bridge cannot port leaves Stack's hierarchy out (a portable one would be bridged).
    unit.write_text(unit.read_text() + "\n\nclass Sub(Stack):\n    def f(self, *sides):\n        pass\n")
    why = bridge.check(out, target=str(unit))
    assert why is not None and "bridge now leaves out" in why and "refused with its hierarchy: Sub" in why, why


def test_the_shim_class_keeps_the_originals_name_constants_and_copies_by_state(tmp_path):
    bridge.new(str(STACK), tmp_path, functions=["Counter"])
    text = (tmp_path / "stack_port.py").read_text()
    assert '__module__ = "stack"' in text and "    LIMIT = 100" in text and "__hash__ = None" in text
    assert "def __copy__(self):" in text and '_mojo_anything_rt.check(value, "Int", "Counter.count", "count")' in text


def test_a_method_returning_self_only_on_some_paths_is_not_a_self_return():
    from mojo_anything import describe

    class V:
        def maybe(self, flag):
            if flag:
                return self
            self.x = 1

        def chain(self):
            return self

    assert not describe._returns_self(V.maybe) and describe._returns_self(V.chain)


_COMMITTED_PORTS = sorted(str(Path(p).parent) for p in subprocess.run(
    ["git", "ls-files", "-z", "*/port/bridge.json"], cwd=ROOT, capture_output=True, text=True, check=True, timeout=60
).stdout.split("\0") if p)


def test_committed_ports_are_found():
    """git finds the committed ports: an empty list would leave the check below with nothing to check."""
    assert _COMMITTED_PORTS


@pytest.mark.parametrize("port", _COMMITTED_PORTS)
def test_every_committed_port_is_what_bridge_generates(port):
    """A committed port's bindings, shim and runtime are what this bridge writes: a change to the
    shim's template or to port_runtime.py must be followed by bridge build on each."""
    files, _ = bridge._generate(ROOT / port)
    stale = [name for name, text in files.items() if (ROOT / port / name).read_text("utf-8") != text]
    assert not stale, f"{port}: run bridge build ({', '.join(stale)})"


_BOX = "class Box:\n    def __init__(self, n: int):\n        self.n = n\n\n    def get(self) -> int:\n        return self.n\n"


def test_two_ports_with_a_class_of_the_same_name_load_in_one_process(tmp_path, monkeypatch):
    """Each port's port.mojo is compiled under its own module name (#129): two `Box` types are
    two Mojo types, not one registered twice (which aborts the process). Under `-W error` too: each
    type is named with its module, so Python has no warning to raise inside the module's init."""
    for unit in ("boxone", "boxtwo"):
        (tmp_path / f"{unit}.py").write_text(_BOX)
        out = tmp_path / unit
        bridge.new(str(tmp_path / f"{unit}.py"), out)
        _edit(out / "port.mojo", 'raise Error("NotImplementedError: Box.__init__ is not ported yet")', "self.n = n")
        _edit(out / "port.mojo", 'raise Error("NotImplementedError: Box.get is not ported yet")', "return self.n")
        bridge.build(out)
    code = "import sys; sys.path[:0] = sys.argv[1:]\nimport boxone_port, boxtwo_port\nprint(boxone_port.Box(3).get() + boxtwo_port.Box(4).get())"
    run = subprocess.run([sys.executable, "-W", "error", "-c", code, str(tmp_path / "boxone"), str(tmp_path / "boxtwo")], capture_output=True, text=True, timeout=120)
    assert run.stdout.strip() == "7", run.stdout + run.stderr
    # Built again from a relative path, the extension is the same (the copy compiled is at a fixed place).
    before = (tmp_path / "boxone" / "build.json").read_text()
    monkeypatch.chdir(tmp_path)
    bridge.build(Path("boxone"))
    assert json.loads((tmp_path / "boxone" / "build.json").read_text())["extension_sha256"] == json.loads(before)["extension_sha256"]
    assert (tmp_path / "boxone" / "__mojocache__" / "build" / "port" / "_mojo_boxone_port.mojo").is_file() and bridge.check(Path("boxone")) is None


def test_the_imports_of_port_are_renamed_and_messages_name_port_mojo(tmp_path):
    code = ("import port\nfrom port import Box, f\n    import port as p\nimport std.math, port\nimport portable\nfrom portx import y\n"
            "import port  # the port\nimport port; import std.math\nfrom port import (\n    a,\n)\n")
    assert bridge._rename_port_imports(code, "U") == (
        "import U as port\nfrom U import Box, f\n    import U as p\nimport std.math, U as port\nimport portable\nfrom portx import y\n"
        "import U as port  # the port\nimport U as port; import std.math\nfrom U import (\n    a,\n)\n")
    # Text in a string or a docstring is not code.
    text = 'var s = "usage; from port import x"\nvar t = "x; import a, port"\n"""\nimport port\n"""\n'
    assert bridge._rename_port_imports(text, "U") == text
    (tmp_path / "boxbad.py").write_text(_BOX)
    out = tmp_path / "boxbad"
    bridge.new(str(tmp_path / "boxbad.py"), out)
    (out / "port.mojo").write_text((out / "port.mojo").read_text() + "\noops\n")
    with pytest.raises(bridge.BridgeFailed) as failed:
        bridge.build(out)
    assert f"{out}/port.mojo:" in str(failed.value) and "_mojo_boxbad_port" not in str(failed.value) and "__mojocache__" not in str(failed.value)
    # gate's own build reads its warnings back the same way.
    from mojo_anything import gate
    text = (out / "port.mojo").read_text().replace("\noops\n", "\n")
    stub = 'raise Error("NotImplementedError: Box.get is not ported yet")'
    (out / "port.mojo").write_text(text.replace(stub, "var unused = 1\n        " + stub))
    bridge.build(out)
    warnings = gate.fresh_build_warnings(out)
    assert warnings and all(w.startswith("port.mojo:") for w in warnings), warnings


HIERARCHY = FIXTURES / "analyze" / "expr_hierarchy.py"

_HIERARCHY_CALLS = """\
import copy, sys
sys.path[:0] = sys.argv[1:]
import expr_hierarchy_port as P
l, a, n, e = P.Lit(1, 2), P.Add(3, 4), P.Neg(5, 6), P.Expr(9)
print([x.describe() for x in (l, a, n, e)], [x.eval() for x in (l, a, n)])
print(isinstance(n, P.Lit), isinstance(a, P.Lit), issubclass(P.Neg, P.Expr), type(n).__name__, P.Neg.__mro__[1].__name__)
print(n.v, a.line, a._state(), P.Lit.kind, P.Add.kind, P.Neg.kind)
try:
    e.eval()
except NotImplementedError:
    print("raises")
c = copy.deepcopy(n)
print(type(c).__name__, c._state(), P.Neg._from_state({"line": 1, "v": 3}).eval())
n.v = 10
print(n.eval(), type(n).__name__)
try:
    a.v
except AttributeError as x:
    print(x)
try:
    class Mine(P.Lit):
        pass
except TypeError as x:
    print("sealed")
print(P.Lit(1, 2) == P.Lit(1, 2), P.Lit(1, 2).same(P.Neg(1, 3)), P.Add(1, 2).same(P.Lit(3, 0)), P.Neg(1, 2).same(P.Expr(2)), type(P.Neg(1, 2).same(n)).__name__)
"""


def test_a_class_hierarchy_is_bridged_as_one_union_and_each_class_keeps_its_behaviour(tmp_path):
    """docs/hierarchies.md: one struct per class, the union of them bound as one Python type, a shim
    class per original class with its base; each call runs the struct of the instance's class."""
    unit = tmp_path / "expr_hierarchy.py"
    shutil.copy(HIERARCHY, unit)
    out = tmp_path / "port"
    result = bridge.new(str(unit), out)
    assert result["classes"] == ["Add", "Expr", "Lit", "Neg"], result
    stubs = (out / "port.mojo").read_text()
    assert "union Expr(Copyable, Movable, Writable):\n    case Expr(Expr_)\n    case Add(Add)\n    case Lit(Lit)\n    case Neg(Neg)\n" in stubs, stubs
    assert "def describe__Expr(mut self) raises -> String:" in stubs and "def eval__Lit(mut self) raises -> Int:" in stubs
    shutil.copy(FIXTURES / "hierarchies" / "expr_hierarchy_port.mojo", out / "port.mojo")
    bridge.build(out)
    run = subprocess.run([sys.executable, "-W", "error", "-c", _HIERARCHY_CALLS, str(out)], capture_output=True, text=True, timeout=120)
    assert run.stdout.splitlines() == [
        "['lit1', 'add expr7', 'lit5', 'expr9'] [2, 7, -6]",
        "True False True Neg Lit",
        "6 7 {'a': 3, 'line': 7, 'b': 4} lit expr lit",
        "raises",
        "Neg {'line': 5, 'v': 6} -3",
        "-10 Neg",
        "'Add' object has no attribute 'v'",
        "sealed",
        "False True True False bool",  # no __eq__ in the original: identity, whatever the union conforms to
    ], run.stdout + run.stderr
    assert bridge.check(out, target=str(unit)) is None
    from mojo_anything import gate

    assert gate.loose_fields(out) == []
    (out / "port.mojo").write_text((out / "port.mojo").read_text().replace("    var line: Int\n\n    def __init__(out self, line: Int)",
                                                                           "    var line: PythonObject\n\n    def __init__(out self, line: Int)", 1))
    assert gate.loose_fields(out) == ["Expr.line"]  # the root's struct, renamed, is read too


def test_a_union_whose_cases_are_changed_is_refused(tmp_path):
    out = tmp_path / "port"
    bridge.new(str(HIERARCHY), out, functions=["Lit"])  # one class names its hierarchy
    assert sorted(json.loads((out / "bridge.json").read_text())["classes"]) == ["Add", "Expr", "Lit", "Neg"]
    _edit(out / "port.mojo", "    case Lit(Lit)\n    case Neg(Neg)\n", "    case Neg(Neg)\n    case Lit(Lit)\n")
    with pytest.raises(BridgeFailed, match="must define `union Expr` once, with exactly these cases"):
        bridge.refresh(out)


def test_a_hierarchy_is_left_out_whole_when_one_class_cannot_be_bridged(tmp_path):
    unit = tmp_path / "shapes.py"
    unit.write_text("class Shape:\n    def __init__(self, n: int):\n        self.n = n\n\n\n"
                    "class Square(Shape):\n    def area(self, *sides) -> int:\n        return self.n\n\n\n"
                    "class Box:\n    def __init__(self, n: int):\n        self.n = n\n")
    result = bridge.new(str(unit), tmp_path / "port")
    assert result["classes"] == ["Box"], result
    assert "refused with its hierarchy: Square" in result["skipped"]["Shape"], result["skipped"]


@pytest.mark.parametrize("tamper", [
    lambda c: c["Lit"].update(base="Neg"),  # a cycle
    lambda c: c["Lit"].update(base="Nope"),
    lambda c: c["Neg"]["defined_in"].update(eval="Add"),  # not a class it derives from
    lambda c: c["Add"]["copies"]["describe__Expr"].update(owner="Lit"),
    lambda c: c["Add"]["copies"].update(x="not an object"),
    lambda c: (c["Lit"]["methods"].update(extra=c["Lit"]["methods"]["eval"]), c["Lit"]["defined_in"].update(extra="Expr")),  # Expr has no `extra`
])
def test_a_tampered_hierarchy_in_bridge_json_is_refused(tmp_path, tamper):
    out = tmp_path / "port"
    bridge.new(str(HIERARCHY), out)
    spec = json.loads((out / "bridge.json").read_text())
    tamper(spec["classes"])
    (out / "bridge.json").write_text(json.dumps(spec))
    with pytest.raises(BridgeFailed, match="bridge.json: class"):
        bridge.refresh(out)


def test_two_hierarchies_whose_roots_clash_when_renamed_get_the_same_names_from_new_and_refresh(tmp_path):
    """Review of #153: the root structs' names do not hang on the order the classes come in."""
    unit = tmp_path / "two.py"
    unit.write_text("class Foo_:\n    def __init__(self, n: int):\n        self.n = n\n\n\nclass SubB(Foo_):\n    pass\n\n\n"
                    "class Foo:\n    def __init__(self, n: int):\n        self.n = n\n\n\nclass SubA(Foo):\n    pass\n")
    bridge.new(str(unit), tmp_path / "port")  # refresh, inside, checks the unions it just wrote
    text = (tmp_path / "port" / "port.mojo").read_text()
    assert "union Foo(Copyable, Movable, Writable):\n    case Foo(Foo__)" in text and "union Foo_(Copyable, Movable, Writable):\n    case Foo_(Foo___)" in text


GRAPH_EXPR = FIXTURES / "analyze" / "graph_expr.py"


def _graph_new(tmp_path, monkeypatch, source: Path = GRAPH_EXPR):
    """bridge new on a unit with graph classes (docs/hierarchies.md, part 2). analyze blocks them
    until the bindings exist (graphs.NOT_BUILT), so its verdict is skipped here; refresh, inside,
    checks the stubs it just wrote and then stops at the bindings."""
    from mojo_anything import graphs

    unit = tmp_path / source.name
    shutil.copy(source, unit)
    monkeypatch.setattr(bridge, "judge", lambda *a, **k: "portable")
    with pytest.raises(BridgeFailed, match="are not built yet") as e:
        bridge.new(str(unit), tmp_path / "port")
    assert graphs.NOT_BUILT in str(e.value)
    return tmp_path / "port"


def test_graph_classes_hold_typed_ids_and_take_the_arena(tmp_path, monkeypatch):
    """A field, parameter or result holding instances of a graph class is its hierarchy's id
    (`ExprId`, `Optional[ExprId]`, `List[ExprId]`); a graph class's method takes a read-only
    `self`, its own id and the arena (`mut` when it builds a node, as any method of that name in
    the hierarchy does); a method returning `self` returns its id; a function holding ids takes
    the arena first."""
    out = _graph_new(tmp_path, monkeypatch)
    spec = json.loads((out / "bridge.json").read_text())
    classes = spec["classes"]
    assert classes["Add"]["fields"] == [["a", "ExprId"], ["b", "ExprId"]] and classes["Add"]["node"] == "ExprId"
    assert classes["Pair"]["fields"] == [["items", "List[ExprId]"], ["tag", "Optional[ExprId]"], ["holes", "List[Optional[ExprId]]"]] and classes["Pair"]["node"] == "PairId"
    assert classes["Expr"]["returns_self"] == [] and classes["Expr"]["methods"]["whnf"]["returns"] == "ExprId"
    assert {c: classes[c]["methods"]["whnf"]["arena"] for c in ("Expr", "Lit", "Add")} == {"Expr": "mut", "Lit": "mut", "Add": "mut"}
    assert classes["Add"]["methods"]["eval"]["arena"] == "read"
    assert spec["functions"]["pick"]["arena"] == "read" and spec["functions"]["double"]["arena"] == "mut"
    stubs = (out / "port.mojo").read_text()
    for line in ["def pick(arena: Arena, e: ExprId, f: ExprId, first: Bool) raises -> ExprId:",
                 "def double(mut arena: Arena, e: ExprId) raises -> ExprId:",
                 "    def eval(self, me: ExprId, arena: Arena) raises -> Int:",
                 "    def whnf(self, me: ExprId, mut arena: Arena) raises -> ExprId:",
                 "    def __init__(out self, arena: Arena, a: ExprId, b: ExprId) raises:",
                 "    def __init__(out self, *, from_state: FromState, var a: ExprId, var b: ExprId):\n        self.a = a\n",
                 "    var _nodes_Expr: List[Expr]\n    var _nodes_Pair: List[Pair]\n",
                 "    def __getitem__(self, id: ExprId) -> ref[origin_of(self._nodes_Expr[0])] Expr:",
                 "    def add(mut self, var node: Pair) -> PairId:",
                 "@fieldwise_init\nstruct ExprId(Equatable, TrivialRegisterPassable, Writable):\n    var i: Int\n"]:
        assert line in stubs, line
    # The stubs compile, and the arena holds both hierarchies' nodes.
    program = out.parent / "program.mojo"
    program.write_text(stubs + "\n\ndef main() raises:\n    var arena = Arena()\n"
                       "    var two = arena.add(Expr.Lit(Lit(from_state=FromState(), v=2)))\n"
                       "    var p = arena.add(Pair(from_state=FromState(), items=[two, two], tag=Optional(two), holes=List[Optional[ExprId]]()))\n"
                       "    print(len(arena[p].items), arena[two])\n")
    run = subprocess.run(["mojo", "run", str(program)], capture_output=True, text=True, timeout=300)
    assert run.returncode == 0 and run.stdout.strip() == "2 Expr.Lit(Lit)", run.stdout + run.stderr


PICK = "def pick(arena: Arena, e: ExprId, f: ExprId, first: Bool) raises -> ExprId:"
LEFT = "def left(self, me: ExprId, arena: Arena) raises -> ExprId:"


@pytest.mark.parametrize("old, new, why", [
    ("def whnf(self, me: ExprId, mut arena: Arena) raises -> ExprId:\n        \"\"\"Original: whnf() -> graph_expr.Expr",
     "def whnf(self, me: ExprId, arena: Arena) raises -> ExprId:\n        \"\"\"Original: whnf() -> graph_expr.Expr",
     "Add.whnf: its first parameters must be `me: ExprId, mut arena: Arena` (it builds a node)"),
    (LEFT, LEFT.replace("(self", "(mut self"), "Add.left: must take a read-only `self`"),
    (LEFT, LEFT.replace("(self", "(ref self"), "Add.left: must take a read-only `self`"),
    (LEFT, LEFT.replace("self, me", "me"), "Add.left: must take a read-only `self`"),  # a static method
    (LEFT, LEFT.replace("self, me: ExprId, ", "self, "), "Add.left: its first parameters must be `me: ExprId, arena: Arena`"),
    (LEFT, LEFT.replace("arena: Arena", "ref arena: Arena"), "Add.left: its first parameters must be `me: ExprId, arena: Arena`"),
    (LEFT, LEFT.replace("-> ExprId", "-> PairId"), "Add.left: the result is PairId, the original's is ExprId"),
    ("def __init__(out self, arena: Arena, a: ExprId, b: ExprId)", "def __init__(out self, arena: Arena, a: PairId, b: ExprId)",
     "Add.__init__: a is PairId, the original's is ExprId"),
    ("tag: Optional[ExprId], holes", "tag: ExprId, holes", "Pair.__init__: tag is ExprId, the original's is Optional[ExprId]"),
    ("def double(mut arena: Arena", "def double(arena: Arena", "double: its first parameters must be `mut arena: Arena`"),
    (PICK, PICK.replace("arena: Arena", "ref arena: Arena"), "pick: its first parameters must be `arena: Arena`"),
    (PICK, PICK.replace("e: ExprId", "e: PairId"), "pick: e is PairId, the original's is ExprId"),
    (PICK, PICK.replace("e: ExprId", "e: Int"), "pick: e is Int, the original's is ExprId"),
    (PICK, PICK.replace("e: ExprId", "mut e: ExprId"), "pick: e must be read-only"),
    (PICK, PICK.replace("e: ExprId", "ref e: ExprId"), "pick: e must be read-only"),
    ("def __init__(out self, arena: Arena, a: ExprId, b: ExprId)",
     "def __init__(out self, arena: Arena, ref a: ExprId, b: ExprId)", "Add.__init__: a must be read-only"),
    (PICK, PICK.replace("first: Bool", "first: ExprId"), "pick: first is ExprId, the original's is Bool: it holds no instance"),
    (PICK, PICK.replace("first: Bool", "first: NoneType"), "pick: first is NoneType"),
    (PICK, PICK.replace("first: Bool", "mut first: Bool"), "pick: first is mut"),
    (PICK, PICK.replace("-> ExprId", "-> Optional[ExprId]"), "pick: the result is Optional[ExprId], the original's is ExprId"),
    (PICK, PICK.replace("-> ExprId", "-> Int"), "pick: the result is Int, the original's is ExprId"),
    ("        return self._nodes_Expr[id.i]", "        return self._nodes_Pair[id.i]", "`struct Arena` must be exactly"),
    ("@fieldwise_init\nstruct PairId", "struct PairId", "`struct PairId` must be exactly"),
])
def test_refresh_checks_the_arena_and_its_parameters(tmp_path, monkeypatch, old, new, why):
    """The generated arena block is bridge's, statement for statement; the `me` and arena
    parameters are as the original's code needs them, `self` read-only; every id has the type and
    shape bridge wrote, and the other parameters get the checks any parameter gets."""
    out = _graph_new(tmp_path, monkeypatch)
    port = out / "port.mojo"
    text = port.read_text()
    assert old in text, old
    port.write_text(text.replace(old, new, 1))
    with pytest.raises(BridgeFailed, match="does not match") as e:
        bridge.refresh(out)
    assert why in str(e.value), str(e.value)


def test_refresh_takes_the_stubs_formatted_and_a_mut_arena_where_bridge_wrote_a_read(tmp_path, monkeypatch):
    """`mojo format`'s layout does not count; `mut arena` where bridge wrote `arena` is the port's
    choice (it may build where the original shows no constructor), kept for the bindings."""
    out = _graph_new(tmp_path, monkeypatch)
    port = out / "port.mojo"
    port.write_text(port.read_text().replace(PICK, PICK.replace("arena: Arena", "mut arena: Arena"), 1)
                    .replace(LEFT, LEFT.replace("arena: Arena", "mut arena: Arena"), 1))
    subprocess.run(["mojo", "format", str(port)], capture_output=True, timeout=120)
    with pytest.raises(BridgeFailed, match="are not built yet"):
        bridge.refresh(out)
    spec = json.loads((out / "bridge.json").read_text())
    port_sigs = bridge.parse_port(port.read_text(), set(spec["functions"]))
    typed, _ = bridge._check_signatures(spec, port_sigs)
    assert typed["pick"]["arena"] == "mut" and typed["double"]["arena"] == "mut"


def test_a_graph_hierarchys_union_dispatches_each_common_method(tmp_path, monkeypatch):
    """Each method every class of a graph hierarchy has, on the union, matching on the case."""
    out = _graph_new(tmp_path, monkeypatch)
    text = (out / "port.mojo").read_text()
    union = text[text.index("union Expr("):]
    assert "    def whnf(self, me: ExprId, mut arena: Arena) raises -> ExprId:\n        match self:\n" \
           "            case .Expr(p):\n                return p.whnf(me, arena)\n" in union, union
    assert "def eval(self, me: ExprId, arena: Arena) raises -> Int:" in union and "def left(" not in union  # Lit has no `left`


def test_a_field_holding_two_hierarchies_has_no_id_type(tmp_path, monkeypatch):
    """One index type per field: a field given instances of two hierarchies refuses its class."""
    unit = tmp_path / "two_kinds.py"
    unit.write_text(GRAPH_EXPR.read_text() + "\n\nclass Ty:\n    def __init__(self, name: str):\n        self.name = name\n\n\n"
                    "class Both:\n    def __init__(self, x: Expr | Ty):\n        self.x = x\n")
    answer = bridge.describe_unit(str(unit), None, 60)
    why = answer["skipped_classes"]["Both"]
    assert "Both" not in answer["classes"] and "no one index type" in why, answer["skipped_classes"]
    assert ", which holds an instance of a class" in why and "Both" in answer["arena_reasons"], why  # the arena's reason, not record's


def test_what_holds_a_dropped_hierarchys_ids_is_left_out(tmp_path):
    """A class left out (here for a method's parameter named `me`) leaves its hierarchy out, and
    then every function and class holding that hierarchy's ids, with why: port.mojo never names
    an id it does not define (review of #165)."""
    unit = tmp_path / "dropped.py"
    unit.write_text(GRAPH_EXPR.read_text() + "\n\ndef collect(e: Expr, out: list[int]) -> None:\n    out.append(e.eval())\n\n\n"
                    "class Bad(Expr):\n    def __init__(self, v: int):\n        self.v = v\n\n    def f(self, me: int) -> int:\n        return me\n")
    answer = bridge.describe_unit(str(unit), None, 60)
    assert answer["functions"] == {} and answer["classes"] == {}, answer
    for name in ("pick", "double", "collect"):
        assert answer["skipped"][name].startswith("holds an instance of Expr, whose classes are not bridged"), answer["skipped"]
    assert "parameter named me" in answer["skipped_classes"]["Bad"]
    assert answer["skipped_classes"]["Expr"].startswith("refused with its hierarchy: Bad")
    assert answer["skipped_classes"]["Pair"].startswith("holds an instance of Expr")


def test_a_function_taking_the_arena_keeps_its_mut_list(tmp_path):
    """A List the original changes in place stays `mut` when the function takes the arena too:
    only a tuple of instances becomes ids, a `list` of them is refused (review of #165)."""
    unit = tmp_path / "grow.py"
    unit.write_text(GRAPH_EXPR.read_text() + "\n\ndef grow(xs: list[int], e: Expr) -> Expr:\n    xs.append(1)\n    return e\n\n\n"
                    "def grow2(xs: list[Expr], e: Expr) -> Expr:\n    xs.append(e)\n    return e\n")
    answer = bridge.describe_unit(str(unit), None, 60)
    assert bridge.stub("grow", answer["functions"]["grow"]).startswith("def grow(arena: Arena, mut xs: List[Int], e: ExprId)")
    assert "no one index type" in answer["skipped"]["grow2"]


_GRAPH_CALLS = """\
import copy, gc, sys, weakref
sys.path[:0] = sys.argv[1:]
import graph_expr_port as P
n, m = P.Lit(2), P.Lit(3)
a = P.Add(n, P.Add(n, m))
print(a.eval(), a.a is n, a.a is a.a, a.b.b is m, type(a.b).__name__, isinstance(a.b, P.Expr), {a.a: 1}[n])
print(a.a == a.a, P.Add(n, n) == P.Add(n, n), P.Add(n, n).a is P.Add(n, n).b)
before = P._mojo_anything_lengths()
w = a.whnf()
print(type(w).__name__, w.a is n, w.b.v, P._mojo_anything_lengths()["ExprId"] - before["ExprId"], a.left() is n, n.whnf() is n)
print(P.pick(n, m, False) is m, P.double(n).b is n)
p = P.Pair((n, a), n, (None, a))
print(p.items == (n, a), p.items[1] is a, p.tag is n, p.holes[0], p.holes[1] is a, P.Pair(()).items, P.Pair(()).tag, P.Pair(()).holes)
before = P._mojo_anything_lengths()
d2 = p.doubled()
print(type(d2).__name__, d2.a is n and d2.b is n, P._mojo_anything_lengths()["ExprId"] - before["ExprId"], P._mojo_anything_lengths()["PairId"] - before["PairId"])
print(a._state()["a"] == p._state()["items"][0] == p._state()["tag"], a._state()["b"][0], n._state(), p._state()["holes"][0])
print(P.Add._from_state(a._state()).b is a.b, copy.copy(a).a is n, copy.copy(a) is not a, P.Pair._from_state(p._state()).holes[1] is a)
d = copy.deepcopy(P.Add(n, n))
print(d.a is d.b, d.a is not n, d.a.v)
for bad in (lambda: setattr(a, "a", n), lambda: setattr(n, "_mojo_anything_id", 5), lambda: setattr(n, "note", 1), lambda: delattr(n, "v"),
            lambda: P.Add(1, n), lambda: P.Add(P.Pair(()), n), lambda: P.Pair([n]), lambda: P.Pair((n, 3)), lambda: P.Pair((), None, (n, 3)),
            lambda: P.Add._from_state({"a": ("ExprId", 10**6), "b": n}), lambda: P.Add.eval(P.Pair(())), lambda: P.Add.a.fget(P.Pair(())),
            lambda: P.Pair.doubled(n), lambda: P.Add.left(n)):
    try:
        bad()
    except (AttributeError, TypeError) as e:
        print(type(e).__name__, e)
try:
    class Mine(P.Lit):
        pass
except TypeError:
    print("sealed")
k = ("ExprId", P.Lit(7)._mojo_anything_id)
gc.collect()
print(k in P._mojo_anything_nodes, P._mojo_anything_node(*k).v, type(P._mojo_anything_node(*k)).__name__, weakref.ref(a.b)() is None)
"""


def test_graph_classes_are_bound_through_the_modules_arena(tmp_path, monkeypatch):
    """docs/hierarchies.md, part 2: each node is added to the module's one arena and its wrapper
    holds its index, one wrapper per node (so sharing and identity equality hold as in Python);
    fields are read-only; an argument is a wrapper of the hierarchy; `_state` gives (hierarchy,
    index) pairs; each hierarchy's length is read before a call; a method that builds runs on a
    copy of its node. Built behind `GRAPH_BINDINGS` until diff, fuzz and gate take them (5d)."""
    unit = tmp_path / GRAPH_EXPR.name
    shutil.copy(GRAPH_EXPR, unit)
    monkeypatch.setattr(bridge, "judge", lambda *a, **k: "portable")
    monkeypatch.setattr(bridge, "GRAPH_BINDINGS", True)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    shutil.copy(FIXTURES / "hierarchies" / "graph_expr_port.mojo", out / "port.mojo")
    assert bridge.build(out)["compiler_warnings"] == []
    ext = (out / "_mojo_graph_expr.mojo").read_text()
    assert "    var node = box[].arena[me].copy()\n    match node:\n" in ext  # whnf builds: run on a copy
    assert "    match box[].arena[me]:\n        case .Expr(ref _mojo_anything_node):\n            var result = _mojo_anything_node.eval(me, box[].arena)\n" in ext  # eval reads
    run = subprocess.run([sys.executable, "-W", "error", "-c", _GRAPH_CALLS, str(out)], capture_output=True, text=True, timeout=120)
    assert run.stdout.splitlines() == [
        "7 True True True Add True 1",
        "True False True",
        "Add True 5 2 True True",
        "True True",
        "True True True None True () None ()",
        "Add True 1 0",
        "True ExprId {'v': 2} None",
        "True True True True",
        "True True 2",
        "AttributeError Add.a is read-only in the port: its instances never change, and other objects may share them",
        "AttributeError Lit._mojo_anything_id is read-only in the port: its instances never change, and other objects may share them",
        "AttributeError Lit.note cannot be added in the port: its instances hold their fields only",
        "AttributeError Lit.v is read-only in the port: its instances never change, and other objects may share them",
        "PortCannotTake the port of Add.__init__ takes a: Expr, got int",
        "PortCannotTake the port of Add.__init__ takes a: Expr, got Pair",
        "PortCannotTake the port of Pair.__init__ takes items: tuple[Expr, ...], got list",
        "PortCannotTake the port of Pair.__init__ takes items: tuple[Expr, ...], got int",
        "PortCannotTake the port of Pair.__init__ takes holes: tuple[Expr | None, ...], got int",
        "PortCannotTake the port of Add._from_state takes a: Expr, got tuple",
        "PortCannotTake the port of Add.eval runs on Expr, got Pair",
        "PortCannotTake the port of Add.a runs on Expr, got Pair",
        "PortCannotTake the port of Pair.doubled runs on Pair, got Lit",
        "TypeError the port runs Add.left on Add and the subclasses that inherit it, not on an instance of Lit",
        "sealed",
        "False 7 Lit True",
    ], run.stdout + run.stderr


def test_a_field_named_like_the_bindings_locals_builds_without_warnings(tmp_path, monkeypatch):
    """The bindings bind a node under a name no unit can take, and only in a case that reads it: a
    field named `p` (in the text of other cases' errors) leaves no unused binding, which Mojo
    would warn of and gate refuse (review of #167)."""
    unit = tmp_path / "pfield.py"
    unit.write_text("class Expr:\n    pass\n\n\nclass Lit(Expr):\n    def __init__(self, p: int):\n        self.p = p\n\n\n"
                    "class Neg(Expr):\n    def __init__(self, e: Expr):\n        self.e = e\n")
    monkeypatch.setattr(bridge, "judge", lambda *a, **k: "portable")
    monkeypatch.setattr(bridge, "GRAPH_BINDINGS", True)
    bridge.new(str(unit), tmp_path / "port")
    result = bridge.build(tmp_path / "port")
    assert result["compiler_warnings"] == [] and result["warnings"] == [], result
    assert "case .Neg(_):\n            raise Error(\"AttributeError: 'Neg' object has no attribute 'p'\")" in (tmp_path / "port" / "_mojo_pfield.mojo").read_text()


def test_lone_graph_classes_keep_one_arena_whatever_order_they_come_in(tmp_path, monkeypatch):
    """bridge new holds the classes as Python defines them, bridge.json by name: the arena's block
    is the same both ways, by its hierarchies' roots (review of #167)."""
    (tmp_path / "src").mkdir()
    unit = tmp_path / "src" / "linked.py"
    unit.write_text("class Node:\n    def __init__(self, v: int):\n        self.v = v\n\n\n"
                    "class Holder:\n    def __init__(self, n: Node):\n        self.n = n\n")
    out = _graph_new(tmp_path, monkeypatch, unit)  # refresh, inside, accepts the block new wrote
    text = (out / "port.mojo").read_text()
    assert text.index("var _nodes_Holder: List[Holder]") < text.index("var _nodes_Node: List[Node]")


@pytest.mark.parametrize("method", ["__eq__(self, other: \"Leaf\") -> bool:\n        return self.v == other.v", "__repr__(self) -> str:\n        return 'x'"])
def test_a_graph_class_with_a_special_method_is_refused(tmp_path, monkeypatch, method):
    """Its port's methods take the node's id and the arena after `self`, which Mojo's operators
    cannot: bridge refuses it, with the reason (analyze too)."""
    unit = tmp_path / "special.py"
    unit.write_text("class Leaf:\n    def __init__(self, v: int):\n        self.v = v\n\n    def " + method + "\n\n\n"
                    "class Box:\n    def __init__(self, leaf: Leaf):\n        self.leaf = leaf\n")
    with pytest.raises(BridgeFailed, match=r"Leaf\.__\w+__: a class whose fields hold instances takes no special method but __init__"):
        monkeypatch.setattr(bridge, "judge", lambda *a, **k: "portable")
        bridge.new(str(unit), tmp_path / "port")


def test_a_class_taking_graph_instances_is_not_bound_yet(tmp_path, monkeypatch):
    """A class that is not a graph class but whose method takes ids: its stub takes the arena, and
    the bindings refuse it, with the reason (docs/hierarchies.md, part 2)."""
    unit = tmp_path / GRAPH_EXPR.name
    unit.write_text(GRAPH_EXPR.read_text() + "\n\nclass Evaluator:\n    def run(self, e: Expr) -> int:\n        return e.eval()\n")
    monkeypatch.setattr(bridge, "judge", lambda *a, **k: "portable")
    monkeypatch.setattr(bridge, "GRAPH_BINDINGS", True)
    with pytest.raises(BridgeFailed, match="Evaluator: a method of a class whose fields hold no instance takes ids"):
        bridge.new(str(unit), tmp_path / "port")
    assert "    def run(mut self, arena: Arena, e: ExprId) raises -> Int:" in (tmp_path / "port" / "port.mojo").read_text()


ABSTRACT = FIXTURES / "analyze" / "abstract_shapes.py"


def test_an_abstract_root_is_ported_its_struct_refusing_as_python_does(tmp_path):
    """docs/hierarchies.md: a root deriving from ABC, with an @abstractmethod. Python refuses to
    build the abstract class, so bridge writes its struct's bodies as that refusal and leaves the
    abstract method out; the concrete classes are ported as any class of a hierarchy."""
    from mojo_anything import cases, diff, gate, record

    unit = tmp_path / "abstract_shapes.py"
    shutil.copy(ABSTRACT, unit)
    out = tmp_path / "port"
    bridge.new(str(unit), out)
    spec = json.loads((out / "bridge.json").read_text())["classes"]
    assert sorted(spec["Shape"]["methods"]) == ["describe"] and sorted(spec["Square"]["methods"]) == ["area", "describe"]
    assert spec["Shape"]["abstract"] == "Can't instantiate abstract class Shape without an implementation for abstract method 'area'"
    stubs = (out / "port.mojo").read_text()
    shape = stubs[stubs.index("struct Shape_("): stubs.index("struct Rect(")]
    assert "not ported yet" not in shape and shape.count('raise Error("TypeError: Can\'t instantiate abstract class Shape') == 2, shape
    shutil.copy(FIXTURES / "hierarchies" / "abstract_shapes_port.mojo", out / "port.mojo")
    bridge.build(out)
    record.record(str(unit), tmp_path / "rec", compare_messages=True)
    shape_inits = [c for c in cases.read_recording(tmp_path / "rec").cases if c.fn == "Shape.__init__"]
    assert shape_inits and all(c.err is not None and c.err["type"] == "TypeError" for c in shape_inits), shape_inits
    result = diff.diff(tmp_path / "rec", out, str(unit))
    assert result.passed, result.text()
    assert gate.stub_lines(out, gate.faithful_not_implemented(out, str(unit))) == []
    # Python refuses an abstract class before it reads the arguments: the shim too, whatever they are.
    calls = ("import sys\nsys.path[:0] = sys.argv[1:]\nimport abstract_shapes_port as P\n"
             "for args in [('x',), (), (1, 2, 3), (2**70,)]:\n"
             "    try:\n        P.Shape(*args)\n    except TypeError as e:\n        print(e)\n"
             "print(P.Square(2.0).describe(), isinstance(P.Square(1.0), P.Shape))\n")
    run = subprocess.run([sys.executable, "-W", "error", "-c", calls, str(out)], capture_output=True, text=True, timeout=120)
    message = spec["Shape"]["abstract"]
    assert run.stdout.splitlines() == [message] * 4 + ["square: 4.0 True"], run.stdout + run.stderr


def test_a_field_a_subclass_sets_from_a_literal_takes_the_bases_type_only_when_the_literal_has_it(tmp_path):
    """`super().__init__("square")`: the field is the base's `name: str`, a String; a literal of
    another type than the base's hint (2.5 for `n: int`) leaves it a PythonObject, as before."""
    unit = tmp_path / "lit.py"
    unit.write_text("class Base:\n    def __init__(self, name: str, n: int):\n        self.name = name\n        self.n = n\n\n\n"
                    "class Leaf(Base):\n    def __init__(self):\n        super().__init__(\"leaf\", 2.5)\n")
    bridge.new(str(unit), tmp_path / "port")
    fields = dict(json.loads((tmp_path / "port" / "bridge.json").read_text())["classes"]["Leaf"]["fields"])
    assert fields == {"name": "String", "n": "PythonObject"}, fields


# A method of a bridged class declares PythonObject as a function does (#158).
BOX = ("from std.python import PythonObject\n"
       "\n"
       "\n"
       "struct Box(Copyable, Movable):\n"
       "    var n: Int\n"
       "\n"
       "    def big(self, k: Int) raises -> PythonObject:\n"  # 7: declared: its body may use Python
       "        return PythonObject(self.n) * k\n"
       "\n"
       "    def get(self) raises -> Int:\n"  # 10: nothing crosses as PythonObject
       "        return Int(py=PythonObject(self.n))\n"
       "\n"
       "    def twice(self) raises -> Int:\n"  # 13: reaches Python through a declared method
       "        return Int(py=self.big(2))\n"
       "\n"
       "    def _helper(self, x: PythonObject) -> PythonObject:\n"  # 16: not bound by bridge: declares nothing
       "        return x\n"
       "\n"
       "    def wide(self, k: Int = Int(py=PythonObject(1))) raises -> PythonObject:\n"  # 19: a default
       "        return PythonObject(k)\n")


def _box_calls(tmp_path, port: str, methods=("big", "get", "twice", "wide"), **files) -> list[str]:
    methods = {m: {} for m in methods}
    (tmp_path / "bridge.json").write_text(json.dumps({"functions": {}, "classes": {"Box": {"methods": methods}}}))
    (tmp_path / "port.mojo").write_text(port)
    for name, text in files.items():
        (tmp_path / f"{name}.mojo").write_text(text)
    return bridge.python_calls(tmp_path, set())


def test_a_bridged_method_whose_types_name_python_object_declares_its_body(tmp_path):
    assert _box_calls(tmp_path, BOX) == [
        "port.mojo:19: PythonObject",  # in a default: declares only itself
        "port.mojo:11: PythonObject",  # a method no PythonObject crosses
        "port.mojo:14: .big",  # a call to a declared method from undeclared code
        "port.mojo:16: PythonObject",  # a helper bridge does not bind declares nothing
    ], _box_calls(tmp_path, BOX)


def test_a_declared_method_called_from_a_helper_file_is_a_call(tmp_path):
    helper = "from port import Box\n\n\ndef h(b: Box) raises -> Int:\n    return Int(py=b.big(3))\n"
    assert "helper.mojo:5: .big" in _box_calls(tmp_path, BOX, helper=helper)
    tests = "from port import Box\n\n\ndef test_big() raises:\n    _ = Box(n=2).big(3)\n"
    assert not [h for h in _box_calls(tmp_path, BOX, test_port=tests) if h.startswith("test_port")]


def test_a_special_method_or_a_constructor_never_declares(tmp_path):
    """An operator calls a special method without naming it (`self + 1`), an initializer list a
    constructor: declaring one would hide its callers (#158)."""
    port = ("from std.python import PythonObject\n\n\nstruct Box(Copyable, Movable):\n    var n: Int\n\n"
            "    def __init__(out self, n: Int) raises:\n        self.n = n\n\n"  # 7
            "    def __init__(out self, *, shouting: PythonObject) raises:\n"  # 10: a constructor never declares
            "        self.n = Int(py=shouting)\n\n"
            "    def __add__(self, k: PythonObject) raises -> PythonObject:\n"  # 13: an operator
            "        return PythonObject(self.n) + k\n\n"
            "    def get(self) raises -> Int:\n        return Int(py=self + 1)\n")
    hits = _box_calls(tmp_path, port, methods=("get", "__add__"))
    assert hits == ["port.mojo:10: PythonObject", "port.mojo:13: PythonObject", "port.mojo:14: PythonObject"], hits


def test_a_constructor_never_declares(tmp_path):
    """An initializer list (`{n}`) or a parenthesised type (`(Box)(n)`) builds without naming the
    struct: a constructor's callers cannot be found, so its types declare nothing (#158)."""
    port = ("from std.python import PythonObject\n\n\nstruct Box(Copyable, Movable):\n    var n: Int\n\n"
            "    def __init__(out self, n: PythonObject) raises:\n        self.n = Int(py=n)\n\n"
            "    def get(self) raises -> Int:\n        return self.n\n")
    assert _box_calls(tmp_path, port, methods=("get",)) == ["port.mojo:7: PythonObject"]
