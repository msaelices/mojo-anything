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


ACC = "class Acc:\n    def __init__(self, n: int):\n        self.n = n\n\n"


@pytest.mark.parametrize("method, refusal", [
    ('    def bigger(self, other: "Acc") -> "Acc":\n        return other if other.n > self.n else Acc(self.n)\n', "returns an instance it was given"),
    ('    def take(self, other: "Acc"):\n        o = other\n        o.n = 0\n', "changes an instance passed to it"),
])
def test_record_refuses_methods_no_port_can_match(tmp_path, method, refusal):
    unit = tmp_path / "acc.py"
    unit.write_text(ACC + method)
    with pytest.raises(record.RecordFailed, match=refusal):
        record.record(str(unit), tmp_path / "rec", count=20, seed=1)


@pytest.mark.parametrize("source", [
    # an annotation does not make the caller's list the class's own
    "class Bag:\n    def __init__(self, items: list[str]):\n        self.items: tuple[str, ...] = items\n\n"
    "    def add(self, x: str) -> int:\n        self.items.append(x)\n        return len(self.items)\n",
    # a field's list handed into an argument
    "class Bag:\n    def __init__(self):\n        self.items: tuple[str, ...] = []\n\n"
    "    def leak(self, sink: list):\n        sink.append(self.items)\n",
    # another instance's list returned
    "class Bag:\n    def __init__(self):\n        self.items: tuple[str, ...] = []\n\n"
    "    def theirs(self, other: \"Bag\") -> list:\n        return other.items\n",
    # a new instance in the result, given this one's list
    "class Bag:\n    def __init__(self):\n        self.items = []\n\n"
    "    def add(self, x: str) -> int:\n        self.items.append(x)\n        return len(self.items)\n\n"
    "    def clone(self) -> \"Bag\":\n        b = Bag()\n        b.items = self.items\n        return b\n",
    # two new instances in the result, sharing one list
    "class Bag:\n    def __init__(self, items: list):\n        self.items = list(items)\n\n"
    "    def pair(self) -> list:\n        a, b = Bag([]), Bag([])\n        b.items = a.items\n        return [a, b]\n",
    # a field from a parameter given a list in the body, whatever its hint says
    "class Bag:\n    def __init__(self, items: None = None):\n        if items is None:\n            items = []\n        self.items = items\n\n"
    "    def add(self, x: str) -> int:\n        self.items.append(x)\n        return len(self.items)\n\n"
    "    def clone(self) -> \"Bag\":\n        return Bag(self.items)\n",
])
def test_a_container_shared_with_a_caller_is_refused_whatever_the_source_says(tmp_path, source):
    unit = tmp_path / "bag.py"
    unit.write_text(source)
    with pytest.raises(record.RecordFailed, match="list, dict or set|changes an instance|judged it to hold an immutable value"):
        record.record(str(unit), tmp_path / "rec", count=20, seed=1)


TWO = ("class Other:\n    def __init__(self, k: int):\n        self.k = k\n\n\n"
       "class W:\n    def __init__(self):\n        self.total = 0\n\n    def absorb(self, o: \"Other\") -> int:\n"
       "        self.total += o.k\n        return self.total\n")


def test_input_sequences_reach_states_by_calls_only(tmp_path):
    unit = tmp_path / "w.py"
    unit.write_text(TWO)
    inputs = tmp_path / "inputs.jsonl"
    for bad, message in [({"$obj": ["w.Other", {"k": 3}]}, r"\$obj"), ({"$new": ["open", [], {}]}, "not a class being recorded")]:
        inputs.write_text(json.dumps({"seq": {"cls": "W", "init": [[], {}], "steps": [["absorb", [bad], {}]]}}) + "\n")
        with pytest.raises(record.RecordFailed, match=message):
            record.record(str(unit), tmp_path / "rec", count=0, inputs=inputs)
    # A class built only as an argument is recorded along, with --cases 0.
    inputs.write_text(json.dumps({"seq": {"cls": "W", "init": [[], {}], "steps": [["absorb", [{"$new": ["Other", [4], {}]}], {}]]}}) + "\n")
    record.record(str(unit), tmp_path / "rec", count=0, inputs=inputs)
    unit_info = json.loads((tmp_path / "rec" / "recording.json").read_text())["unit"]
    assert set(unit_info["classes"]) == {"Other", "W"}


def test_a_recorded_call_taking_another_class_reruns_on_the_original(tmp_path):
    from mojo_anything.record import Original, call_original

    unit = tmp_path / "w.py"
    unit.write_text(TWO)
    original = Original(str(unit), 30, 60)
    try:
        status, line = call_original(original, "W.absorb", [{"$obj": ["w.Other", {"k": 5}]}], {}, {"total": 1}, set())
    finally:
        original.close()
    assert status == "ok" and "dropped" not in line and line["ok"] == 6, line


def test_rebinding_self_is_not_a_self_return(tmp_path):
    import textwrap

    from mojo_anything import describe

    ns = {}
    src = textwrap.dedent("""\
        class R:
            def grown(self, k):
                self = R()
                return self

            def caught(self):
                try:
                    pass
                except Exception as self:
                    pass
                return self
        """)
    path = tmp_path / "rebind.py"
    path.write_text(src)
    exec(compile(src, str(path), "exec"), ns)
    assert not describe._returns_self(ns["R"].grown) and not describe._returns_self(ns["R"].caught)


@pytest.mark.parametrize("line, flagged", [
    ("    var h = ge(\"HOME\")  # from std.os import getenv as ge", False),  # a comment: blanked
    ("from std.os import getenv as ge", True),
    ("from std.ffi import _Global", True),
    ("    _ = s.__getitem__(0)", False),
    ("    _ = s.__subclasses__()", True),
])
def test_ways_out_of_the_port_are_flagged_and_its_own_special_methods_are_not(tmp_path, line, flagged):
    bridge.new(str(CLASSES / "stack.py"), tmp_path, functions=["Stack"])
    spec = json.loads((tmp_path / "bridge.json").read_text())
    spec["classes"]["Stack"]["methods"]["__getitem__"] = spec["classes"]["Stack"]["methods"]["peek"]
    (tmp_path / "bridge.json").write_text(json.dumps(spec))
    (tmp_path / "helper.mojo").write_text(line + "\n")
    hits = [h for h in bridge.python_calls(tmp_path, set()) if h.startswith("helper.mojo")]
    assert bool(hits) == flagged, hits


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
