"""`bench` on a C unit (#21): both libraries in one C program, each call through a function pointer."""

import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mojo_anything import bench, c_bench, c_record, c_unit, isolate

FIXTURES = Path(__file__).parent / "fixtures"
SHAPES = FIXTURES / "c" / "exports" / "shapes.c"
PORT = FIXTURES / "c_exports_port"
CHECKS = FIXTURES / "c" / "checks.c"

pytestmark = pytest.mark.skipif(sys.platform != "linux" or shutil.which("cc") is None or shutil.which("mojo") is None,
                                reason="needs Linux, a C compiler and mojo")


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    out = tmp_path_factory.mktemp("rec") / "rec"
    c_record.record_c(str(SHAPES), out, count=20)
    return out


BUSY = "the machine was too busy"


def timed(result) -> set[str]:
    """The functions timed, and those left out only because the machine was busy (a shared CI
    runner): bench refusing to time then is bench working."""
    return {t.fn for t in result.timings} | {fn for fn, why in result.not_benched.items() if why.startswith(BUSY)}


def test_a_c_port_is_timed_against_the_original_in_one_program(recording):
    result = bench.bench(recording, PORT, str(SHAPES), min_time=0.005, samples=3, isolation=isolate.available())
    assert timed(result) == {"area", "count_set", "mix", "name_of", "split", "vadd"} and result.timings
    assert "sum_all" not in result.not_benched  # never recorded: v1 refuses it
    for t in result.timings:
        assert t.original_ns > 0 and t.port_ns > 0 and t.speedup > 0 and len(t.original_samples) >= 3
    assert "both libraries in one C program" in result.first_line() and " ".join([*c_unit.compiler(), *c_unit.cflags()]) in result.first_line()
    data = result.to_json()
    assert len(data["run"]["extension_sha256"]) == 64 and data["run"]["cases_sha256"]


def test_a_function_that_differs_is_not_timed(recording, tmp_path):
    port = tmp_path / "port"
    shutil.copytree(PORT, port)
    text = (port / "port.mojo").read_text()
    assert "return a * 31 + UInt32(" in text
    (port / "port.mojo").write_text(text.replace("return a * 31 + UInt32(", "return a * 37 + UInt32("))
    result = bench.bench(recording, port, str(SHAPES), min_time=0.005, samples=3, isolation=isolate.available())
    assert result.not_benched["mix"].startswith("differs from the recording") and "mix" not in {t.fn for t in result.timings}


EDGES = {
    "add": [[-(2**31), 2**31 - 1], [0, -1]],
    "half": [[math.nan], [-0.0], [math.inf], [5e-324]],
    "hashed": [[2**32 - 1]],
    "count_vowels": [[b"banana"], [b""], [bytes(range(1, 256))]],
    "adler32": [[b""], [bytes(range(256)) * 3]],
    "upper": [[bytearray(b"abc\xff")], [bytearray()], [bytearray(b"a" * 300)]],
    "divide": [[7, 2, -5], [1, 0, 0]],
    "flip": [[{"x": -(2**31), "y": 2**31 - 1}]],
}


def _harness(tmp_path, original, port, cases, *, isolated=False):
    unit = c_unit.read_unit(CHECKS)
    source = tmp_path / "harness.c"
    source.write_text(c_bench.harness_source({n: unit.functions[n] for n in cases}, cases, char_signed=unit.char_signed))
    program = tmp_path / "harness"
    subprocess.run(["cc", "-O2", "-std=c11", "-Wall", "-Werror", "-Wno-unused-function", f"-DMAX_PASSES={c_bench.MAX_PASSES}L",
                    *(["-DISOLATED"] if isolated else []), str(source), "-o", str(program), "-ldl", "-lm"], check=True)
    return unit, c_bench.Harness(tmp_path, original, port, program, None, isolate.no_core_files, {n: len(c) for n, c in cases.items()})


def _recorded(library, fn, cases):
    """The cases as a recording holds them: the original called through ctypes."""
    import ctypes
    from types import SimpleNamespace

    lib = ctypes.CDLL(str(library), use_errno=True)
    out = []
    for args in cases:
        ok, after = c_unit.call(lib, fn, [bytearray(a) if type(a) is bytearray else a for a in args], {})
        out.append(SimpleNamespace(ok=ok, args_after=after))
    return out


def test_the_harness_passes_every_v1_type_at_its_edges_as_recorded(tmp_path):
    """Both sides the original here: on scalars at their limits, floats from their bits (nan,
    -0.0, inf), strings, const and mutable buffers of several lengths, out-cells and structs,
    each side returns and changes what the original does through ctypes; then it is timed."""
    library = c_unit.compile_library(CHECKS, tmp_path / "libchecks.so")
    unit, h = _harness(tmp_path, library, library, EDGES)
    assert "{98, 97, 110, 97, 110, 97, 0}" in (tmp_path / "harness.c").read_text()  # "banana", NUL-terminated
    for name, cases in EDGES.items():
        c_bench.check(h, unit.functions[name], _recorded(library, unit.functions[name], cases))
        first = c_bench.calibrate(h, name, 0.001)
        got = c_bench.pair(h, name, first["passes"], 1)
        assert all(ns > 0 for ns in got["ns"]) and got["threads"] == 1, name


def test_a_side_that_does_not_return_what_was_recorded_stops_bench(tmp_path):
    library = c_unit.compile_library(CHECKS, tmp_path / "libchecks.so")
    wrong_source = tmp_path / "wrong.c"
    wrong_source.write_text(CHECKS.read_text().replace("return a + b;", "return a + b + (a == 0);"))
    assert wrong_source.read_text() != CHECKS.read_text()
    wrong = c_unit.compile_library(wrong_source, tmp_path / "libwrong.so")
    cases = {"add": EDGES["add"]}
    unit, h = _harness(tmp_path, library, wrong, cases)
    with pytest.raises(c_bench.CBenchFailed, match=r"add: in the timing program, the port does not return what the recording holds \(call 2"):
        c_bench.check(h, unit.functions["add"], _recorded(library, unit.functions["add"], EDGES["add"]))


def test_names_c_or_the_harness_use_are_no_trouble(tmp_path):
    unit = tmp_path / "odd.c"
    unit.write_text("#include <errno.h>\n#include <stdint.h>\n#include <stddef.h>\n"
                    "struct s { int errno_; int report; };\n"
                    "int32_t dup1(const uint8_t *x, size_t len, int32_t x_data) { return (int32_t)len + x_data + (len ? x[0] : 0); }\n"
                    "int32_t dup2(int32_t *y, int32_t y_init) { *y += y_init; return 0; }\n"
                    "int32_t lx(int32_t cases0, int32_t f, int32_t a, int32_t i, int32_t sink) { return cases0 + f + a + i + sink; }\n"
                    "int32_t st(struct s entries) { return entries.errno_ + entries.report; }\n")
    u = c_unit.read_unit(unit)
    cases = {"dup1": [[b"\x05", 2]], "dup2": [[1, 2]], "lx": [[1, 2, 3, 4, 5]], "st": [[{"errno_": 1, "report": 2}]]}
    source = tmp_path / "harness.c"
    source.write_text(c_bench.harness_source(u.functions, cases))
    subprocess.run(["cc", "-O2", "-std=gnu11", "-Wall", "-Werror", "-Wno-unused-function", "-DMAX_PASSES=1L", str(source),
                    "-o", str(tmp_path / "harness"), "-ldl", "-lm"], check=True)


def test_a_nan_of_either_sign_and_a_returned_struct_of_floats_check_as_recorded(tmp_path):
    """A recording keeps a NaN as NaN (no sign: 0/0 is -nan on x86), so check compares NaN as diff
    does; and a returned struct whose fields are floats prints field by field."""
    from mojo_anything.c_record import record_c
    from mojo_anything.cases import read_recording

    source = tmp_path / "nans.c"
    source.write_text("#include <stdint.h>\n"
                      "typedef struct { double v; float w; } pr;\n"
                      "double mk(double x) { return x / x; }\n"
                      "int32_t outn(double x, double *o) { *o = x / x; return 0; }\n"
                      "pr both(double x) { pr r = { x / x, (float)-(x / x) }; return r; }\n")
    record_c(source, tmp_path / "rec", functions=["mk", "outn", "both"], count=20)
    rec = read_recording(tmp_path / "rec")
    unit = c_unit.read_unit(source)
    cases = {n: [c for c in rec.cases if c.fn == n and c.has_ok] for n in ("mk", "outn", "both")}
    assert all(cases.values())
    library = c_unit.compile_library(source, tmp_path / "libnans.so")
    harness = tmp_path / "harness.c"
    harness.write_text(c_bench.harness_source(unit.functions, {n: [list(c.args) for c in cs] for n, cs in cases.items()}))
    subprocess.run(["cc", "-O2", "-std=c11", "-Wall", "-Werror", "-Wno-unused-function", "-DMAX_PASSES=1L", str(harness),
                    "-o", str(tmp_path / "harness"), "-ldl", "-lm"], check=True)
    h = c_bench.Harness(tmp_path, library, library, tmp_path / "harness", None, isolate.no_core_files)
    for name, cs in cases.items():
        c_bench.check(h, unit.functions[name], cs)


def test_the_harness_refuses_an_answer_it_cannot_read_or_a_time_it_cannot_have_taken(tmp_path):
    program = tmp_path / "fake"
    program.write_text("#!/bin/sh\necho '{\"ns\": [1, -1], \"queued\": [0, 0], \"pinned\": true, \"threads\": 1}'\n")
    program.chmod(0o755)
    h = c_bench.Harness(tmp_path, tmp_path, tmp_path, program, None, None, {"f": 10})
    with pytest.raises(c_bench.CBenchFailed, match="a sample bench cannot read"):
        c_bench.pair(h, "f", [1, 1], 0)
    program.write_text("#!/bin/sh\necho '{\"ns\": [1000000000, 1], \"queued\": [0, 0], \"pinned\": true, \"threads\": 1}'\n")
    with pytest.raises(c_bench.CBenchFailed, match="claim"):
        c_bench.pair(h, "f", [1, 1], 0)
    h.program = tmp_path / "missing"
    with pytest.raises(c_bench.CBenchFailed, match="cannot be started"):
        c_bench.pair(h, "f", [1, 1], 0)


@pytest.mark.skipif(not isolate.available(), reason="needs Landlock")
def test_isolated_the_harness_runs_itself_and_nothing_else(tmp_path):
    true = shutil.which("true")
    sh = shutil.which("sh")
    allowed = (true, isolate.interpreter(true))
    assert allowed[1] and Path(allowed[1]).exists()

    def preexec():
        isolate.restrict([], [str(tmp_path)], tuple(a for a in allowed if a))

    assert subprocess.run([true], preexec_fn=preexec).returncode == 0
    with pytest.raises(PermissionError):
        subprocess.run([sh, "-c", "true"], preexec_fn=preexec)


@pytest.mark.skipif(not isolate.available(), reason="needs Landlock")
def test_isolated_a_library_cannot_start_a_program_through_the_loader(tmp_path):
    """The port's library, loaded by the harness, tries the loader with a shell as its program:
    the harness's own Landlock layer refuses it before any library is open."""
    library = c_unit.compile_library(CHECKS, tmp_path / "libchecks.so")
    loader = isolate.interpreter(shutil.which("true"))
    marker = tmp_path / "ran"
    report = tmp_path / "errno"
    evil = tmp_path / "evil.c"
    evil.write_text(CHECKS.read_text() + f"""
#include <unistd.h>
#include <stdio.h>
#include <errno.h>
#include <sys/wait.h>
__attribute__((constructor)) static void start(void) {{
    char *argv[] = {{"{loader}", "{shutil.which('sh')}", "-c", "touch {marker}", 0}};
    pid_t pid = fork();
    if (pid == 0) {{ execv(argv[0], argv); FILE *f = fopen("{report}", "w"); if (f) {{ fprintf(f, "%d", errno); fclose(f); }} _exit(1); }}
    int status; waitpid(pid, &status, 0);
}}
""")
    port = c_unit.compile_library(evil, tmp_path / "libevil.so")
    cases = {"add": EDGES["add"]}
    unit, h = _harness(tmp_path, library, port, cases, isolated=True)
    h.preexec = lambda: (isolate.no_core_files(), isolate.restrict([], [str(tmp_path)], (str(h.program), loader)))
    c_bench.check(h, unit.functions["add"], _recorded(library, unit.functions["add"], EDGES["add"]))
    assert not marker.exists() and report.read_text() == "13"  # EACCES


def test_bench_s_cli_takes_a_c_unit(recording, tmp_path, capsys):
    out = tmp_path / "bench.json"
    args = [str(recording), str(PORT), "--target", str(SHAPES), "--min-time", "0.005", "--out", str(out)]
    if not isolate.available():
        args.append("--no-isolation")
    assert bench.main(args) == 0
    data = json.loads(out.read_text())
    timed_fns = {f["fn"] for f in data["functions"]}
    busy = {fn for fn, why in data["not_benched"].items() if why.startswith(BUSY)}
    assert timed_fns and timed_fns | busy == {"area", "count_set", "mix", "name_of", "split", "vadd"}
    assert f"{len(timed_fns)} functions timed" in capsys.readouterr().out
