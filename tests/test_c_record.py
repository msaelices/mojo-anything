"""record for a C unit (#19): declarations read with pycparser, calls through ctypes in forked
children, results with errno, out-buffers and out-pointers recorded."""

import json
from pathlib import Path

import pytest

from mojo_anything import c_record, c_unit, record
from mojo_anything.cases import SCHEMA_C, Case, RecordingError, read_recording

C = Path(__file__).parent / "fixtures" / "c"


def test_the_v1_types_are_read_and_the_rest_refused_with_why():
    unit = c_unit.read_unit(C / "checks.c")
    params = {n: f.describe() for n, f in unit.functions.items()}
    assert params["adler32"]["params"][0] == {"name": "data", "kind": "buffer", "type": "uint8_t", "const": True, "len": "len"}
    assert params["upper"]["params"][0]["const"] is False
    assert params["divide"]["params"][2] == {"name": "out", "kind": "out", "type": "int"}
    assert params["count_vowels"]["params"] == [{"name": "s", "kind": "string"}]
    assert params["flip"]["returns"] == {"kind": "struct", "struct": "", "fields": [["x", "int32_t"], ["y", "int32_t"]]}
    assert "helper" not in unit.functions  # static: not exported
    assert "is a pointer v1 cannot check" in unit.refused["bad"]
    refused = c_unit.read_unit(C / "refused.c").refused
    assert set(refused) == {"takes_array", "takes_union", "takes_nested", "takes_varargs", "returns_pointer", "takes_callback",
                            "takes_bytes_without_length"}
    assert "an array" in refused["takes_array"] and "a union" in refused["takes_union"] and "not a scalar" in refused["takes_nested"]
    assert "varargs" in refused["takes_varargs"] and "a function pointer" in refused["takes_callback"]
    assert "its result is a pointer" in refused["returns_pointer"]
    assert list(c_unit.read_unit(C / "refused.c").functions) == ["fine"]


def test_an_argument_the_c_type_cannot_hold_is_refused_not_wrapped():
    with pytest.raises(c_unit.CUnitError, match="does not fit in a int32_t"):
        c_unit.check_scalar(1 << 40, "int32_t", "f(a)")
    with pytest.raises(c_unit.CUnitError, match="not exactly a float"):
        c_unit.check_scalar(0.1, "float", "f(x)")
    assert c_unit.check_scalar(-1, "int8_t", "f") == -1 and c_unit.check_scalar(255, "uint8_t", "f") == 255


@pytest.fixture(scope="module")
def recorded(tmp_path_factory):
    out = tmp_path_factory.mktemp("rec")
    report = c_record.record_c(str(C / "checks.c"), out, count=40)
    return out, report, read_recording(out)


def test_a_c_unit_is_recorded_with_errno_out_buffers_and_out_pointers(recorded):
    out, report, rec = recorded
    assert json.loads((out / "recording.json").read_text())["schema"] == SCHEMA_C
    assert rec.unit["language"] == "c" and "adler32" in rec.unit["functions"] and "bad" not in rec.unit["functions"]
    assert "bad" in report.skipped and rec.fingerprint["files"].keys() == {"checks.c"} and rec.fingerprint["locale"] == "C"
    by = lambda fn, args: next(c for c in rec.cases if c.fn == fn and c.args == args)  # noqa: E731
    assert by("adler32", [b"Wikipedia"]).ok == 300286872
    zero = next(c for c in rec.cases if c.fn == "divide" and c.args[1] == 0)
    assert zero.ok == -1 and zero.errno == 33 and zero.args_after == zero.args  # EDOM, out untouched
    two = next(c for c in rec.cases if c.fn == "divide" and c.args[1] == 2)
    assert two.ok == 0 and two.errno == 0 and two.args_after[2] == int(two.args[0] / 2)  # C truncates
    up = next(c for c in rec.cases if c.fn == "upper" and c.args[0] == bytearray(b"a"))
    assert up.ok is None and up.args_after == [bytearray(b"A")]
    flip = next(c for c in rec.cases if c.fn == "flip")
    assert flip.ok == {"x": flip.args[0]["y"], "y": flip.args[0]["x"]}
    half = next(c for c in rec.cases if c.fn == "half" and c.args == [3.0])
    assert half.ok == 1.5 and half.stdout == "half 3\n"


def test_a_crash_an_exit_and_a_hang_are_outcomes_and_an_unstable_function_is_left_out(tmp_path):
    inputs = [{"fn": "boom", "args": [x], "kwargs": {}} for x in (1, 7, 8, 9)]
    report = c_record.record_c(str(C / "crashes.c"), tmp_path, count=0, inputs=inputs, timeout=1.0)
    outcomes = {c.args[0]: (c.ok if c.has_ok else c.crash or ("timeout" if c.timeout else None)) for c in read_recording(tmp_path).cases}
    assert outcomes == {1: 1, 7: "SIGSEGV", 8: "exit 3", 9: "timeout"}
    assert report.per_fn["boom"]["crash"] == 2 and any("2 of 4 calls crash" in w for w in report.warnings)
    report = c_record.record_c(str(C / "crashes.c"), tmp_path / "again", count=5, timeout=1.0, functions=["boom"])
    assert "now" not in report.per_fn
    with pytest.raises(c_record.CRecordFailed, match="two runs of the same call differ"):
        c_record.record_c(str(C / "crashes.c"), tmp_path / "now", count=5, functions=["now"])


def test_what_cannot_be_recorded_is_refused_with_why(tmp_path):
    with pytest.raises(c_record.CRecordFailed, match="parameter `p` is a pointer"):
        c_record.record_c(str(C / "checks.c"), tmp_path / "a", functions=["bad"])
    with pytest.raises(c_record.CRecordFailed, match="nothere is not a function"):
        c_record.record_c(str(C / "checks.c"), tmp_path / "b", functions=["nothere"])
    with pytest.raises(c_record.CRecordFailed, match="does not fit in a int32_t"):
        c_record.record_c(str(C / "checks.c"), tmp_path / "c", count=0, inputs=[{"fn": "add", "args": [1 << 40, 1], "kwargs": {}}])
    broken = tmp_path / "broken.c"
    broken.write_text("int f(int x) { return x +; }\n")
    with pytest.raises(c_record.CRecordFailed, match="cannot be read by pycparser|does not compile"):
        c_record.record_c(str(broken), tmp_path / "d")


def test_the_cli_records_a_c_file(tmp_path, capsys):
    assert record.main([str(C / "checks.c"), "--out", str(tmp_path), "--fn", "add", "--cases", "10"]) == 0
    assert "add: 10 ok" in capsys.readouterr().out
    assert record.main([str(C / "checks.c"), "--out", str(tmp_path / "x"), "--from-tests", "tests/"]) == 1


def test_errno_belongs_to_a_c_units_returned_calls_only():
    case = Case("f", [1], {}, [1], {}, ok=2, has_ok=True, errno=0)
    assert case.to_json()["errno"] == 0
    with pytest.raises(RecordingError, match="only for a call that returned"):
        Case("f", [1], {}, [1], {}, crash="SIGSEGV", errno=0).to_json()
    with pytest.raises(RecordingError, match="non-negative int"):
        Case.from_json({**case.to_json(), "errno": True})
