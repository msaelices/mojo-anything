"""diff: replay the recording against the port. The integration tests build with mojo."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mojo_anything import bridge, record
from mojo_anything.cases import Case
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
    refused = line(err={"type": "mojo_anything.bridge_runtime.PortCannotTake", "message": "x"}, refused="PortCannotTake")
    found = compare(line(err={"type": "TypeError", "message": "x"}), refused, compare_messages=False, tolerance=None)
    assert found is not None and found[0] == "port refused (PortCannotTake)"
    error = line(err={"type": "mojo_anything.bridge_runtime.PortError", "message": "TypeError"}, refused="PortError")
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
    """diffkit recorded from its inputs, with a correct, a wrong and a cheating port built."""
    root = tmp_path_factory.mktemp("diffkit")
    unit = root / "unit"
    shutil.copytree(DIFFKIT, unit)
    target = str(unit / "diffkit.py")
    record.record(target, root / "rec", count=0, inputs=unit / "inputs.jsonl")
    for variant in ("port", "wrong", "cheat"):
        out = root / variant
        out.mkdir()
        shutil.copy(unit / f"{variant}.mojo", out / "port.mojo")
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
        ("safe_div", "outcome: ValueError expected, got ZeroDivisionError"): 1,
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
    assert any("calls Python directly" in w for w in result.warnings)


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

    out.write_text('{"verdict": "pass"}')
    assert main([str(root / "rec"), str(tmp_path / "nothing"), "--target", target, "--out", str(out)]) == 2
    assert not out.exists()  # a run that fails leaves no result behind, never the old one


def test_the_port_process_cannot_read_or_import_the_original(tmp_path):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "secret.py").write_text("X = 1\n")
    (unit / "helper.py").write_text("Y = 2\n")
    (unit / "data.txt").write_text("ok\n")
    script = f"""
import sys
sys.path.insert(0, {str(unit)!r})
from mojo_anything import _port_worker
_port_worker.install_guard("secret", {str(unit / 'secret.py')!r}, [])
for attempt in (lambda: __import__("secret"), lambda: open({str(unit / 'secret.py')!r}).read(),
                lambda: __import__("helper")):
    try:
        attempt()
        print("reached")
    except (ImportError, PermissionError) as e:
        print("refused")
print(open({str(unit / 'data.txt')!r}).read().strip())
"""
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    assert run.stdout.split() == ["refused", "refused", "refused", "ok"], run.stderr
