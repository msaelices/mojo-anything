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
