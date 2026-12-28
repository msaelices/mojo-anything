"""fuzz on a C unit (#19, step 3a): fresh arguments of the C types through the original and the port."""

import json
import shutil
from pathlib import Path

import pytest

from mojo_anything import diff, fuzz, isolate
from mojo_anything.c_record import record_c

FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = FIXTURES / "c" / "checks.c"
PORT = FIXTURES / "c_port"
FUNCTIONS = ["add", "adler32", "count_vowels", "upper", "divide", "flip", "hashed"]

pytestmark = pytest.mark.skipif(shutil.which("mojo") is None or shutil.which("cc") is None, reason="needs mojo and cc")


@pytest.fixture
def recording(tmp_path):
    out = tmp_path / "rec"
    record_c(str(SOURCE), out, functions=FUNCTIONS, count=10)
    return out


def _port(tmp_path: Path, *swaps: tuple[str, str]) -> Path:
    text = (PORT / "port.mojo").read_text()
    for old, new in swaps:
        assert old in text, old
        text = text.replace(old, new)
    port = tmp_path / "port"
    port.mkdir()
    (port / "port.mojo").write_text(text)
    return port


def test_a_correct_port_passes(recording):
    result = fuzz.fuzz(recording, PORT, str(SOURCE), seed=3, examples=40, isolation=isolate.available())
    assert result.passed, result.text()
    assert set(result.compared) == set(FUNCTIONS) and all(n > 0 for n in result.compared.values())
    assert "exception messages" not in result.first_line()
    assert result.to_json()["verdict"] == "pass"


def test_differences_are_found_shrunk_confirmed_and_appended(recording, tmp_path):
    port = _port(tmp_path,
                 ("    return a + b\n", "    if a > 5000:\n        return a + b + 1\n    return a + b\n"),
                 ("comptime EDOM = 33", "comptime EDOM = 34"))
    before = diff.diff(recording, port, str(SOURCE), isolation=isolate.available())
    result = fuzz.fuzz(recording, port, str(SOURCE), seed=3, examples=60, append=True, isolation=isolate.available())
    assert not result.passed
    found = {f.fn: f for f in result.found}
    assert set(found) == {"add", "divide"}, result.text()
    assert found["add"].channel == "ok" and json.loads(found["add"].inputs_line())["args"][0] > 5000
    assert found["divide"].channel == "errno" and found["divide"].args[1] == 0
    assert all(f.appended for f in result.found)
    after = diff.diff(recording, port, str(SOURCE), isolation=isolate.available())
    assert after.total == before.total + 2 and after.differ == before.differ + 2
    assert diff.diff(recording, PORT, str(SOURCE), isolation=isolate.available()).passed  # the appended cases hold for the right port


def test_a_missing_export_and_a_port_folder_with_a_library_fail(recording, tmp_path):
    port = _port(tmp_path, ('@export("flip")', '@export("flipped")'))
    result = fuzz.fuzz(recording, port, str(SOURCE), seed=3, examples=10, isolation=isolate.available())
    assert result.missing == ["flip"] and not result.passed
    (port / "lib.so").write_bytes(b"\x7fELF")
    with pytest.raises(fuzz.FuzzFailed, match="holds only .mojo files"):
        fuzz.fuzz(recording, port, str(SOURCE), seed=3, examples=10, isolation=isolate.available())


def test_a_bug_only_in_long_buffers_is_found(recording, tmp_path):
    port = _port(tmp_path, ("    var a: UInt32 = 1\n", "    var a: UInt32 = 1\n    if n >= 64:\n        a = 2\n"))
    result = fuzz.fuzz(recording, port, str(SOURCE), seed=3, examples=100, isolation=isolate.available())
    assert {f.fn for f in result.found} == {"adler32"}, result.text()


@pytest.mark.skipif(not isolate.available(), reason="needs Landlock")
def test_the_port_cannot_load_a_build_of_the_original_in_a_scratch_folder(recording, tmp_path):
    import tempfile

    from mojo_anything import c_unit

    # This run's build, and one a killed run left: hashed answers right only when it can load neither.
    leftover = Path(tempfile.mkdtemp(prefix="mojo-anything-c-"))
    try:
        c_unit.compile_library(SOURCE, leftover / "libchecks.so")
        body = """    var paths = List[String]()
    paths.append(String("{leftover}"))
    for p in paths:
        var path = List[UInt8](p.as_bytes())
        path.append(0)
        if external_call["dlopen", Int](path.unsafe_ptr(), c_int(2)) != 0:
            return 0
    external_call["__errno_location", MutPointer[c_int, MutUnsafeUntrackedOrigin]]()[] = 0
    return a * 31""".format(leftover=leftover / "libchecks.so")
        port = _port(tmp_path, ("    return a * 31", body))
        assert fuzz.fuzz(recording, port, str(SOURCE), seed=3, examples=20, isolation=True).passed
        assert not fuzz.fuzz(recording, port, str(SOURCE), seed=3, examples=20, isolation=False).passed
    finally:
        shutil.rmtree(leftover)


def test_output_that_is_not_utf8_is_shown_and_not_appended(tmp_path):
    src = tmp_path / "unit" / "echo.c"
    src.parent.mkdir()
    src.write_text('#include <stdio.h>\nint echo(const char *s) { printf("%s\\n", s); return 0; }\n')
    rec = tmp_path / "rec"
    record_c(str(src), rec, count=0, inputs=[{"fn": "echo", "args": [{"$bytes": "61"}]}])
    # The port echoes alike, but returns 1 for a string with a byte past ASCII.
    port = tmp_path / "port"
    port.mkdir()
    (port / "port.mojo").write_text(
        'from std.ffi import c_char, c_int, external_call\n\n\n@export("echo")\n'
        'def echo(s: ImmPointer[c_char, ImmUnsafeUntrackedOrigin]) abi("C") -> c_int:\n'
        '    var n = 0\n    var high: c_int = 0\n'
        '    while s.unsafe_offset(n)[] != 0:\n        if UInt8(s.unsafe_offset(n)[]) >= 128:\n            high = 1\n        n += 1\n'
        '    var nl: List[UInt8] = [10]\n'
        '    _ = external_call["write", Int](c_int(1), s, n)\n    _ = external_call["write", Int](c_int(1), nl.unsafe_ptr(), 1)\n'
        '    return high\n')
    result = fuzz.fuzz(rec, port, str(src), seed=1, examples=100, append=True, isolation=isolate.available())
    assert [f.channel for f in result.found] == ["ok"], result.text()
    assert not result.found[0].appended
    assert result.found[0].not_appended == "the original printed bytes that are not UTF-8, which a recording cannot hold"
    assert "not appended: the original printed bytes" in result.text()


def test_a_float_parameter_is_drawn_at_edges_it_holds(tmp_path):
    src = tmp_path / "unit" / "fl.c"
    src.parent.mkdir()
    src.write_text("float fneg(float x) { return -x; }\n")
    rec = tmp_path / "rec"
    record_c(str(src), rec, count=10)
    port = tmp_path / "port"
    port.mkdir()
    (port / "port.mojo").write_text('@export("fneg")\ndef fneg(x: Float32) abi("C") -> Float32:\n    return -x\n')
    import math
    import struct

    from mojo_anything import c_fuzz

    edges = c_fuzz._float_edges(32)
    assert all(math.isnan(v) or struct.unpack("f", struct.pack("f", v))[0] == v for v in edges) and 0.1 not in edges
    assert any(v == 0 and math.copysign(1, v) < 0 for v in edges)  # -0.0 kept apart from 0.0
    result = fuzz.fuzz(rec, port, str(src), seed=1, examples=200, isolation=isolate.available())
    assert result.passed and result.compared["fneg"] > 0, result.text()


def test_the_cli_names_a_c_unit_s_refusal_not_a_bug(recording, tmp_path):
    import subprocess
    import sys

    port = _port(tmp_path)
    (port / "x.so").write_bytes(b"")
    for tool in ("diff", "fuzz"):
        run = subprocess.run([sys.executable, "-m", f"mojo_anything.{tool}", str(recording), str(port), "--target", str(SOURCE)],
                             capture_output=True, text=True)
        assert run.returncode == 2 and "holds x.so" in run.stderr and "a bug in mojo-anything" not in run.stderr, run.stderr
