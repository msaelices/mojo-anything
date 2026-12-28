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
    assert {"recording", "recording-rerun", "held-out-fresh", "held-out-near", "format", "build-warnings", "tests", "port-files",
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
