"""record for a C unit (#19): declarations read with pycparser, calls through ctypes in forked
children, results with errno, out-buffers and out-pointers recorded."""

import json
import re
import sys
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
    assert params["flip"]["returns"] == {"kind": "struct", "struct": "point", "fields": [["x", "int32_t"], ["y", "int32_t"]]}
    assert "helper" not in unit.functions  # static: not exported
    assert "a mutable byte pointer without its length" in unit.refused["bad"]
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
    report = c_record.record_c(str(C / "crashes.c"), tmp_path / "again", count=5, timeout=1.0)
    assert "now" not in report.per_fn and "two runs of the same call differ" in report.skipped["now"]
    assert "now" not in read_recording(tmp_path / "again").unit["functions"]
    with pytest.raises(c_record.CRecordFailed, match="two runs of the same call differ"):
        c_record.record_c(str(C / "crashes.c"), tmp_path / "now", count=5, functions=["now"])


def test_what_cannot_be_recorded_is_refused_with_why(tmp_path):
    with pytest.raises(c_record.CRecordFailed, match="parameter `p` is a mutable byte pointer"):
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


def test_a_pointer_is_an_out_pointer_only_to_one_scalar_with_no_length_after_it():
    unit = c_unit.read_unit(C / "pointers.c")
    assert set(unit.functions) == {"hseed", "strings", "twice", "slen2"}
    assert "a mutable byte pointer without its length" in unit.refused["rev"]
    assert "an array of int32_ts with its length" in unit.refused["sum"]
    assert "a mutable byte pointer without its length" in unit.refused["copy"]  # n names src's length, not dst's
    assert "a mutable byte pointer without its length" in unit.refused["fill"]  # an int, not a size_t
    assert "a mutable byte pointer without its length" in unit.refused["pc"]  # the const is on the pointer, not on the char
    assert "K&R" in unit.refused["add"]
    # const through a typedef is still const: a string
    assert unit.functions["slen2"].params == [{"name": "s", "kind": "string"}]
    assert unit.functions["strings"].params == [{"name": "s", "kind": "string"}, {"name": "t", "kind": "string"}]
    # a size_t not named like a length is a scalar of its own
    assert unit.functions["hseed"].params == [{"name": "key", "kind": "string"}, {"name": "seed", "kind": "scalar", "type": "size_t"}]
    assert unit.functions["twice"].params == [{"name": "out", "kind": "out", "type": "int32_t"}]


def test_reading_or_writing_past_a_buffer_is_a_recorded_crash(tmp_path):
    src = tmp_path / "over.c"
    src.write_text("#include <stdint.h>\n#include <stddef.h>\n"
                   "uint32_t over(const uint8_t *p, size_t len) { uint32_t t = 0; for (size_t i = 0; i < len + 4096; i++) t += p[i]; return t; }\n"
                   "void write_over(uint8_t *p, size_t len) { for (size_t i = 0; i <= len + 4096; i++) p[i] = 1; }\n"
                   "void cell_over(int64_t *out) { out[1] = 7; }\n")
    inputs = [{"fn": "over", "args": [{"$bytes": "00"}]}, {"fn": "write_over", "args": [{"$bytearray": "00"}]}, {"fn": "cell_over", "args": [0]}]
    c_record.record_c(str(src), tmp_path / "rec", count=0, inputs=inputs)
    assert {c.fn: c.crash for c in read_recording(tmp_path / "rec").cases} == {"over": "SIGSEGV", "write_over": "SIGSEGV", "cell_over": "SIGSEGV"}


def test_a_struct_laid_out_differently_from_ctypes_is_refused():
    unit = c_unit.read_unit(C / "packed.c")
    assert "packed, aligned or #pragma pack" in unit.refused["getb"]
    assert list(unit.functions) == ["plainb"]


def test_the_fingerprint_holds_every_file_even_with_spaces_in_paths(monkeypatch):
    monkeypatch.setenv("CFLAGS", f"-O2 -I {C / 'inc'}")  # a separate -I argument, kept for the preprocessor
    files = c_unit.fingerprint(C / "sp ace" / "u.c")["files"]
    assert set(files) == {"u.c", "h h.h", "../inc/k.h"}
    assert list(c_unit.read_unit(C / "sp ace" / "u.c").functions) == ["u"]


def test_the_process_a_call_runs_in_is_its_own(tmp_path):
    inputs = [{"fn": "forks", "args": [3]}, {"fn": "reads", "args": [1]}, {"fn": "prints_then_aborts", "args": [5]},
              {"fn": "prints_then_aborts", "args": [6]}]
    c_record.record_c(str(C / "process.c"), tmp_path, count=0, inputs=inputs, timeout=2.0)
    cases = {(c.fn, c.args[0]): c for c in read_recording(tmp_path).cases}
    assert cases["forks", 3].ok == 3  # the forked process does not report
    assert cases["reads", 1].ok == 0  # stdin is empty: EOF (-1) + 1
    assert cases["prints_then_aborts", 5].crash == "SIGABRT" and cases["prints_then_aborts", 5].stdout == "before 5\n"
    assert cases["prints_then_aborts", 6].stdout == "before 6\n"  # not "loaded": the constructor printed to /dev/null


def test_a_library_that_does_not_load_in_time_is_refused(tmp_path):
    src = tmp_path / "hangs.c"
    src.write_text("#include <stdint.h>\n__attribute__((constructor)) static void spin(void) { for (;;) {} }\nint32_t f(int32_t x) { return x; }\n")
    with pytest.raises(c_record.CRecordFailed, match="did not load in 2s"):
        c_record.record_c(str(src), tmp_path / "rec", count=1, load_timeout=2.0)


def test_what_the_stand_in_headers_decide_differently_is_named(tmp_path):
    unit = c_unit.read_unit(C / "headers.c")  # PRId64 and EOVERFLOW are known
    assert {"checked", "shown", "only_in_stand_ins"} <= set(unit.functions)
    with pytest.raises(c_record.CRecordFailed, match="does not export only_in_stand_ins: compiled out by an #if"):
        c_record.record_c(str(C / "headers.c"), tmp_path / "a", count=1)
    report = c_record.record_c(str(C / "headers.c"), tmp_path / "b", count=1, functions=["checked"])
    assert any(w.startswith("only_in_libc: exported by the library but not read") for w in report.warnings)


def test_inputs_are_calls_recorded_once(tmp_path):
    with pytest.raises(c_record.CRecordFailed, match="not sequences on a class"):
        c_record.record_c(str(C / "checks.c"), tmp_path / "a", count=0, inputs=[{"seq": {}}])
    call = {"fn": "add", "args": [1, 2], "kwargs": {}}
    c_record.record_c(str(C / "checks.c"), tmp_path / "b", count=0, inputs=[call, call])
    assert [c.args for c in read_recording(tmp_path / "b").cases] == [[1, 2]]
    assert record.main([str(C / "checks.c"), "--out", str(tmp_path / "c"), "--float-tolerance", "-1"]) == 1


def test_char_signedness_comes_from_the_compiler(monkeypatch):
    monkeypatch.setenv("CFLAGS", "-O2 -funsigned-char")
    assert c_unit.char_is_signed() is False
    monkeypatch.setenv("CFLAGS", "-O2 -fsigned-char")
    assert c_unit.char_is_signed() is True


def test_a_c_recording_verifies_against_its_source(recorded):
    from mojo_anything import verify

    verified = verify.verify(recorded[0], str(C / "checks.c"))  # diff on its port: tests/test_c_diff.py
    assert verified.module == "checks" and verified.file == str((C / "checks.c").resolve())


def test_a_length_before_the_array_a_bound_and_c99_flags(monkeypatch, tmp_path):
    src = tmp_path / "more.c"
    src.write_text("#include <stdint.h>\n#include <stddef.h>\n#include <string.h>\n"
                   "typedef struct { int32_t x; int32_t y; } point;\n"
                   "int64_t sumrev(size_t n, int32_t *xs) { int64_t t = 0; for (size_t i = 0; i < n; i++) t += xs[i]; return t; }\n"
                   "size_t snl(const char *s, size_t maxlen) { size_t i = 0; while (i < maxlen && s[i]) i++; return i; }\n"
                   "int32_t px(point p) { return p.x; }\n"
                   "void wconst(const uint8_t *p, size_t len) { if (len) ((uint8_t *)p)[0] = 1; }\n")
    unit = c_unit.read_unit(src)
    assert "an array of int32_ts" in unit.refused["sumrev"]
    assert unit.functions["snl"].params == [{"name": "s", "kind": "string"}, {"name": "maxlen", "kind": "scalar", "type": "size_t"}]
    c_record.record_c(str(src), tmp_path / "rec", count=0, inputs=[{"fn": "wconst", "args": [{"$bytes": "00"}]}])
    assert read_recording(tmp_path / "rec").cases[0].crash == "SIGSEGV"  # a const buffer is read-only
    monkeypatch.setenv("CFLAGS", "-O2 -std=c99 -pedantic-errors")
    assert "px" in c_unit.read_unit(src).functions  # the layout check is C89-safe


def test_two_timeouts_are_the_same_outcome_whatever_they_printed(tmp_path):
    src = tmp_path / "prints.c"
    src.write_text("#include <stdint.h>\n#include <stdio.h>\nint32_t spam(int32_t x) { for (;;) putchar('a'); return x; }\n")
    c_record.record_c(str(src), tmp_path / "rec", count=0, inputs=[{"fn": "spam", "args": [1]}], timeout=1.0)
    case = read_recording(tmp_path / "rec").cases[0]
    assert case.timeout and case.stdout == ""


def test_a_bound_is_not_a_length_but_a_name_that_merely_starts_like_one_is():
    for name in ("n", "len", "cnt", "buflen", "size", "caption_len", "capture_len", "limb_count", "nbytes", "bufsize"):
        assert c_unit.is_length_name(name), name
    for name in ("maxlen", "maxsize", "max_len", "maximum_len", "capacity", "limit", "cap", "buf_max", "seed", "flags"):
        assert not c_unit.is_length_name(name), name


def _misbehaving(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("MISBEHAVE", mode)
    unit = c_unit.read_unit(C / "misbehaves.c")
    library = c_unit.compile_library(C / "misbehaves.c", tmp_path / "libmisbehaves.so")
    return library, unit.describe()


def test_a_worker_that_never_answers_is_an_error_and_is_killed(tmp_path, monkeypatch):
    library, description = _misbehaving(tmp_path, monkeypatch, "hang")
    monkeypatch.setattr(c_record, "ANSWER_GRACE", 1.0)
    with c_record.CLibrary(library, description) as lib:
        with pytest.raises(c_record.CRecordFailed, match="did not answer a call to twice"):
            lib.call("twice", [3], 1.0)
        assert lib.proc.wait(timeout=10) is not None  # killed, not left behind


def test_an_answer_the_worker_does_not_write_is_an_error_never_a_value(tmp_path, monkeypatch):
    library, description = _misbehaving(tmp_path, monkeypatch, "garbage")
    with c_record.CLibrary(library, description) as lib:
        with pytest.raises(c_record.CRecordFailed, match="wrote an answer it does not write"):
            lib.call("twice", [3], 1.0)


def test_the_library_behaves_without_the_variable(tmp_path, monkeypatch):
    library, description = _misbehaving(tmp_path, monkeypatch, "")
    with c_record.CLibrary(library, description) as lib:
        assert lib.call("twice", [3], 1.0)["ok"] == 6


def test_isolation_that_cannot_be_applied_refuses_to_load(tmp_path, monkeypatch):
    library, description = _misbehaving(tmp_path, monkeypatch, "")
    # The worker already runs a thread when it starts (a sitecustomize starts one): Landlock
    # would restrict only the calling thread, so the worker refuses rather than half-isolate.
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text("import threading, time\nthreading.Thread(target=time.sleep, args=(60,), daemon=True).start()\n")
    monkeypatch.setenv("PYTHONPATH", str(site))
    description["isolate"] = {"denied": [], "writable": [str(tmp_path)]}
    with pytest.raises(c_record.CRecordFailed, match="cannot isolate the library: its process already runs other threads"):
        c_record.CLibrary(library, description)


def test_bytes_that_are_not_utf8_leave_the_call_out_with_a_reason(tmp_path):
    src = tmp_path / "bad.c"
    src.write_text('#include <stdio.h>\nint shout(int x) { if (x > 0) printf("\\xff%d\\n", x); else printf("%d\\n", x); return x; }\n'
                   'int quiet(int x) { printf("\\xfe\\n"); return x; }\nint fine(int x) { return x; }\n')
    report = c_record.record_c(str(src), tmp_path / "rec", count=10)
    assert any(w.startswith("shout:") and "not UTF-8" in w for w in report.warnings)
    assert "not UTF-8" in report.skipped["quiet"]  # every call: the function is not recorded
    cases = read_recording(tmp_path / "rec").cases
    assert {c.fn for c in cases} == {"shout", "fine"} and all(c.args[0] <= 0 for c in cases if c.fn == "shout")
    with pytest.raises(c_record.CRecordFailed, match="--inputs: shout\\(5\\) printed bytes that are not UTF-8"):
        c_record.record_c(str(src), tmp_path / "rec2", functions=["shout"], count=0, inputs=[{"fn": "shout", "args": [5]}])


@pytest.mark.skipif(not Path("/proc/self/limits").exists(), reason="reads /proc/<pid>/limits")
def test_the_worker_leaves_no_core_dump_for_a_crash(tmp_path):
    # Crashes are outcomes, often planted: none goes to the system's crash handler.
    library = c_unit.compile_library(C / "checks.c", tmp_path / "libchecks.so")
    with c_record.CLibrary(library, c_unit.read_unit(C / "checks.c").describe()) as lib:
        limits = Path(f"/proc/{lib.proc.pid}/limits").read_text()
        assert re.search(r"^Max core file size\s+0\s", limits, re.M), limits


@pytest.mark.skipif(sys.platform != "linux", reason="prctl(PR_GET_DUMPABLE) is Linux's")
def test_no_core_dumps_makes_the_process_not_dumpable():
    import subprocess

    code = ("import ctypes, resource\nfrom mojo_anything import isolate\nisolate.no_core_dumps()\n"
            "print(resource.getrlimit(resource.RLIMIT_CORE)[0], ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))\n")
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert run.stdout.split() == ["0", "0"], run.stderr
