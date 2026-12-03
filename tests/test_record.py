import json
import os
from pathlib import Path

import pytest

from mojo_anything import generate
from mojo_anything.cases import CASES_FILE, SIDECAR_FILE, read_recording
from mojo_anything.record import RecordFailed, record

FIXTURE = str(Path(__file__).parent / "fixtures" / "textkit" / "textkit.py")
RECORDABLE = ["slugify", "add", "divide", "sort_in_place", "shout", "pick_separator"]


def run(tmp_path, functions=RECORDABLE, **kw):
    out = tmp_path / "rec"
    report = record(FIXTURE, out, functions=functions, count=kw.pop("count", 40), **kw)
    return report, read_recording(out)


def cases_of(rec, fn):
    return [c for c in rec.cases if c.fn == fn]


def test_recording_is_deterministic(tmp_path):
    run(tmp_path / "a")
    run(tmp_path / "b")
    assert (tmp_path / "a/rec" / CASES_FILE).read_bytes() == (tmp_path / "b/rec" / CASES_FILE).read_bytes()


def test_a_different_seed_gives_different_cases(tmp_path):
    run(tmp_path / "a", count=100)
    run(tmp_path / "b", count=100, seed=1)
    assert (tmp_path / "a/rec" / CASES_FILE).read_bytes() != (tmp_path / "b/rec" / CASES_FILE).read_bytes()


def test_every_generated_call_is_recorded(tmp_path):
    report, rec = run(tmp_path)
    assert report.cases == len(rec.cases) == 40 * len(RECORDABLE)
    assert {c.fn for c in rec.cases} == set(RECORDABLE)


def test_mutation_is_recorded_in_args_after(tmp_path):
    _, rec = run(tmp_path, functions=["sort_in_place"])
    moved = [c for c in rec.cases if c.args != c.args_after]
    assert moved, "no case recorded a mutation"
    for c in moved:
        assert c.args_after == [sorted(c.args[0])]


def test_stdout_is_captured(tmp_path):
    _, rec = run(tmp_path, functions=["shout"])
    for c in rec.cases:
        assert c.stdout == c.args[0].upper() + "\n"


def test_exceptions_are_recorded_by_type(tmp_path):
    _, rec = run(tmp_path, functions=["divide"])
    errors = {c.err["type"] for c in cases_of(rec, "divide") if c.err}
    assert "ZeroDivisionError" in errors


def test_kwargs_and_defaults_are_exercised(tmp_path):
    _, rec = run(tmp_path, functions=["slugify"])
    slug = cases_of(rec, "slugify")
    assert any("max_length" in c.kwargs for c in slug)
    assert any("max_length" not in c.kwargs for c in slug)
    assert any(len(c.args) == 1 for c in slug), "the default for sep was never used"


def test_unhinted_numbers_get_ints_too(tmp_path):
    _, rec = run(tmp_path, functions=["add"])
    types_seen = {type(a) for c in rec.cases for a in c.args}
    assert {int, float} <= types_seen


def test_unrecordable_functions_are_left_out_with_a_reason(tmp_path):
    everything_but_failing = ["numbers", "total", "apply", "home", "now", "memo", "remember", "_private", "pick_separator", "add"]
    report, rec = run(tmp_path, functions=everything_but_failing)
    reasons = report.skipped
    assert reasons["numbers"] == "is a generator"
    assert reasons["total"] == "takes *values"
    assert "callback" in reasons["apply"]
    assert "environment" in reasons["home"]
    assert "clock" in reasons["now"]
    assert "module state" in reasons["memo"]
    assert "mutable default" in reasons["remember"]
    assert reasons["_private"] == "is not an exported function of the unit"
    assert "_private" not in {c.fn for c in rec.cases}
    assert "pick_separator" not in reasons, "a read-only module table must not block a function"


def test_timeout_is_recorded_and_recording_continues(tmp_path):
    _, rec = run(tmp_path, functions=["hang"], count=20, timeout=0.5)
    hang = cases_of(rec, "hang")
    assert any(c.timeout and c.args == [7] for c in hang)
    assert any(c.has_ok for c in hang), "calls after a timeout must still be recorded"


def test_unencodable_result_fails_and_writes_nothing(tmp_path):
    with pytest.raises(RecordFailed, match="could not be recorded; nothing was written"):
        record(FIXTURE, tmp_path / "rec", functions=["make_object"], count=5)
    assert not (tmp_path / "rec" / CASES_FILE).exists()


def test_failed_record_keeps_the_previous_recording(tmp_path):
    out = tmp_path / "rec"
    record(FIXTURE, out, functions=["add"], count=5)
    before = (out / CASES_FILE).read_bytes()
    with pytest.raises(RecordFailed):
        record(FIXTURE, out, functions=["make_object"], count=5)
    assert (out / CASES_FILE).read_bytes() == before


def test_inputs_are_recorded(tmp_path):
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text(json.dumps({"fn": "slugify", "args": ["Real Title Here"], "kwargs": {"max_length": 4}}) + "\n")
    _, rec = run(tmp_path, functions=["slugify"], inputs=inputs)
    mine = [c for c in rec.cases if c.src == "inputs"]
    assert len(mine) == 1 and mine[0].ok == "real"


def test_inputs_for_unknown_function_fail(tmp_path):
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text(json.dumps({"fn": "numbers", "args": [3]}) + "\n")
    with pytest.raises(RecordFailed, match="numbers is a generator"):
        run(tmp_path, functions=["slugify", "numbers"], inputs=inputs)


def test_fingerprint_covers_the_import_closure(tmp_path):
    _, rec = run(tmp_path, functions=["slugify"])
    assert set(rec.fingerprint["files"]) == {"textkit.py", "helpers.py"}
    assert rec.fingerprint["python"] and rec.fingerprint["locale"]


def test_secret_values_are_never_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_API_TOKEN", "hello-world")  # one of the generated strings
    with pytest.raises(RecordFailed, match="secret"):
        run(tmp_path, functions=["slugify"], count=64)


def test_large_tolerance_needs_its_own_flag(tmp_path):
    with pytest.raises(RecordFailed, match="allow-large-tolerance"):
        run(tmp_path, functions=["add"], float_tolerance=1e-3)
    _, rec = run(tmp_path, functions=["add"], float_tolerance=1e-3, allow_large_tolerance=True)
    assert rec.settings["float_tolerance"] == 1e-3


def test_mostly_raising_function_warns(tmp_path):
    report, _ = run(tmp_path, functions=["parse_int", "add"])
    assert any(w.startswith("parse_int raised in") for w in report.warnings)
    assert not any(w.startswith("add raised") for w in report.warnings)


def test_whole_unit_fails_when_one_function_cannot_be_recorded(tmp_path):
    with pytest.raises(RecordFailed, match="make_object"):
        record(FIXTURE, tmp_path / "all", count=3, timeout=0.5)


# Type inference ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("def f(x):\n    return x * 2 + 1\n", "number"),
        ("def f(x):\n    return int(x)\n", "unknown"),
        ("def f(x):\n    return x.lower()\n", "unknown"),
        ("def f(x):\n    return x * 'ab'\n", "unknown"),
        ("def f(x):\n    return float(x) + 1\n", "unknown"),
    ],
)
def test_inference_only_says_number_for_arithmetic(tmp_path, body, expected, monkeypatch):
    path = tmp_path / "m.py"
    path.write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))
    import importlib
    import inspect

    mod = importlib.import_module("m")
    importlib.reload(mod)
    assert generate.infer_shape(mod.f, inspect.signature(mod.f).parameters["x"]) == expected
