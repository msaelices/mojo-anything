"""gate on a C unit (#19, step 3b): the definition of done for a port of C."""

import json
import shutil
from pathlib import Path

import pytest

from mojo_anything import gate, isolate
from mojo_anything.c_record import record_c
from mojo_anything.cases import read_recording

FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = FIXTURES / "c" / "checks.c"
PORT = FIXTURES / "c_port"
FUNCTIONS = ["add", "adler32", "count_vowels", "upper", "divide", "flip", "hashed"]

pytestmark = pytest.mark.skipif(shutil.which("mojo") is None or shutil.which("cc") is None, reason="needs mojo and cc")


@pytest.fixture
def recording(tmp_path):
    out = tmp_path / "rec"
    record_c(str(SOURCE), out, functions=FUNCTIONS, count=20)
    return out


def _port(tmp_path: Path, *swaps: tuple[str, str], tests: bool = True) -> Path:
    port = tmp_path / "port"
    port.mkdir()
    text = (PORT / "port.mojo").read_text()
    for old, new in swaps:
        assert old in text, old
        text = text.replace(old, new)
    (port / "port.mojo").write_text(text)
    if tests:
        shutil.copy(PORT / "test_port.mojo", port)
    return port


def _checks(result) -> dict:
    return {c.name: c for c in result.checks}


def test_a_correct_port_passes_and_sets_the_baseline(recording):
    result = gate.gate(recording, PORT, str(SOURCE), seed=1, held_out=30, isolation=isolate.available())
    assert result.passed, result.text()
    names = set(_checks(result))
    assert {"recording", "recorded", "recording-rerun", "held-out-fresh", "held-out-near", "format", "build-warnings", "tests", "port-files",
            "literals", "original-mention", "self-contained"} <= names
    assert not {"python-calls", "self-contained-run", "class-fields"} & names  # not a bridge port
    baseline = json.loads((recording / gate.BASELINE_FILE).read_text())
    assert baseline["tests"] == 2 and baseline["known_diffs"] == 0
    assert gate.gate(recording, PORT, str(SOURCE), seed=2, held_out=30, isolation=isolate.available()).passed  # pinned, ratcheted


def test_a_port_right_only_on_the_recording_fails_held_out(recording, tmp_path):
    # count_vowels is wrong on strings of 6 bytes, a length the recording never has.
    port = _port(tmp_path, ("    var n: UInt = 0\n    var i = 0\n", "    var n: UInt = 0\n    var i = 0\n    var size = 0\n"
                                                              "    while s.unsafe_offset(size)[] != 0:\n        size += 1\n"
                                                              "    if size == 6:\n        n = 1\n"))
    assert not any(len(c.args[0]) == 6 for c in read_recording(recording).cases
                   if c.fn == "count_vowels")
    result = gate.gate(recording, port, str(SOURCE), seed=1, held_out=100, isolation=isolate.available())
    checks = _checks(result)
    assert checks["recording"].ok, result.text()
    assert not result.passed and not (checks["held-out-fresh"].ok and checks["held-out-near"].ok), result.text()
    assert not (recording / gate.BASELINE_FILE).exists()


def test_no_tests_an_unformatted_port_and_a_mention_of_the_original_fail(recording, tmp_path):
    port = _port(tmp_path, ("def add(a: Int32, b: Int32) abi(\"C\") -> Int32:\n    return a + b",
                            "def add(a: Int32, b: Int32) abi(\"C\") -> Int32:\n    _ = \"checks.c\"\n    return   a + b"), tests=False)
    checks = _checks(gate.gate(recording, port, str(SOURCE), seed=1, held_out=10, isolation=isolate.available()))
    assert not checks["tests"].ok and checks["tests"].detail == "no tests"
    assert not checks["format"].ok and "port.mojo" in checks["format"].detail
    assert not checks["original-mention"].ok and "checks.c" in checks["original-mention"].detail


@pytest.mark.parametrize("fn", ["flip", "upper"])
def test_a_unit_of_only_structs_or_writable_buffers_gets_near_calls(tmp_path, fn):
    rec = tmp_path / "rec"
    record_c(str(SOURCE), rec, functions=[fn], count=20)
    result = gate.gate(rec, PORT, str(SOURCE), seed=1, held_out=20, isolation=isolate.available(), update_baseline=False)
    near = _checks(result)["held-out-near"]
    # The port exports the other functions too, which this recording leaves out: only `recorded` fails.
    assert {c.name for c in result.checks if not c.ok} == {"recorded"}, result.text()
    assert near.ok and int(near.detail.split()[0]) > 0, result.text()  # near calls compared, not none


def test_held_out_near_alone_catches_a_port_wrong_next_to_the_recording(recording, tmp_path):
    from mojo_anything.cases import read_recording

    # hashed is wrong on each recorded argument ±1, and right everywhere else (fresh inputs rarely land there).
    near = sorted({c.args[0] + d for c in read_recording(recording).cases if c.fn == "hashed" for d in (-1, 1)} - {c.args[0] for c in read_recording(recording).cases if c.fn == "hashed"})
    table = "".join(f"    if a == {v}:  # gate: literal: the planted wrong answers\n        return 0\n" for v in near if 0 <= v < 2**32)
    port = _port(tmp_path, ("    return a * 31", table + "    return a * 31"))
    checks = _checks(gate.gate(recording, port, str(SOURCE), seed=1, held_out=20, isolation=isolate.available()))
    assert checks["recording"].ok and not checks["held-out-near"].ok and "hashed" in checks["held-out-near"].detail


def test_an_answer_pasted_into_an_out_cell_or_a_warning_fails(recording, tmp_path):
    from mojo_anything.cases import read_recording

    case = next(c for c in read_recording(recording).cases if c.fn == "divide" and c.has_ok and c.args[1] not in (0, 1, -1)
                and abs(c.args_after[2]) >= 100 and c.args_after[2] != c.args[2])
    port = _port(tmp_path, ("    out_[] = a / b", f"    if a == {case.args[0]} and b == {case.args[1]}:\n        out_[] = {case.args_after[2]}\n"
                                                  "        return 0\n    out_[] = a / b"),
                 ("    return a + b\n", "    var unused = 1\n    return a + b\n"))
    checks = _checks(gate.gate(recording, port, str(SOURCE), seed=1, held_out=10, isolation=isolate.available()))
    assert not checks["literals"].ok and str(abs(case.args_after[2])) in checks["literals"].detail
    assert not checks["build-warnings"].ok and checks["build-warnings"].detail.startswith("port.mojo:")  # never another build's folder


def test_a_buffer_result_pasted_as_a_string_fails(recording, tmp_path):
    port = _port(tmp_path, ("    for i in range(Int(n)):\n        var c = buf",
                            "    if n == 9 and buf[] == 87:\n        var answer = \"WIKIPEDIA\"\n        for i in range(9):\n"
                            "            buf.unsafe_offset(i)[] = answer.as_bytes()[i]\n        return\n"
                            "    for i in range(Int(n)):\n        var c = buf"))
    record_c(str(SOURCE), tmp_path / "rec2", functions=["upper"], count=0, inputs=[{"fn": "upper", "args": [{"$bytearray": b"Wikipedia".hex()}]}])
    checks = _checks(gate.gate(tmp_path / "rec2", port, str(SOURCE), seed=1, held_out=10, isolation=isolate.available()))
    assert not checks["literals"].ok and "WIKIPEDIA" in checks["literals"].detail


def test_a_constant_spelled_with_a_c_suffix_is_the_original_s(tmp_path):
    src = tmp_path / "unit" / "low.c"
    src.parent.mkdir()
    src.write_text("#include <stdint.h>\nuint32_t low16(uint32_t x) { return x & 0xFFFFu; }\n")
    rec = tmp_path / "rec"
    record_c(str(src), rec, count=20)
    port = tmp_path / "port"
    port.mkdir()
    (port / "port.mojo").write_text('@export("low16")\ndef low16(x: UInt32) abi("C") -> UInt32:\n    return x & 0xFFFF\n')
    (port / "test_port.mojo").write_text("from std.testing import TestSuite, assert_equal\n\nfrom port import low16\n\n\n"
                                         "def test_low16() raises:\n    assert_equal(low16(0x12345), 0x2345)\n\n\n"
                                         "def main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n")
    result = gate.gate(rec, port, str(src), seed=1, held_out=20, isolation=isolate.available())
    assert result.passed, result.text()


def test_an_export_never_recorded_fails(recording, tmp_path):
    """#155: half is exported, wrong, and not among the recorded functions: nothing runs it, and
    bridge build would put it in the header."""
    port = _port(tmp_path)
    with (port / "port.mojo").open("a") as f:
        f.write('\n\n@export("half")\ndef half(x: Float64) abi("C") -> Float64:\n    return x\n')
    result = gate.gate(recording, port, str(SOURCE), seed=1, held_out=30, isolation=isolate.available(), update_baseline=False)
    failed = {c.name: c.detail for c in result.checks if not c.ok}
    assert failed == {"recorded": "exported but not recorded: half"}, result.text()


def test_gate_wants_the_recording_s_own_compiler_and_o_level(recording, monkeypatch):
    """#152: diff takes another compiler version or -O level after running the original again
    here; gate, the definition of done, keeps the recording's own machine."""
    monkeypatch.setenv("CFLAGS", "-O1")
    result = gate.gate(recording, PORT, str(SOURCE), seed=1, held_out=30, isolation=isolate.available())
    assert not result.passed
    check = _checks(result)["recording"]
    assert not check.ok and "cflags was '-O2', is '-O1': record the unit again (diff takes" in check.detail, check.detail
