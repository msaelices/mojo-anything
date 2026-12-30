"""diff: replay the recording against the port. The integration tests build with mojo."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import mojo_anything.diff as diff_module
from mojo_anything import bridge, record
from mojo_anything.cases import Case, read_recording
from mojo_anything.diff import DiffFailed, _accepted_by, compare, diff, first_difference, main, read_known_diffs

FIXTURES = Path(__file__).parent / "fixtures"
DIFFKIT = FIXTURES / "diffkit"
INT_BEYOND = 2**64


# ---------------------------------------------------------------------------------------------
# Comparing values and cases (no mojo)
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expected", "got", "where"),
    [
        (1, 1.0, "an int expected, got a float"),
        (True, 1, "a bool expected, got an int"),
        ({"$tuple": [1]}, [1], "a tuple expected, got a list"),
        (0.0, -0.0, "0.0 expected, got -0.0"),
        ({"$int": "18446744073709551616"}, {"$int": "18446744073709551617"}, "18446744073709551616 expected, got 18446744073709551617"),
        ({"$float": "nan"}, 1.5, "nan expected, got 1.5"),
        ("abcdef", "abcXef", "character 3"),
        ([[1, 2], [3, 4]], [[1, 2], [3, 5]], "ok[1][1]"),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}, "keys ['a', 'b'] expected"),
        ([1, 2], [1, 2, 3], "2 items expected, got 3"),
    ],
)
def test_first_difference_keeps_types_and_says_where(expected, got, where):
    found = first_difference(expected, got, "ok", None)
    assert found is not None
    assert where in " ".join(found)


def test_matching_values_have_no_difference():
    for value in (1, 1.5, -0.0, {"$float": "nan"}, {"$tuple": [1, "a"]}, {"$str": [97, 0xDC80]}, {"$int": "18446744073709551616"}, None):
        assert first_difference(value, value, "ok", None) is None


def test_float_tolerance_is_relative_and_only_for_floats():
    assert first_difference(1.0, 1.0 + 1e-12, "ok", 1e-9) is None
    assert first_difference(1.0, 1.0 + 1e-6, "ok", 1e-9) is not None
    assert first_difference(1, 2, "ok", 1.0) is not None  # ints stay exact
    assert first_difference({"$float": "inf"}, 1e308, "ok", 1.0) is not None
    assert first_difference(1.0, 1.0 + 1e-12, "ok", None) is not None


def line(**outcome):
    return {"fn": "f", "args": [], "kwargs": {}, "stdout": "", "args_after": [], "kwargs_after": {}, **outcome}


def test_a_timeout_matches_only_a_timeout():
    assert compare(line(timeout=True), {"timeout": True}, compare_messages=False, tolerance=None) is None
    assert compare(line(err={"type": "ValueError", "message": ""}), {"timeout": True}, compare_messages=False, tolerance=None) is not None
    assert compare(line(ok=1), {"crash": "SIGSEGV"}, compare_messages=False, tolerance=None) is not None


def test_a_refusal_of_the_bridge_never_matches_a_recorded_type_error():
    refused = line(err={"type": "_mojo_planted_rt.PortCannotTake", "message": "x"}, refused="PortCannotTake")
    found = compare(line(err={"type": "TypeError", "message": "x"}), refused, compare_messages=False, tolerance=None)
    assert found is not None and found[0] == "port refused (PortCannotTake)"
    error = line(err={"type": "_mojo_planted_rt.PortError", "message": "TypeError"}, refused="PortError")
    assert compare(line(err={"type": "TypeError", "message": ""}), error, compare_messages=False, tolerance=None) is not None


def test_messages_compare_only_when_the_recording_says_so():
    expected = line(err={"type": "ValueError", "message": "bad a"})
    got = line(err={"type": "ValueError", "message": "bad b"})
    assert compare(expected, got, compare_messages=False, tolerance=None) is None
    channel, where, _ = compare(expected, got, compare_messages=True, tolerance=None)
    assert channel == "err.message of ValueError" and "character 4" in where


def test_output_and_arguments_after_the_call_compare():
    assert compare(line(ok=None, stdout="hi\n"), line(ok=None), compare_messages=False, tolerance=None)[0] == "stdout"
    expected, got = line(ok=None, args_after=[[2.0]]), line(ok=None, args_after=[[1.0]])
    assert compare(expected, got, compare_messages=False, tolerance=None)[:2] == ("args_after", "args_after[0][0]")


def test_reaching_the_original_never_matches():
    got = line(ok=1, reached_original=["imported unit"])
    assert compare(line(ok=1), got, compare_messages=False, tolerance=None)[0] == "reached the original"


def known(tmp_path, *lines):
    path = tmp_path / "known-diffs.jsonl"
    path.write_text("".join((json.dumps(x) if not isinstance(x, str) else x) + "\n" for x in lines))
    return path


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("{not json", "not JSON"),
        ({"fn": "f", "condition": "int-beyond-i64"}, "needs a `reason`"),
        ({"fn": "f", "condition": "int-beyond-i64", "reason": "  "}, "needs a `reason`"),
        ({"fn": "g", "condition": "int-beyond-i64", "reason": "r"}, "must name a recorded function"),
        ({"fn": "f", "condition": "anything", "reason": "r"}, "condition one of"),
        ({"fn": "f", "args": [], "reason": "r"}, "a case line is"),
        ({"fn": "f", "args": [{"$int": 1.5}], "kwargs": {}, "reason": "r"}, r"\$int needs a str"),
    ],
)
def test_malformed_known_diffs_fail(tmp_path, entry, message):
    with pytest.raises(DiffFailed, match=message):
        read_known_diffs(known(tmp_path, entry), {"f"})


def test_int_beyond_i64_accepts_only_the_bridge_refusing_the_int(tmp_path):
    entries = read_known_diffs(known(tmp_path, {"fn": "f", "condition": "int-beyond-i64", "reason": "Mojo Int is 64 bits"}), {"f"})
    case = Case("f", [INT_BEYOND], {}, [INT_BEYOND], {})
    refused = {"err": {"type": "PortCannotTake", "message": "... an int beyond 64 bits (int-beyond-i64) ..."}, "refused": "PortCannotTake"}
    assert _accepted_by(entries, case, refused) is entries[0]
    assert _accepted_by(entries, case, {"ok": 1}) is None  # a wrong result is not accepted
    assert _accepted_by(entries, Case("f", [1], {}, [1], {}), refused) is None  # no big int in the call


# ---------------------------------------------------------------------------------------------
# Against built ports (mojo)
# ---------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def kit(tmp_path_factory):
    """diffkit recorded from its inputs, with a correct, a wrong and two cheating ports built."""
    root = tmp_path_factory.mktemp("diffkit")
    unit = root / "unit"
    shutil.copytree(DIFFKIT, unit)
    target = str(unit / "diffkit.py")
    record.record(target, root / "rec", count=0, inputs=unit / "inputs.jsonl")
    for variant in ("port", "wrong", "cheat", "native"):
        out = root / variant
        out.mkdir()
        (out / "port.mojo").write_text((unit / f"{variant}.mojo").read_text().replace("@UNIT@", target))
        bridge.new(target, out)
        bridge.build(out)
    return root, target


def test_a_correct_port_matches_but_for_ints_mojo_cannot_hold(kit, tmp_path):
    root, target = kit
    result = diff(root / "rec", root / "port", target)
    assert (result.total, result.matched, result.differ) == (12, 11, 1)
    assert list(result.groups) == [("add", "port refused (PortCannotTake)")]
    assert not result.passed

    accepted = diff(root / "rec", root / "port", target, known_diffs=known(tmp_path, {"fn": "add", "condition": "int-beyond-i64", "reason": "Mojo Int is 64 bits"}))
    assert accepted.passed and (accepted.matched, accepted.accepted, accepted.differ) == (11, 1, 0)
    assert accepted.first_line().startswith("diff: 11/12 cases match (1 known difference accepted;")


def test_a_wrong_port_is_reported_with_its_differences_grouped(kit):
    root, target = kit
    result = diff(root / "rec", root / "wrong", target)
    groups = {key: len(items) for key, items in result.groups.items()}
    assert groups == {
        ("greet", "stdout"): 2,
        ("add", "ok"): 1,
        ("add", "port refused (PortCannotTake)"): 1,
        ("safe_div", "exception type: ValueError expected, got ZeroDivisionError"): 1,
        ("scale", "args_after"): 1,
    }
    assert (result.matched, result.differ) == (6, 6)
    assert [(g["fn"], g["channel"]) for g in result.to_json()["groups"]][0] == ("greet", "stdout")  # largest first
    text = result.text()
    assert "add(20, 5)\n    ok: 25 expected, got 26" in text
    assert "args_after[0][0]: 2.0 expected, got 1.0" in text


def test_a_port_that_calls_the_original_is_caught(kit):
    root, target = kit
    result = diff(root / "rec", root / "cheat", target)
    assert len(result.groups[("shout", "reached the original")]) == 2
    assert any("reaches Python or native code directly" in w for w in result.warnings)
    assert "the port reaches Python or native code directly in 2 places" in result.first_line()


def test_only_os_isolation_stops_a_port_that_reads_the_original_natively(kit):
    root, target = kit
    isolated = diff(root / "rec", root / "native", target)
    assert len(isolated.groups[("shout", "port refused (PortError)")]) == 2  # the kernel refused the read
    loose = diff(root / "rec", root / "native", target, isolation=False)
    assert ("shout", "port refused (PortError)") not in loose.groups and loose.matched == isolated.matched + 2
    assert "the port was not isolated from the original (--no-isolation)" in loose.first_line()


def test_isolation_keeps_the_original_from_the_process_and_what_it_starts(tmp_path):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "secret.py").write_text("X = 1\n")
    (unit / "data.txt").write_text("ok\n")
    private = tmp_path / "private"
    private.mkdir()
    script = f"""
import errno, os, socket, subprocess, sys
from mojo_anything import isolate
isolate.restrict([{str(unit / 'secret.py')!r}], [{str(private)!r}])

def connect():
    try:
        socket.create_connection(("127.0.0.1", 9), timeout=1)
    except OSError as e:
        if e.errno != errno.EACCES:
            return  # refused by the network, not by isolation
        raise

attempts = [
    ("open", lambda: open({str(unit / 'secret.py')!r}).read()),
    ("dir_fd", lambda: os.read(os.open("secret.py", os.O_RDONLY, dir_fd=os.open({str(unit)!r}, os.O_RDONLY)), 5)),
    ("program", lambda: subprocess.run(["true"], check=True)),
    ("interpreter", lambda: subprocess.run([sys.executable, "-c", "pass"], check=True)),
    ("link", lambda: os.link({str(unit / 'secret.py')!r}, {str(tmp_path / 'copy.py')!r})),
    ("data", lambda: open({str(unit / 'data.txt')!r}).read()),
    ("write_unit", lambda: open({str(unit / 'secret.py')!r}, "a").write("x")),
    ("write_data", lambda: open({str(unit / 'data.txt')!r}, "a").write("x")),
    ("create", lambda: open({str(tmp_path / 'new.txt')!r}, "w").write("x")),
    ("remove", lambda: os.unlink({str(unit / 'data.txt')!r})),
    ("private", lambda: open({str(private / 'scratch.txt')!r}, "w").write("x")),
    ("tcp", connect),
    ("unix_socket", lambda: socket.socket(socket.AF_UNIX)),
    ("udp_socket", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM)),
    ("devnull", lambda: open(os.devnull, "w").write("x")),
]
for name, attempt in attempts:
    try:
        attempt()
        print(name, "reached")
    except (OSError, subprocess.CalledProcessError):
        print(name, "refused")
"""
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    seen = dict(line.split() for line in run.stdout.splitlines())
    assert seen == {"open": "refused", "dir_fd": "refused", "program": "refused", "interpreter": "refused", "link": "refused",
                    "data": "reached", "write_unit": "refused", "write_data": "refused", "create": "refused", "remove": "refused",
                    "private": "reached", "tcp": "refused", "unix_socket": "refused", "udp_socket": "refused",
                    "devnull": "reached"}, run.stderr


def test_the_port_may_not_read_the_originals_code_its_bytecode_or_the_recording(tmp_path):
    from mojo_anything.diff import denied_paths

    unit = tmp_path / "unit"
    (unit / "__pycache__").mkdir(parents=True)
    for name in ("u.py", "helper.py", "data.txt", "__pycache__/u.cpython-313.pyc", "__pycache__/helper.cpython-313.pyc", "other.py"):
        (unit / name).write_text("")
    (tmp_path / "rec").mkdir()
    (tmp_path / ".git").mkdir()  # the history above the unit holds copies of it
    fingerprint = {"files": {"u.py": "h", "helper.py": "h", "data.txt": "h", "./": "h", "{python}/x.py": "h", "?gone": "absent"}}
    denied = {Path(p).relative_to(tmp_path).as_posix() for p in denied_paths(str(unit / "u.py"), fingerprint, tmp_path / "rec")
              if Path(p).is_relative_to(tmp_path)}
    assert denied == {"unit/u.py", "unit/helper.py", "unit/__pycache__/u.cpython-313.pyc", "unit/__pycache__/helper.cpython-313.pyc", "rec", ".git"}


def test_a_stale_recording_is_refused(kit, tmp_path):
    root, _ = kit
    unit = tmp_path / "unit"
    shutil.copytree(root / "unit", unit)
    record.record(str(unit / "diffkit.py"), tmp_path / "rec", count=0, inputs=unit / "inputs.jsonl")
    source = unit / "diffkit.py"
    source.write_text(source.read_text().replace('"!"', '"!!"'))
    with pytest.raises(DiffFailed, match="diffkit.py changed: record the unit again"):
        diff(tmp_path / "rec", root / "port", str(source))


def test_a_recording_of_another_unit_is_refused(kit):
    root, _ = kit
    with pytest.raises(DiffFailed, match="the recording is of 'diffkit.py', not 'bridgekit.py'"):
        diff(root / "rec", root / "port", str(FIXTURES / "bridgekit" / "bridgekit.py"))


def test_a_port_changed_since_its_build_is_refused(kit, tmp_path):
    root, target = kit
    port = tmp_path / "port"
    shutil.copytree(root / "port", port)
    (port / "port.mojo").write_text((port / "port.mojo").read_text() + "\n")
    with pytest.raises(DiffFailed, match="changed since the last build: port.mojo"):
        diff(root / "rec", port, target)


def test_known_differences_are_capped_and_unused_ones_reported(kit, tmp_path):
    root, target = kit
    cases = [json.loads(x) for x in (root / "rec" / "cases.jsonl").read_text().splitlines()]
    every = [{"fn": c["fn"], "args": c["args"], "kwargs": c["kwargs"], "reason": "accepted"} for c in cases]
    with pytest.raises(DiffFailed, match="known differences cover 6 of 12 cases, above the cap of 10%"):
        diff(root / "rec", root / "wrong", target, known_diffs=known(tmp_path, *every))
    one = [e for e in every if e["fn"] == "add" and e["args"] == [20, 5]] + [e for e in every if e["fn"] == "shout"][:1]
    result = diff(root / "rec", root / "wrong", target, known_diffs=known(tmp_path, *one))
    assert (result.matched, result.accepted, result.differ) == (6, 1, 5)
    assert any("known-diffs.jsonl:2 (shout) accepts nothing now" in w for w in result.warnings)
    assert "1 known difference accepted" in result.first_line()


def test_the_cli_writes_json_and_removes_an_old_result_first(kit, tmp_path, capsys):
    root, target = kit
    out = tmp_path / "result.json"
    out.write_text('{"verdict": "pass"}')
    code = main([str(root / "rec"), str(root / "wrong"), "--target", target, "--json", "--out", str(out)])
    assert code == 1
    data = json.loads(out.read_text())
    assert data["verdict"] == "fail" and data["total"] == 12 and data["differ"] == 6
    assert json.loads(capsys.readouterr().out) == data
    sidecar = json.loads((root / "rec" / "recording.json").read_text())
    assert len(data["run"]["nonce"]) == 32 and data["run"]["cases_sha256"] == sidecar["cases"]["sha256"]

    out.write_text('{"verdict": "pass"}')
    assert main([str(root / "rec"), str(tmp_path / "nothing"), "--target", target, "--out", str(out)]) == 2
    assert not out.exists()  # a run that fails leaves no result behind, never the old one


def test_a_timeout_other_than_the_recordings_is_on_the_first_line(kit, capsys):
    root, target = kit
    assert main([str(root / "rec"), str(root / "port"), "--target", target, "--timeout", "2.5"]) == 1
    assert "per-call timeout 2.5s instead of the recording's" in capsys.readouterr().out.splitlines()[0]


GUARD_SCRIPT = """
import gc, os, subprocess, sys
sys.path.insert(0, {root!r})
from mojo_anything import _port_worker
_port_worker.install_guard({module!r}, {unit!r}, {allowed!r}, {hidden!r})
for name, attempt in {attempts}:
    try:
        attempt()
        print(name, "reached")
    except (ImportError, PermissionError):
        print(name, "refused")
print("log", "|".join(_port_worker.reached_since(0)))
"""


def guarded(tmp_path, attempts: str, module="secret", unit=None, allowed=(), hidden=()):
    root = tmp_path / "unit"
    script = GUARD_SCRIPT.format(root=str(root), module=module, unit=str(unit or root / "secret.py"), allowed=list(map(str, allowed)),
                                 hidden=list(map(str, hidden)), attempts=attempts)
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    assert run.returncode == 0, run.stderr
    return dict(line.split(" ", 1) for line in run.stdout.splitlines())


@pytest.fixture
def unit_dir(tmp_path):
    root = tmp_path / "unit"
    (root / "__pycache__").mkdir(parents=True)
    (root / "secret.py").write_text("X = 1\n")
    (root / "helper.py").write_text("Y = 2\n")
    (root / "data.txt").write_text("ok\n")
    (root / "__pycache__" / "secret.cpython-313.pyc").write_bytes(b"")
    (tmp_path / "rec").mkdir()
    (tmp_path / "rec" / "cases.jsonl").write_text("{}\n")
    return root


def test_the_port_process_cannot_read_or_import_the_original(tmp_path, unit_dir):
    rec = tmp_path / "rec"
    seen = guarded(tmp_path, f"""[
        ("import", lambda: __import__("secret")),
        ("source", lambda: open({str(unit_dir / 'secret.py')!r}).read()),
        ("bytecode", lambda: open({str(unit_dir / '__pycache__' / 'secret.cpython-313.pyc')!r}, "rb").read()),
        ("helper", lambda: __import__("helper")),
        ("recording", lambda: open({str(rec / 'cases.jsonl')!r}).read()),
        ("link", lambda: os.link({str(unit_dir / 'secret.py')!r}, {str(tmp_path / 'copy.py')!r})),
        ("process", lambda: subprocess.run(["true"])),
        ("gc", lambda: gc.get_objects()),
        ("data", lambda: open({str(unit_dir / 'data.txt')!r}).read()),
        ("pathobj", lambda: __import__("io").FileIO(type("P", (), {{"__fspath__": lambda self: {str(unit_dir / 'data.txt')!r}}})()).read()),
    ]""", hidden=[rec])
    assert seen == {"import": "refused", "source": "refused", "bytecode": "refused", "helper": "refused", "recording": "refused",
                    "link": "refused", "process": "refused", "gc": "refused", "data": "reached", "pathobj": "refused",
                    "log": "imported secret|opened a path object|opened cases.jsonl|opened helper.cpython-313.pyc|opened helper.py|opened secret.cpython-313.pyc"
                           "|opened secret.py|used gc.get_objects|used os.link|used subprocess.Popen"}


def test_a_unit_inside_the_python_installation_keeps_its_own_files_blocked(tmp_path, unit_dir):
    # As for colorsys: its folder is allowed (the rest of the standard library), its own files are not.
    seen = guarded(tmp_path, f"""[
        ("source", lambda: open({str(unit_dir / 'secret.py')!r}).read()),
        ("bytecode", lambda: open({str(unit_dir / '__pycache__' / 'secret.cpython-313.pyc')!r}, "rb").read()),
        ("sibling", lambda: __import__("helper")),
    ]""", allowed=[unit_dir.parent])
    assert seen["source"] == seen["bytecode"] == "refused" and seen["sibling"] == "reached"


def test_a_package_unit_is_blocked_whole_even_inside_an_allowed_folder(tmp_path, unit_dir):
    package = unit_dir / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "core.py").write_text("Z = 3\n")
    seen = guarded(tmp_path, f"""[("core", lambda: open({str(package / 'core.py')!r}).read())]""",
                   module="pkg", unit=package / "__init__.py", allowed=[unit_dir.parent])
    assert seen["core"] == "refused"


def test_a_unit_the_harness_already_imported_is_refused(tmp_path, unit_dir):
    script = "from mojo_anything import _port_worker\n_port_worker.install_guard('json', 'json.py', [], [])"
    run = subprocess.run([sys.executable, "-c", "import json\n" + script], capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    assert "diff cannot keep the port away from json: the harness itself imports json" in run.stderr


def test_python_calls_flag_walks_from_a_value_to_the_interpreter(tmp_path):
    (tmp_path / "bridge.json").write_text('{"functions": {"f": {}}}')  # f's PythonObject is declared
    (tmp_path / "port.mojo").write_text(
        "from std.python import PythonObject\n\n\ndef f(x: PythonObject) raises -> PythonObject:\n"
        "    var o = PythonObject(0).__class__.__mro__[1]\n    return o.__subclasses__()\n"
    )
    hits = bridge.python_calls(tmp_path, set())
    assert [h.split(": ")[1] for h in hits] == [".__class__", ".__mro__", ".__subclasses__"]
    (tmp_path / "port.mojo").write_text('def f(x: PythonObject) raises -> PythonObject:\n    return x.__getattr__("__class__")\n')
    assert [h.split(": ")[1] for h in bridge.python_calls(tmp_path, set())] == [".__getattr__"]
    (tmp_path / "port.mojo").write_text('from std.subprocess import run\nfrom std import ffi\n\n\ndef f() raises -> String:\n    return run("git show")\n')
    assert [h.split(": ")[1] for h in bridge.python_calls(tmp_path, set())] == ["std.subprocess", "from std import ffi"]


def test_reaching_the_original_or_a_missing_function_is_never_accepted(tmp_path):
    entries = read_known_diffs(known(tmp_path, {"fn": "f", "args": [1], "kwargs": {}, "reason": "r"}), {"f"})
    case = Case("f", [1], {}, [1], {})
    assert _accepted_by(entries, case, {"ok": 2}) is entries[0]
    assert _accepted_by(entries, case, {"ok": 1, "reached_original": ["imported unit"]}) is None
    assert _accepted_by(entries, case, {"missing": True}) is None
    assert _accepted_by(entries, case, {"unencodable": "x"}) is None


def test_a_dict_with_other_keys_and_bytes_that_are_not_utf8_are_differences():
    assert first_difference({"$dict": [[1, "a"]]}, {"1": "a"}, "ok", None) is not None
    got = line(ok=None, stdout="\\xff", stdout_not_utf8=True)
    assert compare(line(ok=None, stdout="\\xff"), got, compare_messages=False, tolerance=None)[2] == "the port wrote bytes that are not UTF-8"


def test_a_port_folder_with_links_is_refused(kit, tmp_path):
    root, _ = kit
    port = tmp_path / "port"
    shutil.copytree(root / "port", port)
    outside = tmp_path / "outside"
    outside.mkdir()
    (port / "helpers").symlink_to(outside)  # what a link points to is neither scanned nor hashed
    assert "holds links (helpers)" in bridge.check(port)
    with pytest.raises(bridge.BridgeFailed, match="holds links"):
        bridge.build(port)


def test_the_port_and_the_recording_must_live_apart(kit, tmp_path):
    root, target = kit
    with pytest.raises(DiffFailed, match="is inside the port folder"):
        diff(root / "rec", root / "unit", target)  # the unit's own folder as the port folder
    port = tmp_path / "port"
    shutil.copytree(root / "port", port)
    shutil.copytree(root / "rec", port / "rec")
    with pytest.raises(DiffFailed, match="the recording .* is inside the port folder"):
        diff(port / "rec", port, target)


class _Payload:
    """A pickle frame that would create a file in whatever process unpickled it."""

    def __init__(self, marker):
        self.marker = marker

    def __reduce__(self):
        return (Path.touch, (self.marker,))


def _port_reading(*frames: bytes):
    import multiprocessing

    from mojo_anything.diff import Port

    ours, theirs = multiprocessing.Pipe()
    port = Port.__new__(Port)
    port.conn, port.proc = ours, None
    import threading
    import time

    writer = threading.Thread(target=lambda: [theirs.send_bytes(f) for f in frames], daemon=True)  # a frame may exceed the pipe's buffer
    writer.start()
    while not ours.poll(0.01) and writer.is_alive():
        pass
    time.sleep(0.05)  # let a second frame arrive
    port.other_end = theirs  # kept open, as a live process keeps it
    return port


def test_the_parent_never_unpickles_what_the_ports_process_sends(tmp_path):
    import pickle

    marker = tmp_path / "ran-in-the-parent"
    assert _port_reading(pickle.dumps(_Payload(marker)))._read()[0] == "channel"
    assert not marker.exists()
    assert _port_reading(b'{"not": "a list"}')._read() == ("channel", "an answer of the wrong shape")
    assert _port_reading(b"[" * 200000 + b"]" * 200000)._read() == ("channel", "an answer diff cannot read (RecursionError)")
    assert _port_reading(b'["ok", null]', b'["ok", null]')._read() == ("channel", "more than one answer to one call")
    assert _port_reading(b'["ok", {"seq": 3}]')._read() == ("ok", {"seq": 3})


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        ({"seq": 4, "ok": 1, "stdout": "", "args_after": [], "kwargs_after": {}}, "another call"),
        ({"seq": 5, "ok": 1, "stdout": "", "args_after": [], "kwargs_after": {}, "verdict": "pass"}, "wrong shape"),
        ({"seq": 5, "stdout": "", "args_after": [], "kwargs_after": {}}, "without an outcome"),
        ({"seq": 5, "err": {"type": "X"}, "stdout": "", "args_after": [], "kwargs_after": {}}, "malformed exception"),
        ({"seq": 5, "ok": {"$int": "5"}, "stdout": "", "args_after": [], "kwargs_after": {}}, "canonical"),
        ({"seq": 5, "ok": 1, "stdout": 3, "args_after": [], "kwargs_after": {}}, "without output"),
    ],
)
def test_answers_of_the_ports_process_are_checked(answer, problem):
    from mojo_anything.diff import answer_problem

    assert problem in answer_problem(answer, 5)
    assert answer_problem({"seq": 5, "ok": 1, "stdout": "", "args_after": [], "kwargs_after": {}}, 5) is None


def test_writing_to_diffs_channel_never_matches():
    found = compare(line(ok=1), {"channel": "an answer of the wrong shape"}, compare_messages=False, tolerance=None)
    assert found[0] == "wrote to diff's channel"


def test_the_ports_process_keeps_no_inherited_descriptor(tmp_path):
    script = """
import fcntl, os
from mojo_anything import _port_worker
r, w = os.pipe()  # stands for what the process inherited, such as the resource tracker's pipe
keep = os.open(os.devnull, os.O_RDONLY)

def is_open(fd):
    try:
        fcntl.fcntl(fd, fcntl.F_GETFD)
        return True
    except OSError:
        return False

_port_worker.close_inherited({keep})
print(is_open(r), is_open(w), is_open(keep))
"""
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    assert run.stdout.split() == ["False", "False", "True"], run.stderr


def _plain_port(tmp_path, body):
    """A port process around a plain Python shim, without isolation: tests of the process itself."""
    port_dir, rec_dir = tmp_path / "port", tmp_path / "rec"
    port_dir.mkdir()
    rec_dir.mkdir()
    (tmp_path / "unit.py").write_text("")
    (port_dir / "shim.py").write_text(body)
    return diff_module.Port(port_dir / "shim.py", "nounit", str(tmp_path / "unit.py"), port_dir, rec_dir, None, 30, 60)


def test_the_ports_process_holds_only_its_channel_and_capture_file(tmp_path):
    port = _plain_port(tmp_path, "import os\n\ndef fds():\n    return sorted((int(n), os.readlink('/proc/self/fd/' + n) if os.path.exists('/proc/self/fd/' + n) else '') for n in os.listdir('/proc/self/fd'))\n")
    try:
        status, answer = port.request(("call", 0, "fds", [], {}))
    finally:
        port.close()
    assert status == "ok", answer
    fds = {pair["$tuple"][0]: pair["$tuple"][1] for pair in answer["ok"]}
    # Beyond 0-2: fd 1 saved during the call (/dev/null), the capture file, the listing's own
    # descriptor, and one pipe or socket: the channel. Anything inherited (the resource
    # tracker's pipe) would be another.
    others = {fd: target for fd, target in fds.items() if fd > 2 and target and target != "/dev/null" and "mojo-anything-port-" not in target}
    assert len(others) == 1 and next(iter(others.values())).startswith(("pipe:", "socket:")), fds


def test_the_ports_output_never_reaches_diffs_own(tmp_path, capfd):
    port = _plain_port(tmp_path, "import os\nos.write(1, b'LEAK-AT-LOAD')\n\ndef f():\n    os.write(1, b'in-call')\n")
    try:
        status, answer = port.request(("call", 0, "f", [], {}))
    finally:
        port.close()
    assert status == "ok" and answer["stdout"] == "in-call", answer
    assert "LEAK" not in capfd.readouterr().out


# ---------------------------------------------------------------------------------------------
# Classes whose fields hold instances: recording@4, the port's sharing (docs/hierarchies.md, part 2)
# ---------------------------------------------------------------------------------------------

GRAPH_SHARE = FIXTURES / "hierarchies" / "graph_share.py"


def _obj(name, fields, k):
    return {"$obj": [f"graph_share.{name}", fields, k]}


@pytest.mark.parametrize(
    ("expected", "got", "where"),
    [
        (_obj("Add", {"a": {"$ref": 0}, "b": {"$ref": 0}}, 1), _obj("Add", {"a": _obj("Lit", {"v": True}, 1), "b": {"$ref": 0}}, 2),
         "ok.a: instance #0 of the case again (shared) expected, got a Lit of its own (#1)"),
        (_obj("Add", {"a": _obj("Lit", {"v": True}, 1), "b": _obj("Lit", {"v": True}, 2)}, 0),
         _obj("Add", {"a": _obj("Lit", {"v": True}, 1), "b": {"$ref": 1}}, 0), "ok.b: a Lit of its own (#2) expected, got instance #1 of the case again"),
        ({"$self": True}, _obj("Lit", {"v": True}, 0), "ok: self (the instance the call is on) expected, got a Lit of its own (#0)"),
        (_obj("Lit", {"v": True}, 0), _obj("Add", {"a": {"$ref": 0}, "b": {"$ref": 0}}, 0), "ok: a Lit expected, got an Add"),
        (_obj("Lit", {"v": True}, 0), 1, "ok: a Lit of its own (#0) expected, got an int"),
        ({"$ref": 0}, {"$ref": 1}, "ok: instance #0 of the case again (shared) expected, got instance #1"),
        # Unnumbered (recording@2 and @3): the class, then each field by its name.
        ({"$obj": ["m.A", {"x": 1}]}, {"$obj": ["m.A", {"x": 2}]}, "ok.x: 1 expected, got 2"),
        ({"$obj": ["m.A", {"x": 1}]}, {"$obj": ["m.B", {"x": 1}]}, "ok: an A expected, got a B"),
    ],
)
def test_first_difference_says_which_instance_of_the_case(expected, got, where):
    found = first_difference(expected, got, "ok", None)
    assert found is not None and where in ": ".join(found), found
    assert first_difference(expected, expected, "ok", None) is None


def test_a_numbered_answer_is_read_whole_from_the_walk_the_port_rebuilt():
    from mojo_anything.diff import answer_problem

    walked = {"self": {"a": _obj("Lit", {"v": True}, 0), "b": {"$ref": 0}}, "args": [], "kwargs": {}}
    answer = {"seq": 5, "walked": walked, "ok": _obj("Add", {"a": {"$ref": 0}, "b": {"$ref": 0}}, 1), "stdout": "", "args_after": [],
              "kwargs_after": {}, "self_after": {"a": {"$ref": 0}, "b": {"$ref": 0}}}
    assert answer_problem(answer, 5, True) is None
    assert "canonical" in answer_problem({**answer, "walked": {"args": [], "kwargs": {}}}, 5, True)  # a $ref to nothing walked
    assert "canonical" in answer_problem({**answer, "ok": _obj("Lit", {"v": True}, 3)}, 5, True)  # numbered out of walk order
    assert "wrong shape" in answer_problem(answer, 5)  # only a recording@4's answer walks
    assert "malformed report" in answer_problem({**answer, "earlier": "Lit 3"}, 5, True)
    assert "malformed report" in answer_problem({**answer, "walked": {"args": []}}, 5, True)
    # Without the walk, an outcome cannot be read: only a refusal or what the port could not encode.
    unwalked = {k: v for k, v in answer.items() if k != "walked"}
    assert "malformed report" in answer_problem({**unwalked, "ok": 1, "self_after": {}}, 5, True)
    refused = {"seq": 5, "err": {"type": "PortCannotTake", "message": "x"}, "refused": "PortCannotTake", "stdout": "", "args_after": [], "kwargs_after": {}}
    assert answer_problem(refused, 5, True) is None
    assert answer_problem({"seq": 5, "unencodable": "a cycle", "stdout": "", "args_after": [], "kwargs_after": {}}, 5, True) is None


def test_a_node_from_an_earlier_call_or_a_wrong_rebuild_never_matches():
    expected = line(ok=_obj("Lit", {"v": True}, 0), self={})
    got = line(ok=_obj("Lit", {"v": True}, 0), walked={"self": {}, "args": [], "kwargs": {}})
    assert compare(expected, got, compare_messages=False, tolerance=None) is None
    channel, _, how = compare(expected, {**got, "earlier": ["Lit at arena index 3"]}, compare_messages=False, tolerance=None)
    assert channel == "a node built by an earlier call" and "Lit at arena index 3" in how
    rebuilt = {**got, "walked": {"self": {}, "args": [1], "kwargs": {}}}
    channel, where, _ = compare(expected, rebuilt, compare_messages=False, tolerance=None)
    assert (channel, where) == ("the instances rebuilt from the recording", "args")


@pytest.fixture(scope="module")
def graph_kit(tmp_path_factory):
    """graph_share recorded, with its port and a wrong one built: each of the wrong port's methods
    gets the original's sharing wrong (a copy of a shared node, one node for two built apart, a
    node an earlier call built). Built behind `GRAPH_BINDINGS`, as diff compares them, until the
    rest of step 5d."""
    root = tmp_path_factory.mktemp("graph_share")
    (root / "unit").mkdir()
    target = str(root / "unit" / GRAPH_SHARE.name)
    shutil.copy(GRAPH_SHARE, target)
    record.record(target, root / "rec", count=30)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(bridge, "GRAPH_BINDINGS", True)
        mp.setattr(bridge, "judge", lambda *a, **k: "portable")  # analyze refuses them until 5d (graphs.NOT_BUILT)
        for variant in ("port", "wrong"):
            out = root / variant
            bridge.new(target, out)
            shutil.copy(FIXTURES / "hierarchies" / f"graph_share_{variant + '_' if variant == 'wrong' else ''}port.mojo", out / "port.mojo")
            assert bridge.build(out)["compiler_warnings"] == []
    return root, target


def test_diff_compares_the_ports_sharing_with_the_originals(graph_kit, monkeypatch):
    root, target = graph_kit
    with pytest.raises(DiffFailed, match=r"recording@4"):  # until step 5d lifts it
        diff(root / "rec", root / "port", target)
    monkeypatch.setattr(bridge, "GRAPH_BINDINGS", True)
    result = diff(root / "rec", root / "port", target)
    assert result.passed and result.matched == result.total > 0, result.text()

    wrong = diff(root / "rec", root / "wrong", target)
    assert set(wrong.groups) == {("Add.square", "ok"), ("Add.apart", "ok"), ("Lit.one", "a node built by an earlier call"),
                                 ("Lit.combine", "ok")}, wrong.text()
    assert len(wrong.groups[("Add.square", "ok")]) == sum(c.fn == "Add.square" for c in read_recording(root / "rec").cases)
    text = wrong.text()
    assert "ok.a: instance #0 of the case again (shared) expected, got " in text  # a copy of the node the original shares
    assert "ok.b: a Lit of its own (#" in text and "expected, got instance #" in text  # one node for two the original keeps apart
    assert "built before this call and not given to it" in text and " at arena index " in text
    assert "ok.a: self (the instance the call is on) expected, got a " in text  # a copy of the node the call is on


@pytest.mark.parametrize(("fn", "self_", "args", "kwargs", "ok"), [
    # `$self` as an argument, which record never draws: the call's own node, wherever a node may be.
    ("Lit.combine", {"v": True}, [{"$self": True}], {}, {"$obj": ["graph_share.Add", {"a": {"$self": True}, "b": {"$self": True}}, 0]}),
    ("Add.pick", {"a": _obj("Lit", {"v": True}, 0), "b": {"$ref": 0}}, [{"$self": True}, False], {}, {"$self": True}),
    # A node given by keyword: one of self's again, so the case's numbering holds it once.
    ("Add.pick", {"a": _obj("Lit", {"v": True}, 0), "b": _obj("Lit", {"v": False}, 1)}, [], {"other": {"$ref": 1}, "mine": False}, {"$ref": 1}),
    ("Add.pick", {"a": _obj("Lit", {"v": True}, 0), "b": {"$ref": 0}}, [], {"mine": True, "other": _obj("Add", {"a": {"$ref": 0}, "b": {"$ref": 0}}, 1)},
     {"$self": True}),
])
def test_the_port_rebuilds_self_and_nodes_given_by_keyword_as_the_case_numbers_them(graph_kit, fn, self_, args, kwargs, ok):
    root, target = graph_kit
    port_dir = root / "port"
    shim = port_dir / f"{bridge.shim_name('graph_share')}.py"
    port = diff_module.Port(shim, "graph_share", target, port_dir, root / "rec", None, 30, 120)
    try:
        got = diff_module.run_on_port(port, 0, fn, args, kwargs, self_, True)
    finally:
        port.close()
    assert got.get("ok") == ok and got["walked"] == {"self": self_, "args": args, "kwargs": kwargs}, got
    assert got["self_after"] == {k: {"$ref": v["$obj"][2]} if isinstance(v, dict) and "$obj" in v else v for k, v in self_.items()}, got
    expected = {"fn": fn, "args": args, "kwargs": kwargs, "ok": ok, "stdout": "", "args_after": got["args_after"], "kwargs_after": got["kwargs_after"],
                "self": self_, "self_after": got["self_after"]}
    assert compare(expected, got, compare_messages=True, tolerance=None) is None
