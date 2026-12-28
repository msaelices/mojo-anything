"""`bridge` for a C unit (#18): stubs typed from the original's declarations, and the library and
header a C host links in place of the original's."""

import resource
import shutil
import subprocess
from pathlib import Path

import pytest

from mojo_anything import bridge, c_bridge, c_unit
from mojo_anything.cases import read_recording

FIXTURES = Path(__file__).parent / "fixtures"
SHAPES = FIXTURES / "c" / "exports" / "shapes.c"
PORT = FIXTURES / "c_exports_port"
HOST = FIXTURES / "c_host" / "host.c"
CC = shutil.which("cc")

pytestmark = pytest.mark.skipif(CC is None or shutil.which("mojo") is None, reason="needs a C compiler and mojo")


def _no_core():  # a stub aborts on purpose: no core file for it
    resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))


def _host(include: Path, lib_dir: Path, out: Path) -> subprocess.CompletedProcess:
    subprocess.run([CC, "-std=c11", "-Wall", "-Werror", str(HOST), "-I", str(include), "-L", str(lib_dir), "-lshapes", f"-Wl,-rpath,{lib_dir}",
                    "-o", str(out)], check=True, capture_output=True, text=True)
    return subprocess.run([str(out)], capture_output=True, text=True, timeout=60, preexec_fn=_no_core)


def test_new_writes_a_stub_per_function_typed_from_the_declarations(tmp_path):
    result = c_bridge.new(str(SHAPES), tmp_path / "port")
    assert result["functions"] == ["mix", "vadd", "area", "name_of", "count_set", "split"] and not result["kept_port"]
    assert "sum_all" in result["skipped"] and "signature" in result["skipped"]["sum_all"]
    text = (tmp_path / "port" / "port.mojo").read_text()
    assert 'def mix(a: UInt32, ref_: UInt8) abi("C") -> UInt32:' in text  # a typedef'd scalar; a Mojo keyword renamed
    assert "def split(x: Int32, out_: MutPointer[Int32, MutUnsafeUntrackedOrigin])" in text
    assert "-> Optional[ImmPointer[c_char, ImmUnsafeUntrackedOrigin]]" in text  # a string result may be NULL
    assert "data: ImmPointer[UInt8, ImmUnsafeUntrackedOrigin], len: c_size_t" in text  # a const void buffer
    assert "struct vec(TrivialRegisterPassable):\n    var x: Int32\n    var y: Int32" in text
    assert 'abort("NotImplementedError: area is not ported yet")' in text  # gate's stub mark
    (tmp_path / "port" / "port.mojo").write_text("# mine\n")
    assert c_bridge.new(str(SHAPES), tmp_path / "port")["kept_port"] and (tmp_path / "port" / "port.mojo").read_text() == "# mine\n"


def test_new_takes_fn_and_refuses_a_function_it_cannot_bridge(tmp_path):
    assert c_bridge.new(str(SHAPES), tmp_path / "a", functions=["area"])["functions"] == ["area"]
    with pytest.raises(c_bridge.CBridgeFailed, match="sum_all: .*pointer v1 cannot check"):
        c_bridge.new(str(SHAPES), tmp_path / "b", functions=["area", "sum_all"])
    with pytest.raises(c_bridge.CBridgeFailed, match="static: not exported"):
        c_bridge.new(str(SHAPES), tmp_path / "c", functions=["twice"])
    assert not (tmp_path / "b").exists() and not (tmp_path / "c").exists()


def test_new_refuses_a_unit_analyze_blocks(tmp_path):
    with pytest.raises(c_bridge.CBridgeFailed, match="not portable today"):
        c_bridge.new(str(FIXTURES / "c" / "feasibility" / "macro_api.c"), tmp_path / "port")


def test_the_stubs_build_and_a_host_calling_one_learns_it_is_not_ported(tmp_path):
    c_bridge.new(str(SHAPES), tmp_path / "port")
    info = c_bridge.build(tmp_path / "port", str(SHAPES), tmp_path / "out")
    assert info["functions"] == ["area", "count_set", "mix", "name_of", "split", "vadd"] and info["not_ported"] == []
    run = _host(tmp_path / "out", tmp_path / "out", tmp_path / "host")
    assert run.returncode != 0 and "is not ported yet" in run.stdout + run.stderr


def test_a_c_host_built_against_the_port_prints_what_it_prints_against_the_original(tmp_path):
    info = c_bridge.build(PORT, str(SHAPES), tmp_path / "out")
    assert info["library"] == tmp_path / "out" / c_bridge.library_name("shapes") and info["warnings"] == []
    header = (tmp_path / "out" / "shapes.h").read_text()
    assert "struct vec {\n    int32_t x;\n    int32_t y;\n};\ntypedef struct vec vec;" in header  # the tag kept: `struct vec` works
    assert "struct box {\n    double w;\n    double h;\n};" in header and "sum_all" not in header
    assert "uint32_t mix(uint32_t a, uint8_t ref);" in header and "const char *name_of(int code);" in header
    original = tmp_path / "original"
    original.mkdir()
    c_unit.compile_library(SHAPES, original / c_bridge.library_name("shapes"))
    want = _host(SHAPES.parent, original, tmp_path / "host_c")
    got = _host(tmp_path / "out", tmp_path / "out", tmp_path / "host_mojo")
    assert want.returncode == 0 and want.stdout == "mix=417 vadd=31,42 area=10.00 name=zero,(null) count=3 split=1,0,42\n"
    assert got.returncode == 0 and got.stdout == want.stdout


def test_the_port_diffs_clean_against_a_recording_of_the_original(tmp_path):
    from mojo_anything import c_record, diff, isolate

    c_record.record_c(str(SHAPES), tmp_path / "rec", count=20)
    assert {c.fn for c in read_recording(tmp_path / "rec").cases} >= {"mix", "vadd", "area", "name_of", "count_set", "split"}
    result = diff.diff(tmp_path / "rec", PORT, str(SHAPES), isolation=isolate.available())
    assert result.passed and result.matched == result.total > 0


def test_a_prototype_that_differs_from_the_original_s_is_refused(tmp_path):
    unit = c_unit.read_unit(SHAPES)
    text, protos = c_bridge.header(SHAPES.name, unit.functions)
    c_bridge.check_header(SHAPES, text, protos, unit.functions)
    with pytest.raises(c_bridge.CBridgeFailed, match="prototypes differ from shapes.c's declarations"):
        c_bridge.check_header(SHAPES, text, protos.replace("double area(struct box b);", "float area(struct box b);"), unit.functions)
    with pytest.raises(c_bridge.CBridgeFailed, match="does not compile on its own"):
        c_bridge.check_header(SHAPES, text.replace("#include <stdint.h>\n", ""), protos, unit.functions)


def test_build_refuses_what_it_cannot_build(tmp_path):
    with pytest.raises(c_bridge.CBridgeFailed, match="inside the port folder"):
        c_bridge.build(PORT, str(SHAPES), PORT / "out")
    with pytest.raises(c_bridge.CBridgeFailed, match="not a C source file"):
        c_bridge.build(PORT, str(SHAPES.with_suffix(".h")), tmp_path / "out")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "port.mojo").write_text('@export("nothing_here")\ndef nothing_here() abi("C") -> Int32:\n    return 0\n')
    with pytest.raises(c_bridge.CBridgeFailed, match="exports none of shapes.c's functions"):
        c_bridge.build(tmp_path / "other", str(SHAPES), tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_the_cli_routes_a_c_unit_and_refuses_what_has_no_c_meaning(tmp_path, capsys):
    out = tmp_path / "port"
    assert bridge.main(["new", str(SHAPES), "--out", str(out), "--fn", "area"]) == 0
    assert "Bridged 1 functions" in capsys.readouterr().out
    assert bridge.main(["build", str(out), "--target", str(SHAPES)]) == 1
    assert "--into DIR" in capsys.readouterr().err
    for command in (["refresh", str(out)], ["check", str(out)], ["build", str(out)]):
        assert bridge.main(command) == 1
        assert "a C unit's port has no bindings" in capsys.readouterr().err
    assert bridge.main(["new", str(SHAPES.with_suffix(".h")), "--out", str(tmp_path / "h")]) == 1
    assert "is a C header" in capsys.readouterr().err
    assert bridge.main(["build", str(out), "--target", str(SHAPES), "--into", str(tmp_path / "lib")]) == 0
    printed = capsys.readouterr().out
    assert "Built " in printed and "not exported by the port yet: count_set, mix, name_of, split, vadd" in printed
    assert (tmp_path / "lib" / "shapes.h").read_text().count(";\n") >= 1 and "double area(struct box b);" in (tmp_path / "lib" / "shapes.h").read_text()


NAMES = FIXTURES / "c" / "exports" / "names.c"


def test_one_struct_under_several_spellings_is_one_struct_and_mojo_keywords_are_renamed(tmp_path):
    result = c_bridge.new(str(NAMES), tmp_path / "port")
    assert result["functions"] == ["norm1", "shift", "match", "rewrap", "scale"]
    assert result["skipped"]["main"] == "the program's entry point: a library exports no main"
    text = (tmp_path / "port" / "port.mojo").read_text()
    assert text.count("struct point(TrivialRegisterPassable)") == 1 and "struct point_t(" not in text and "struct B(" not in text
    assert "def shift(p: point, by: Int32) abi(\"C\") -> point:" in text  # point_t is the same struct
    assert '@export("match")\ndef match_(t: tok, class_: c_int)' in text  # exported under the C name
    assert "    var class_: c_int\n    var in_: c_int\n    var in__: c_int\n" in text  # `in_` taken by the renamed `in`
    assert "def rewrap(a: A) abi(\"C\") -> A:" in text
    assert "def scale(point_: point, k: Int32, abort_: c_int) abi(\"C\") -> point:" in text
    info = c_bridge.build(tmp_path / "port", str(NAMES), tmp_path / "out")  # the stubs compile
    assert info["not_ported"] == [] and "main" not in info["functions"]
    header = (tmp_path / "out" / "names.h").read_text()
    assert header.count("struct point {") == 1 and "typedef struct point point_t;" in header
    assert "struct tok {\n    int class;\n    int in;\n    int in_;\n};\ntypedef struct tok tok;" in header
    assert "typedef struct {\n    int32_t v;\n} A;\ntypedef A B;" in header and "B rewrap(A a);" in header
    host = tmp_path / "host.c"  # an A passed where the original takes a B: the same type here too
    host.write_text('#include "names.h"\nint use(void) { A a = { 1 }; B b = rewrap(a); point_t p = { 1, 2 };'
                    " struct point q = shift(p, 1); return b.v + norm1(q); }\n")
    for std in ("-std=c99", "-std=c11"):
        subprocess.run([CC, std, "-Wall", "-Werror", "-fsyntax-only", "-I", str(tmp_path / "out"), str(host)], check=True)


def test_a_function_named_as_a_name_port_mojo_uses_is_renamed():
    fn = c_unit.Function("abort", [{"name": "_", "kind": "scalar", "type": "int"}], {"kind": "void"})
    text = c_bridge.port_template("x.c", {"abort": fn})
    assert '@export("abort")\ndef abort_(__: c_int) abi("C"):' in text and "from std.os import abort\n" in text


def test_build_never_replaces_the_original_s_header(tmp_path):
    unit = tmp_path / "unit"
    shutil.copytree(SHAPES.parent, unit)
    original = (unit / "shapes.h").read_text()
    with pytest.raises(c_bridge.CBridgeFailed, match="the unit's own folder"):
        c_bridge.build(PORT, str(unit / "shapes.c"), unit)
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "shapes.h").write_text("/* mine */\n")
    with pytest.raises(c_bridge.CBridgeFailed, match="is not a header bridge generated"):
        c_bridge.build(PORT, str(unit / "shapes.c"), tmp_path / "lib")
    assert (unit / "shapes.h").read_text() == original and (tmp_path / "lib" / "shapes.h").read_text() == "/* mine */\n"
    c_bridge.build(PORT, str(unit / "shapes.c"), tmp_path / "out")
    c_bridge.build(PORT, str(unit / "shapes.c"), tmp_path / "out")  # its own header: rebuilt in place


def test_build_checks_the_header_before_writing_anything(tmp_path, monkeypatch):
    real = c_bridge.prototype
    monkeypatch.setattr(c_bridge, "prototype", lambda fn: real(fn).replace("double area", "float area"))
    with pytest.raises(c_bridge.CBridgeFailed, match="prototypes differ"):
        c_bridge.build(PORT, str(SHAPES), tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_a_unit_defining_a_feature_test_macro_is_checked_with_it_first(tmp_path, monkeypatch):
    unit = tmp_path / "gnu.c"
    unit.write_text("#define _GNU_SOURCE\n#include <string.h>\n#include <stddef.h>\n"
                    "int has(const char *s) { return memmem(s, strlen(s), \"ab\", 2) != NULL; }\n")
    monkeypatch.setenv("CFLAGS", "-O2 -std=c11")
    fns = c_unit.read_unit(unit).functions
    text, protos = c_bridge.header(unit.name, fns)
    c_bridge.check_header(unit, text, protos, fns)
