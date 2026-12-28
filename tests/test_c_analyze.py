"""analyze on a C unit (#20): each function refused at its line with why, or portable with its
risks. No fallback to C: the verdict is never "with calls"."""

from pathlib import Path

from mojo_anything import analyze

C = Path(__file__).parent / "fixtures" / "c"
FEASIBILITY = C / "feasibility" / "feasibility.c"


def _run(path, functions=None):
    matrix, _ = analyze.load_matrix()
    return analyze.analyze_unit(str(path), functions, matrix=matrix)


def _where(report, kind):
    return {(f["what"], f["line"], tuple(f["functions"])) for f in report["findings"] if f["kind"] == kind}


def test_each_function_that_cannot_be_ported_is_left_out_at_its_line():
    report = _run(FEASIBILITY)
    assert report["verdict"] == analyze.PORTABLE and report["ported"] == ["fine", "lookup", "parse", "scaled"]
    left = report["left_out"]
    assert left["log_all"].startswith("feasibility.c:12: signature:") and "varargs" in left["log_all"]
    assert left["count"].startswith("feasibility.c:14: state:") and "`counter`, a file-scope variable" in left["count"]
    assert left["calls_count"].startswith("feasibility.c:22: state:") and "through `count`" in left["calls_count"]
    assert left["tick"].startswith("feasibility.c:17: state:") and "declared static inside tick" in left["tick"]
    assert left["jumps"].startswith("feasibility.c:25: setjmp:")
    assert left["outside"].startswith("feasibility.c:30: dependency:") and "`external_helper`" in left["outside"]
    assert left["twice"].startswith("feasibility.c:40: macro:")
    risks = _where(report, "risk")
    assert ("global", 32, ("scaled",)) in risks and ("libc", 36, ("parse",)) in risks
    assert not any(f["functions"] == ["lookup"] for f in report["findings"])  # a const table is a constant


def test_a_variadic_function_named_is_refused_with_its_line(capsys):
    assert analyze.main([str(FEASIBILITY), "--fn", "log_all"]) == 1
    out = capsys.readouterr().out
    assert "not portable today" in out and "feasibility.c:12 log_all: signature: record cannot call it: takes varargs" in out


def test_a_static_helper_named_says_it_is_not_exported(tmp_path):
    src = tmp_path / "unit.c"
    src.write_text("static int helper(int x) { return x; }\nint api(int x) { return helper(x) + 1; }\n")
    report = _run(src, ["helper"])
    assert report["verdict"] == analyze.BLOCKED and "static: not exported" in report["findings"][0]["why"]
    assert _run(src)["ported"] == ["api"]


def test_a_function_like_macro_in_the_unit_s_header_blocks_the_unit():
    report = _run(C / "feasibility" / "macro_api.c")
    assert report["verdict"] == analyze.BLOCKED
    assert ("macro", 2, ()) in _where(report, "blocks") and report["findings"][0]["path"] == "macro_api.h"


def test_inline_assembly_blocks_the_unit_at_its_line(tmp_path):
    src = tmp_path / "unit.c"
    src.write_text("int f(int x) {\n    __asm__ volatile (\"\" ::: \"memory\");\n    return x;\n}\n")
    report = _run(src)
    assert report["verdict"] == analyze.BLOCKED and ("asm", 2, ()) in _where(report, "blocks")


def test_the_c_library_is_not_a_dependency_and_the_risks_are_named():
    report = _run(C / "checks.c")
    assert report["verdict"] == analyze.PORTABLE and "count_vowels" in report["ported"] and "half" in report["ported"]
    assert set(report["left_out"]) == {"bad"}
    risks = _where(report, "risk")
    assert ("%", 13, ("adler32",)) in risks and ("libc", 31, ("half",)) in risks
