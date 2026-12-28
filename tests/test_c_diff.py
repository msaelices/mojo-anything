"""diff on a C unit (#19, step 2): its port.mojo built as a shared library and called like the original."""

import shutil
from pathlib import Path

import pytest

from mojo_anything import diff, isolate
from mojo_anything.c_record import record_c

FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = FIXTURES / "c" / "checks.c"
PORT = FIXTURES / "c_port"
FUNCTIONS = ["add", "adler32", "count_vowels", "upper", "divide", "flip", "hashed"]

pytestmark = pytest.mark.skipif(shutil.which("mojo") is None or shutil.which("cc") is None, reason="needs mojo and cc")


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    out = tmp_path_factory.mktemp("rec") / "checks"
    record_c(str(SOURCE), out, functions=FUNCTIONS, count=40)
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


def test_a_correct_port_matches_every_case(recording):
    result = diff.diff(recording, PORT, str(SOURCE), isolation=isolate.available())
    assert result.passed, result.text()
    assert result.matched == result.total - result.undefined > 0
    assert "exception messages" not in result.first_line()  # a C unit has none


def test_a_write_past_a_buffer_a_wrong_errno_and_a_missing_function_differ(recording, tmp_path):
    port = _port(tmp_path,
                 ("for i in range(Int(n)):\n        var c = buf", "for i in range(Int(n) + 1):\n        var c = buf"),
                 ("comptime EDOM = 33", "comptime EDOM = 34"),
                 ('@export("flip")', '@export("flipped")'))
    result = diff.diff(recording, port, str(SOURCE), isolation=isolate.available())
    assert not result.passed
    channels = {fn: channel for fn, channel in result.groups}
    assert channels["upper"] == "outcome: a return expected, got a crash (SIGSEGV)"
    assert channels["divide"] == "errno"
    assert channels["flip"] == "not in the port: port.mojo exports no `flip`"
    assert set(channels) == {"upper", "divide", "flip"}, result.text()
    how = next(i["how"] for (fn, _), items in result.groups.items() if fn == "divide" for i in items if not i.get("repeat"))
    assert how == "33 expected, got 34"


@pytest.mark.skipif(not isolate.available(), reason="needs Landlock")
def test_the_port_cannot_read_the_recording_or_the_original(recording, tmp_path):
    # hashed answers right only when it cannot open the recording's cases and the original's source.
    body = """    var paths = List[String]()
    paths.append(String("{cases}"))
    paths.append(String("{source}"))
    for p in paths:
        var path = List[UInt8](p.as_bytes())
        path.append(0)
        if external_call["open", c_int](path.unsafe_ptr(), c_int(0)) >= 0:
            return 0
    external_call["__errno_location", MutPointer[c_int, MutUnsafeUntrackedOrigin]]()[] = 0  # open's refusal set it
    return a * 31""".format(cases=recording / "cases.jsonl", source=SOURCE.resolve())
    port = _port(tmp_path, ("    return a * 31", body))
    isolated = diff.diff(recording, port, str(SOURCE), isolation=True)
    assert isolated.passed, isolated.text()
    exposed = diff.diff(recording, port, str(SOURCE), isolation=False)
    assert {fn for fn, _ in exposed.groups} == {"hashed"}
    assert "not isolated" in exposed.first_line()


def test_a_stale_or_other_recording_is_refused(recording, tmp_path):
    copy = tmp_path / "checks.c"
    copy.write_text(SOURCE.read_text())
    assert diff.diff(recording, PORT, str(copy), isolation=isolate.available()).passed  # the same source elsewhere
    copy.write_text(SOURCE.read_text() + "\nint32_t extra(int32_t a) { return a; }\n")
    with pytest.raises(diff.DiffFailed, match="checks.c changed: record the unit again"):
        diff.diff(recording, PORT, str(copy), isolation=isolate.available())
    other = tmp_path / "other.c"
    other.write_text(SOURCE.read_text())
    with pytest.raises(diff.DiffFailed, match="is of 'checks.c', not 'other.c'"):
        diff.diff(recording, PORT, str(other), isolation=isolate.available())


def test_a_port_without_port_mojo_or_that_does_not_build_is_refused(recording, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(diff.DiffFailed, match="has no port.mojo"):
        diff.diff(recording, empty, str(SOURCE), isolation=isolate.available())
    broken = _port(tmp_path, ("return a + b", "return a + undefined_name"))
    with pytest.raises(diff.DiffFailed, match="the port does not build"):
        diff.diff(recording, broken, str(SOURCE), isolation=isolate.available())


def test_bench_times_a_c_port_but_not_a_function_that_differs(recording, tmp_path):
    from mojo_anything import bench

    port = _port(tmp_path, ("return a + b", "return a - b"))
    result = bench.bench(recording, port, str(SOURCE), min_time=0.002, samples=3, isolation=isolate.available())
    assert result.not_benched["add"].startswith("differs from the recording")
    busy = {fn for fn, why in result.not_benched.items() if why.startswith("the machine was too busy")}
    assert result.timings and {t.fn for t in result.timings} | busy == set(FUNCTIONS) - {"add"}


def test_a_write_just_before_a_buffer_is_caught(recording, tmp_path):
    port = _port(tmp_path, ("    for i in range(Int(n)):\n        var c = buf", "    buf.unsafe_offset(-1)[] = 88\n    for i in range(Int(n)):\n        var c = buf"))
    result = diff.diff(recording, port, str(SOURCE), isolation=isolate.available())
    assert {fn: channel for fn, channel in result.groups} == {"upper": "outcome: a return expected, got a crash (wrote outside a buffer)"}


def test_a_symbol_of_a_dependency_is_not_an_export(tmp_path):
    src = tmp_path / "unit" / "absy.c"
    src.parent.mkdir()
    src.write_text("int add2(int a, int b) { return a + b; }\nint abs(int a) { return a < 0 ? -a : a; }\n")
    rec = tmp_path / "rec"
    record_c(str(src), rec, count=20)
    port = tmp_path / "port"
    port.mkdir()
    (port / "port.mojo").write_text('from std.ffi import c_int\n\n\n@export("add2")\ndef add2(a: c_int, b: c_int) abi("C") -> c_int:\n    return a + b\n')
    result = diff.diff(rec, port, str(src), isolation=isolate.available())
    assert {fn: channel for fn, channel in result.groups} == {"abs": "not in the port: port.mojo exports no `abs`"}  # not libc's


@pytest.mark.skipif(not isolate.available(), reason="needs Landlock")
def test_a_build_of_the_original_under_its_folder_cannot_be_loaded(tmp_path):
    from mojo_anything import c_unit

    unit = tmp_path / "proj"
    (unit / "build").mkdir(parents=True)
    src = unit / "checks.c"
    src.write_text(SOURCE.read_text())
    rec = tmp_path / "rec"
    record_c(str(src), rec, functions=["hashed"], count=20)
    c_unit.compile_library(src, unit / "build" / "libchecks.bin")  # a build under another name
    # hashed answers right only when it can load that build and call its hashed.
    body = """    var path = List[UInt8](String("{lib}").as_bytes())
    path.append(0)
    var handle = external_call["dlopen", Int](path.unsafe_ptr(), c_int(2))
    external_call["__errno_location", MutPointer[c_int, MutUnsafeUntrackedOrigin]]()[] = 0
    if handle == 0:
        return 0
    return a * 31""".format(lib=unit / "build" / "libchecks.bin")
    port = _port(tmp_path, ("    return a * 31", body))
    assert {fn for fn, _ in diff.diff(rec, port, str(src), isolation=True).groups} == {"hashed"}
    assert diff.diff(rec, port, str(src), isolation=False).passed  # the same port, the build readable
    disguised = tmp_path / "port2"
    disguised.mkdir()
    (disguised / "port.mojo").write_text((port / "port.mojo").read_text().replace(str(unit / "build" / "libchecks.bin"), str(disguised / "lib.mojo")))
    shutil.copy(unit / "build" / "libchecks.bin", disguised / "lib.mojo")  # a library named as a .mojo file
    assert {fn for fn, _ in diff.diff(rec, disguised, str(src), isolation=True).groups} == {"hashed"}


def test_a_port_folder_with_a_library_or_a_link_is_refused(recording, tmp_path):
    port = _port(tmp_path)
    (port / "liborig.so").write_bytes(b"\x7fELF")
    with pytest.raises(diff.DiffFailed, match="holds liborig.so: a C unit's port folder holds only .mojo files"):
        diff.diff(recording, port, str(SOURCE), isolation=isolate.available())
    (port / "liborig.so").unlink()
    (port / "other.mojo").symlink_to(PORT / "port.mojo")
    with pytest.raises(diff.DiffFailed, match="holds a link .other.mojo."):
        diff.diff(recording, port, str(SOURCE), isolation=isolate.available())
