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


def test_a_c_port_is_timed_against_the_original_in_one_program(recording):
    result = bench.bench(recording, PORT, str(SHAPES), min_time=0.005, samples=3, isolation=isolate.available())
    assert sorted(t.fn for t in result.timings) == ["area", "count_set", "mix", "name_of", "split", "vadd"]
    assert "sum_all" not in result.not_benched  # never recorded: v1 refuses it
    for t in result.timings:
        assert t.original_ns > 0 and t.port_ns > 0 and t.speedup > 0 and len(t.original_samples) >= 3
    assert "both libraries in one C program" in result.first_line() and "cc" in result.first_line()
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


def test_the_harness_passes_every_v1_type_at_its_edges(tmp_path):
    """Both sides the original here: the program builds and runs on scalars at their limits,
    floats from their bits (nan, -0.0, inf), strings, const and mutable buffers, out-cells and
    structs, and times them."""
    unit = c_unit.read_unit(CHECKS)
    cases = {
        "add": [[-(2**31), 2**31 - 1], [0, -1]],
        "half": [[math.nan], [-0.0], [math.inf], [5e-324]],
        "hashed": [[2**32 - 1]],
        "count_vowels": [[b"banana"], [b""], [bytes(range(1, 256))]],
        "adler32": [[b""], [bytes(range(256)) * 3]],
        "upper": [[bytearray(b"abc\xff")], [bytearray()]],
        "divide": [[7, 2, -5], [1, 0, 0]],
        "flip": [[{"x": -(2**31), "y": 2**31 - 1}]],
    }
    library = c_unit.compile_library(CHECKS, tmp_path / "libchecks.so")
    source = tmp_path / "harness.c"
    source.write_text(c_bench.harness_source({n: unit.functions[n] for n in cases}, cases))
    program = tmp_path / "harness"
    subprocess.run(["cc", "-O2", "-std=gnu11", "-Wall", "-Werror", "-Wno-unused-function", f"-DMAX_LOOPS={1 << 20}L", str(source),
                    "-o", str(program), "-ldl", "-lm"], check=True)
    h = c_bench.Harness(tmp_path, library, library, program, None, isolate.no_core_files)
    for fn in cases:
        first = c_bench.calibrate(h, fn, 0.001)
        got = c_bench.pair(h, fn, first["passes"], 1)
        assert all(ns > 0 for ns in got["ns"]) and got["threads"] == 1, fn


def test_the_harness_refuses_an_answer_it_cannot_read(tmp_path):
    program = tmp_path / "fake"
    program.write_text("#!/bin/sh\necho '{\"ns\": [1, -1], \"queued\": [0, 0], \"pinned\": true, \"threads\": 1}'\n")
    program.chmod(0o755)
    h = c_bench.Harness(tmp_path, tmp_path, tmp_path, program, None, None)
    with pytest.raises(c_bench.CBenchFailed, match="a sample bench cannot read"):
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


def test_bench_s_cli_takes_a_c_unit(recording, tmp_path, capsys):
    out = tmp_path / "bench.json"
    args = [str(recording), str(PORT), "--target", str(SHAPES), "--min-time", "0.005", "--out", str(out)]
    if not isolate.available():
        args.append("--no-isolation")
    assert bench.main(args) == 0
    assert "6 functions timed" in capsys.readouterr().out
    assert {f["fn"] for f in json.loads(out.read_text())["functions"]} == {"area", "count_set", "mix", "name_of", "split", "vadd"}
