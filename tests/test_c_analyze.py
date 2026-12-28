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


def test_state_is_found_however_it_is_written_and_constants_are_not_state():
    report = _run(C / "feasibility" / "state.c")
    left = report["left_out"]
    assert left["via_pointer"].startswith("state.c:15: state: writes `pc`")
    assert left["via_memset"].startswith("state.c:17: state: writes `arr`")  # handed to a call that writes it
    assert left["via_function_pointer"].startswith("state.c:19: state:")
    assert "`hidden`" in left["via_header"] and "through `bump`" in left["via_header"]  # a helper in the unit's header
    assert left["last_errno"].startswith("state.c:23: state: reads `errno` before setting it")
    assert set(report["ported"]) == {"sets_errno", "constant_tables", "spelled_on_two_lines"}


def test_a_weak_symbol_nothing_defines_is_a_dependency(tmp_path):
    src = tmp_path / "unit.c"
    src.write_text("extern int hook(int);\n#pragma weak hook\nint weak_call(int x) { return hook ? hook(x) : x; }\n")
    report = _run(src)
    assert report["verdict"] == analyze.BLOCKED and ("dependency", 3, ("weak_call",)) in _where(report, "blocks")


def test_a_macro_in_the_api_header_blocks_and_one_in_a_private_header_is_a_risk(tmp_path):
    (tmp_path / "util.h").write_text("#ifndef UTIL_H\n#define UTIL_H\n#define UNUSED(x) (void)(x)\n#if 0\n#define OLD(x) (x)\n#endif\n"
                                     "/* #define COMMENTED(x) x */\n#endif\n")
    (tmp_path / "api.h").write_text("int api(int x, int y);\n")
    src = tmp_path / "unit.c"
    src.write_text('#include "util.h"\n#include "api.h"\nint api(int x, int y) { UNUSED(y); return x; }\n')
    report = _run(src)  # util.h declares none of the unit's functions: a private helper header
    assert report["verdict"] == analyze.PORTABLE and _where(report, "risk") == {("macro", 3, ())}
    (tmp_path / "api.h").write_text("#define TWICE(x) api((x), (x))\nint api(int x, int y);\n")
    report = _run(src)
    assert report["verdict"] == analyze.BLOCKED and report["ported"] == [] and ("macro", 1, ()) in _where(report, "blocks")


def test_a_value_handed_to_a_call_is_not_a_write_and_scopes_are_followed(tmp_path):
    src = tmp_path / "unit.c"
    src.write_text("#include <string.h>\nint scale = 3;\nstatic const char *greeting = \"hi\";\nint shared;\n"
                   "static int mul(int a, int b) { return a * b; }\n"
                   "int scaled(int x) { return mul(x, scale); }\n"
                   "int glen(void) { return (int)strlen(greeting); }\n"
                   "int in_block(int x) { extern int shared; shared = x; return shared; }\n"
                   "int shadow(int x) { { int shared = 1; (void)shared; } shared = x; return x; }\n"
                   "int local_only(int x) { int shared = x; shared += 1; return shared; }\n")
    report = _run(src)
    assert set(report["ported"]) == {"scaled", "glen", "local_only"}
    assert report["left_out"]["in_block"].startswith("unit.c:8: state: writes `shared`")
    assert report["left_out"]["shadow"].startswith("unit.c:9: state: writes `shared`")


def test_a_header_outside_the_unit_s_folder_is_named_relative_to_it(tmp_path):
    (tmp_path / "shared").mkdir()
    (tmp_path / "unit").mkdir()
    (tmp_path / "shared" / "x.h").write_text("#define HELPER(x) ((x) + 1)\nint api(int x);\n")
    src = tmp_path / "unit" / "u.c"
    src.write_text('#include "../shared/x.h"\nint api(int x) { return x; }\n')
    assert _run(src)["findings"][0]["path"] == "../shared/x.h"


def test_line_directives_and_comments_do_not_mislead_it(tmp_path):
    src = tmp_path / "gen.c"
    src.write_text('/* the fast path used asm (x86) once */\n#line 10 "scanner.re"\nint scan(int x) { return x * 2; }\n'
                   '#line 3 "gen.c"\nint other(int x) { return x; }\n')
    report = _run(src)
    assert report["verdict"] == analyze.PORTABLE and report["ported"] == ["other", "scan"]
