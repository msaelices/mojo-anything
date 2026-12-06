"""Classes through diff, fuzz and gate (docs/classes.md, #64): the port's instance is rebuilt
from each recorded state, and the state after the call is compared."""

import json
import shutil
from pathlib import Path

import pytest

from mojo_anything import bridge, record
from mojo_anything.diff import diff
from mojo_anything.fuzz import fuzz
from mojo_anything.gate import gate

CLASSES = Path(__file__).parent / "fixtures" / "classes"
KNOWN = [{"fn": f"Stack.{m}", "condition": "int-beyond-i64", "reason": "the port holds 64-bit ints"} for m in ("push", "pop", "peek", "__len__")]


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    """Stack recorded; a correct port, one whose push changes nothing, one with a PythonObject field."""
    root = tmp_path_factory.mktemp("classes")
    shutil.copy(CLASSES / "stack.py", root / "stack.py")
    target = str(root / "stack.py")
    record.record(target, root / "rec", functions=["Stack"], count=100, seed=7)
    recorded = {json.loads(line)["fn"] for line in (root / "rec" / "cases.jsonl").read_text().splitlines()}
    (root / "rec" / "known-diffs.jsonl").write_text("".join(json.dumps(k) + "\n" for k in KNOWN if k["fn"] in recorded))
    good = (CLASSES / "stack_port.mojo").read_text()
    variants = {"port": good, "wrong": good.replace("        self.items.append(x)\n", "        pass\n")}
    for name, text in variants.items():
        out = root / name
        bridge.new(target, out, functions=["Stack"])
        (out / "port.mojo").write_text(text)
        shutil.copy(CLASSES / "test_stack_port.mojo", out / "test_port.mojo")
        bridge.build(out)
    return root, target


def test_diff_rebuilds_each_state_and_compares_the_state_after(stack):
    root, target = stack
    good = diff(root / "rec", root / "port", target)
    assert good.passed and good.differ == 0, good.text()
    wrong = diff(root / "rec", root / "wrong", target)
    assert ("Stack.push", "self_after") in wrong.groups
    assert any("self_after.items" in item["where"] for item in wrong.groups[("Stack.push", "self_after")])


def test_fuzz_runs_fresh_sequences_and_gives_the_one_that_reaches_a_difference(stack):
    root, target = stack
    found = fuzz(root / "rec", root / "wrong", target, seed=3, examples=24)
    push = [f for f in found.found if f.fn == "Stack.push" and f.channel == "self_after"]
    assert push and json.loads(push[0].inputs_line())["seq"]["cls"] == "Stack"
    assert fuzz(root / "rec", root / "port", target, seed=3, examples=24).passed


def test_gate_passes_the_correct_port(stack):
    root, target = stack
    result = gate(root / "rec", root / "port", target, seed=5, accept_known_diffs=len(KNOWN), update_baseline=False)
    assert result.passed, result.text()


def test_gate_refuses_a_python_object_field(tmp_path):
    from mojo_anything.gate import loose_fields

    bridge.new(str(CLASSES / "stack.py"), tmp_path, functions=["Stack"])  # the stub: items is untyped
    assert loose_fields(tmp_path) == ["Stack.items"]
    shutil.copy(CLASSES / "stack_port.mojo", tmp_path / "port.mojo")
    assert loose_fields(tmp_path) == []


def test_record_refuses_methods_no_port_can_match(tmp_path):
    unit = tmp_path / "acc.py"
    unit.write_text(
        "class Acc:\n"
        "    def __init__(self, n: int):\n        self.n = n\n\n"
        "    def bigger(self, other: \"Acc\") -> \"Acc\":\n"
        "        return other if other.n > self.n else Acc(self.n)\n\n"
        "    def take(self, other: \"Acc\"):\n        o = other\n        o.n = 0\n")
    with pytest.raises(record.RecordFailed, match="returns an instance it was given|changes an instance passed to it"):
        record.record(str(unit), tmp_path / "rec", count=20, seed=1)
    unit.write_text(unit.read_text().replace("        return other if other.n > self.n else Acc(self.n)\n", "        return Acc(max(self.n, other.n))\n"))
    with pytest.raises(record.RecordFailed, match="changes an instance passed to it"):  # through an alias: `o = other`
        record.record(str(unit), tmp_path / "rec", count=20, seed=1)


def test_bridge_check_refuses_a_bridge_json_whose_classes_no_longer_describe_the_original(tmp_path):
    bridge.new(str(CLASSES / "stack.py"), tmp_path, functions=["Counter"])
    spec_path = tmp_path / "bridge.json"
    spec = json.loads(spec_path.read_text())
    spec["classes"]["Counter"]["constants"]["LIMIT"] = "5"
    spec_path.write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n")
    shutil.copy(CLASSES / "counter_port.mojo", tmp_path / "port.mojo")
    bridge.build(tmp_path)
    assert "no longer describes the classes" in bridge.check(tmp_path, str(CLASSES / "stack.py"))


def test_a_counter_with_int_fields_builds_without_warnings(tmp_path):
    bridge.new(str(CLASSES / "stack.py"), tmp_path, functions=["Counter"])
    shutil.copy(CLASSES / "counter_port.mojo", tmp_path / "port.mojo")
    info = bridge.build(tmp_path)
    from mojo_anything.gate import fresh_build_warnings

    assert fresh_build_warnings(tmp_path) == [], info


def test_fuzz_never_passes_a_method_it_did_not_compare(stack):
    root, target = stack
    few = fuzz(root / "rec", root / "wrong", target, seed=2, examples=1)
    assert not few.passed
    assert few.found or few.not_compared
