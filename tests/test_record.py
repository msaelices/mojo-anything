import json
import os
import shutil
import textwrap
from pathlib import Path

import pytest

from mojo_anything import generate
from mojo_anything.cases import CASES_FILE, SIDECAR_FILE, read_recording
from mojo_anything.record import RecordFailed, record
from mojo_anything.verify import Stale, verify

FIXTURES = Path(__file__).parent / "fixtures" / "textkit"
FIXTURE = str(FIXTURES / "textkit.py")
TRAPS = str(FIXTURES / "traps.py")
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
    assert any(len(c.args) == 2 and "max_length" not in c.kwargs for c in slug), "max_length was never left out on its own"


def test_unhinted_numbers_get_ints_too(tmp_path):
    _, rec = run(tmp_path, functions=["add"])
    types_seen = {type(a) for c in rec.cases for a in c.args}
    assert {int, float} <= types_seen


def test_unrecordable_functions_are_left_out_with_a_reason(tmp_path):
    everything_but_failing = ["numbers", "total", "apply", "home", "now", "memo", "remember", "_private", "pick_separator", "add"]
    report, rec = run(tmp_path, functions=everything_but_failing, require_named=False)
    reasons = report.skipped
    assert reasons["numbers"] == "is a generator"
    assert reasons["total"] == "takes *values"
    assert "callback" in reasons["apply"]
    assert "environment" in reasons["home"]
    assert "clock" in reasons["now"]
    assert "module state" in reasons["memo"]
    assert "mutable default" in reasons["remember"]
    # A private function named with --fn is recorded like a public one (#49).
    assert "_private" not in reasons and "_private" in {c.fn for c in rec.cases}
    assert "pick_separator" not in reasons, "a read-only module table must not block a function"


def test_timeout_is_recorded_and_recording_continues(tmp_path):
    _, rec = run(tmp_path, functions=["hang"], count=20, timeout=0.5)
    hang = cases_of(rec, "hang")
    assert any(c.timeout and c.args == [7] for c in hang)
    assert any(c.has_ok for c in hang), "calls after a timeout must still be recorded"


def test_a_named_function_whose_results_cannot_be_held_fails_and_writes_nothing(tmp_path):
    with pytest.raises(RecordFailed, match="make_object no call returned with an outcome record can hold: returned a value record cannot hold"):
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
        run(tmp_path, functions=["slugify", "numbers"], inputs=inputs, require_named=False)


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


def test_a_function_whose_results_cannot_be_held_is_left_out_of_the_whole_unit(tmp_path):
    report = record(FIXTURE, tmp_path / "all", count=3, timeout=0.5)
    assert report.skipped["make_object"].startswith("no call returned with an outcome record can hold: returned a value record cannot hold")
    assert "make_object" not in read_recording(tmp_path / "all").unit["functions"]


LEFT_OUT = Path(__file__).parent / "fixtures" / "record_left_out"


def test_a_function_returning_an_instance_is_left_out_and_the_rest_recorded(tmp_path):
    # #173: analyze leaves square_of out (it builds a hierarchy's instance); record did not, and
    # failed the whole unit on it.
    report = record(str(LEFT_OUT / "shapes.py"), tmp_path / "rec", count=10)
    assert report.skipped["square_of"] == "no call returned with an outcome record can hold: returned a value record cannot hold: cannot record a value of type Square"
    rec = read_recording(tmp_path / "rec")
    assert rec.unit["functions"] == ["double"]
    assert set(rec.unit["classes"]) == {"Shape", "Square"}
    assert "square_of" not in {c.fn for c in rec.cases}


def test_a_function_that_raises_or_returns_an_instance_is_left_out_too(tmp_path):
    # Its raising calls could be recorded, but a recording of only those would check nothing else.
    report = record(str(LEFT_OUT / "raising.py"), tmp_path / "rec", count=20)
    assert report.skipped["checked_square"].startswith("no call returned with an outcome record can hold: returned a value")
    assert "checked_square" not in {c.fn for c in read_recording(tmp_path / "rec").cases}


def test_a_function_left_out_for_its_results_fails_when_named(tmp_path):
    with pytest.raises(RecordFailed, match="cannot record the functions asked for: square_of no call returned with an outcome"):
        record(str(LEFT_OUT / "shapes.py"), tmp_path / "rec", functions=["double", "square_of"], count=10)
    assert not (tmp_path / "rec" / CASES_FILE).exists()


def test_a_function_left_out_for_its_results_fails_when_given_inputs(tmp_path):
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text(json.dumps({"fn": "square_of", "args": [2.0], "kwargs": {}}) + "\n")
    with pytest.raises(RecordFailed, match="could not be recorded; nothing was written"):
        record(str(LEFT_OUT / "shapes.py"), tmp_path / "rec", count=10, inputs=inputs)


def test_a_function_leaving_an_argument_record_cannot_hold_is_left_out(tmp_path):
    unit = _unit(tmp_path, """\
        def double(x: float) -> float:
            return 2 * x

        def push(xs: list[int]) -> None:
            xs.append(object())
        """)
    report = record(unit, tmp_path / "rec", count=10)
    assert report.skipped["push"].startswith("no call returned with an outcome record can hold: left an argument record cannot hold")
    assert {c.fn for c in read_recording(tmp_path / "rec").cases} == {"double"}


def test_a_call_dropped_for_another_reason_fails_the_whole_unit(tmp_path):
    # Returning the list it was given is a gap to report, not a function to leave out.
    unit = _unit(tmp_path, """\
        def double(x: float) -> float:
            return 2 * x

        def same(xs: list[int]) -> list[int]:
            return xs
        """)
    with pytest.raises(RecordFailed, match=r"calls could not be recorded; nothing was written:\n  same.*argument itself"):
        record(unit, tmp_path / "rec", count=10)


def test_test_calls_to_a_function_left_out_for_its_results_are_counted(tmp_path):
    unit = _unit(tmp_path, """\
        def double(x: float) -> float:
            return 2 * x

        def boxed(x: float):
            return object()
        """)
    suite = tmp_path / "test_unit.py"
    suite.write_text("from unit import boxed, double\n\n\ndef test_both():\n    assert double(1.0) == 2.0\n    assert boxed(1.0) and boxed(2.0)\n")
    report = record(unit, tmp_path / "rec", count=0, from_tests=[str(suite)])
    assert "boxed" in report.skipped
    assert report.tests["left_out"] == 2
    assert read_recording(tmp_path / "rec").unit["from_tests"]["left_out"] == 2


def test_a_function_holding_some_results_and_not_others_still_fails(tmp_path):
    with pytest.raises(RecordFailed, match=r"calls could not be recorded; nothing was written:\n  box_or_value"):
        record(str(LEFT_OUT / "mixed.py"), tmp_path / "rec", count=20)
    assert not (tmp_path / "rec" / CASES_FILE).exists()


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


# Traps found in review -----------------------------------------------------------------------


def traps(tmp_path, *functions, **kw):
    report = record(TRAPS, tmp_path / "traps", functions=list(functions), count=kw.pop("count", 12), **kw)
    return report, read_recording(tmp_path / "traps")


@pytest.mark.parametrize(
    ("fn", "reason"),
    [
        ("home_via_name", "environment (environ)"),
        ("env_via_helper", "environment (os.environ) (through _helper_env)"),
        ("env_via_sibling", "environment (os.environ) (through home)"),
        ("env_via_cached_helper", "environment (os.environ) (through _cached_home)"),
        ("year", "clock or random (datetime.now)"),
        ("today_text", "clock or random (date.today)"),
        ("where", "environment (os.getcwd)"),
        ("tilde", "environment (os.path.expanduser)"),
        ("clock_via_name", "clock or random (time)"),
        ("user_name", "machine or the user (getpass.getuser)"),
        ("host", "machine or the user (platform.node)"),
        ("uid", "environment (os.getuid)"),
        ("computed_lookup", "computed name"),
        ("via_static_method", "environment (os.environ) (through Cfg.user)"),
        ("via_instance_method", "environment (os.environ) (through _Settings.lang)"),
        ("outside", "reads a file outside the unit's folder"),
        ("clock_via_helper", "--pin-clock is not available yet (through _helper_clock)"),
    ],
)
def test_statically_detected_traps(tmp_path, fn, reason):
    report, _ = record_leaving_out(tmp_path, fn, 12)
    assert reason in report.skipped[fn]


@pytest.mark.parametrize("fn", ["via_method", "via_count", "toggle"])
@pytest.mark.parametrize("count", [12, 17])
def test_order_or_time_dependent_functions_are_left_out_by_the_double_run(tmp_path, fn, count):
    report, rec = record_leaving_out(tmp_path, fn, count)
    assert "different results" in report.skipped[fn]
    assert fn not in {c.fn for c in rec.cases}


def record_leaving_out(tmp_path, fn, count):
    """Record `fn` along with `same`, letting `fn` be left out (the CLI always refuses that)."""
    report = record(TRAPS, tmp_path / "traps", functions=[fn, "same"], count=count, require_named=False)
    return report, read_recording(tmp_path / "traps")


def test_named_function_that_is_left_out_fails(tmp_path):
    with pytest.raises(RecordFailed, match="cannot record the functions asked for: home_via_name reads the environment"):
        traps(tmp_path, "home_via_name")


def test_sleeping_is_not_reading_the_clock(tmp_path):
    report, rec = traps(tmp_path, "naps", count=4)
    assert report.per_fn["naps"]["ok"] == 4


def test_call_close_to_the_timeout_gets_its_own_reason(tmp_path):
    import shutil

    unit = tmp_path / "unit"
    shutil.copytree(FIXTURES, unit, ignore=shutil.ignore_patterns("__pycache__", "*.marker"))
    report = record(str(unit / "traps.py"), tmp_path / "t", functions=["slowish", "same"], count=1, timeout=1.0, require_named=False)
    assert "close to --timeout" in report.skipped["slowish"]


def test_function_that_always_times_out_fails(tmp_path):
    with pytest.raises(RecordFailed, match="every call to warm timed out"):
        traps(tmp_path, "warm", count=3, timeout=0.5)


def test_recorder_failure_is_not_recorded_as_a_crash(tmp_path):
    with pytest.raises(RecordFailed, match="bug in mojo-anything"):
        traps(tmp_path, "selfref", count=2)


def test_slow_import_has_its_own_deadline(tmp_path):
    out = tmp_path / "slow"
    report = record(str(FIXTURES / "slow_import.py"), out, count=3, timeout=1.0)
    assert report.per_fn["f"]["ok"] == 3
    with pytest.raises(RecordFailed, match="could not import"):
        record(str(FIXTURES / "slow_import.py"), out, count=3, timeout=1.0, load_timeout=1.0)


def test_the_original_cannot_read_the_recorders_stdin(tmp_path):
    import subprocess
    import sys

    out = tmp_path / "stdin"
    code = f"from mojo_anything.record import main; raise SystemExit(main([{TRAPS!r}, '--out', {str(out)!r}, '--fn', 'read_stdin', '--cases', '2']))"
    subprocess.run([sys.executable, "-c", code], input=b"PARENT-STDIN-DATA", check=True, cwd=Path(__file__).parent.parent)
    assert all(c.ok == b"" for c in read_recording(out).cases)


def test_lazy_imports_are_fingerprinted(tmp_path):
    _, rec = traps(tmp_path, "lazy")
    assert {"traps.py", "lazy_dep.py", "lazy_helper_marker.py"} <= set(rec.fingerprint["files"])


def test_a_module_that_could_not_be_imported_and_appears_later_makes_the_recording_stale(tmp_path):
    unit = tmp_path / "unit"
    shutil.copytree(Path(TRAPS).parent, unit, ignore=shutil.ignore_patterns("__pycache__"))
    target = str(unit / "traps.py")
    record(target, tmp_path / "rec", functions=["maybe_fast"], count=3)
    assert read_recording(tmp_path / "rec").fingerprint["files"]["?fastpath_optional"] == "absent"
    verify(tmp_path / "rec", target)
    (unit / "fastpath_optional.py").write_text("def g(x):\n    return x * 100\n")
    with pytest.raises(Stale, match=r"\?fastpath_optional changed"):
        verify(tmp_path / "rec", target)


def test_the_import_system_listing_a_folder_is_not_the_call_reading_it(tmp_path):
    report, rec = traps(tmp_path, "lazy_fresh", count=3)
    assert "lazy_fresh" not in report.skipped
    assert "lazy_dep.py" in rec.fingerprint["files"]
    assert "./" not in rec.fingerprint["files"]


def test_recording_holds_no_absolute_paths(tmp_path):
    run(tmp_path, functions=["slugify"])
    text = (tmp_path / "rec" / SIDECAR_FILE).read_text()
    assert str(Path.home()) not in text and str(Path(__file__).parent) not in text


def test_escaped_secret_is_still_found(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_TOKEN", '"quoted"')
    with pytest.raises(RecordFailed, match="secret"):
        run(tmp_path, functions=["shout"], count=64)


@pytest.mark.parametrize(
    "line",
    [
        {"fn": "add", "arg": [1, 2]},
        {"fn": "slugify", "args": [], "kwargs": {"text": "x", "nope": 1}},
        {"fn": "slugify", "args": ["x", "-", 3]},
    ],
)
def test_bad_inputs_lines_are_refused(tmp_path, line):
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text(json.dumps(line) + "\n")
    with pytest.raises(RecordFailed):
        run(tmp_path, functions=["slugify", "add"], inputs=inputs)


def test_parameters_of_the_same_type_sometimes_get_equal_values(tmp_path):
    _, rec = traps(tmp_path, "same", count=64)
    assert sum(1 for c in rec.cases if c.args[0] == c.args[1]) >= 4


def test_unknown_parameters_reach_every_edge_int():
    from mojo_anything.generate import EDGE_INTS, Generator, MIXED

    gen = Generator(0)
    seen = {gen.value("unknown", i, 0) for i in range(64) if MIXED[i % len(MIXED)] == "int"}
    assert len(seen & set(EDGE_INTS)) >= 10


def test_data_files_the_calls_read_are_fingerprinted(tmp_path):
    _, rec = traps(tmp_path, "data", count=3)
    assert "data.txt" in rec.fingerprint["files"]


def test_folders_the_calls_list_are_fingerprinted(tmp_path):
    _, rec = traps(tmp_path, "listing", count=3)
    assert "./" in rec.fingerprint["files"]


# --from-tests ---------------------------------------------------------------------------------

SUITE = str(FIXTURES.parent / "suite" / "test_textkit.py")
MATH_SUITE = str(FIXTURES.parent / "suite" / "test_mathkit.py")
MATHKIT = str(FIXTURES / "mathkit.py")


def from_tests(tmp_path, *pytest_args, **kw):
    kw.setdefault("functions", ["slugify", "add", "divide"])
    kw.setdefault("count", 0)
    report = record(FIXTURE, tmp_path / "rec", from_tests=list(pytest_args or [SUITE]), **kw)
    return report, read_recording(tmp_path / "rec")


def test_the_suites_calls_are_recorded_as_tests(tmp_path):
    report, rec = from_tests(tmp_path)
    tests = [c for c in rec.cases if c.src == "tests"]
    assert len(tests) == len(rec.cases)
    assert any(c.fn == "slugify" and c.args == ["Hello World"] and c.kwargs == {"sep": "_"} for c in tests)
    assert any(c.fn == "divide" and c.args == [6, 3] and c.ok == 2.0 for c in tests), "a call through the module object"
    assert any(c.fn == "divide" and c.err == {"type": "ZeroDivisionError", "message": "division by zero"} for c in tests)
    assert report.tests["kept"] == len(tests)


def test_an_explicit_none_is_kept_apart_from_an_omitted_argument(tmp_path):
    _, rec = from_tests(tmp_path)
    slugs = [c for c in rec.cases if c.fn == "slugify" and c.args == ["Hello World"]]
    assert {"max_length": None} in [c.kwargs for c in slugs]
    assert {} in [c.kwargs for c in slugs]


def test_calls_that_cannot_be_recorded_are_counted_by_reason(tmp_path):
    report, _ = from_tests(tmp_path)
    skipped = report.tests["skipped"]
    assert skipped == {
        "a callable (a callback or a mock)": 1,
        "an open file": 1,
        "an argument nested too deeply or containing itself": 1,
        "a value of type object": 1,
    }
    assert "not recorded: 1 calls with an open file" in report.text()


def test_calls_are_sampled_across_the_whole_run(tmp_path):
    report, rec = from_tests(tmp_path, functions=["add"], test_calls=100)
    adds = [c.args[0] for c in rec.cases if c.fn == "add" and isinstance(c.args[0], int)]
    assert len(adds) == 100
    assert report.tests["distinct"]["add"] == 5000
    assert max(adds) > 2500, "only the first calls were kept"
    # The same seed keeps the same sample.
    _, again = from_tests(tmp_path / "again", functions=["add"], test_calls=100)
    assert [c.to_json() for c in again.cases] == [c.to_json() for c in rec.cases]


def test_generated_cases_and_test_calls_go_together(tmp_path):
    _, rec = from_tests(tmp_path, functions=["divide"], count=10)
    assert {c.src for c in rec.cases} == {"generated", "tests"}


def test_the_original_is_left_untouched(tmp_path):
    import hashlib
    import shutil

    project = tmp_path / "project"
    shutil.copytree(FIXTURES, project / "textkit", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(FIXTURES.parent / "suite", project / "suite", ignore=shutil.ignore_patterns("__pycache__"))

    def tree():
        return {str(p.relative_to(project)): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None for p in project.rglob("*")}

    (project / "pytest.ini").write_text("[pytest]\n")  # the project's own root, as in real use
    before = tree()
    record(str(project / "textkit" / "textkit.py"), tmp_path / "rec", functions=["add"], count=3, from_tests=[str(project / "suite")])
    assert tree() == before


def test_a_run_that_collects_no_tests_fails(tmp_path):
    with pytest.raises(RecordFailed, match="collected no tests"):
        from_tests(tmp_path, SUITE, "-k", "no_such_test")


def test_failing_tests_warn(tmp_path):
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "conftest.py").write_text((FIXTURES.parent / "suite" / "conftest.py").read_text().replace("parent.parent", f"parent.parent.parent / {str(FIXTURES.parent)!r}"))
    (suite / "test_bad.py").write_text("from textkit import add\n\n\ndef test_bad():\n    assert add(1, 1) == 3\n")
    report, rec = from_tests(tmp_path, str(suite), functions=["add"])
    assert any("tests fail" in w for w in report.warnings)
    assert [c.ok for c in rec.cases] == [2]


def test_cases_zero_needs_another_source(tmp_path):
    with pytest.raises(RecordFailed, match="--cases must be positive"):
        record(FIXTURE, tmp_path / "rec", functions=["add"], count=0)


def test_a_name_bound_in_a_conftest_is_seen(tmp_path):
    _, rec = from_tests(tmp_path, functions=["divide"])
    assert any(c.args == [9, 3] and c.src == "tests" for c in rec.cases)


def test_recursion_is_unchanged_and_only_the_tests_calls_are_kept(tmp_path):
    report = record(MATHKIT, tmp_path / "rec", functions=["depth", "fib"], count=0, from_tests=[MATH_SUITE], timeout=2.0)
    assert not any("tests fail" in w for w in report.warnings), report.warnings
    rec = read_recording(tmp_path / "rec")
    assert sorted((c.fn, c.args[0]) for c in rec.cases) == [("depth", 700), ("fib", 10)]


def test_the_sample_does_not_depend_on_hash_randomization(tmp_path):
    def sample(name):
        record(MATHKIT, tmp_path / name, functions=["ident"], count=0, test_calls=20, from_tests=[MATH_SUITE])
        return (tmp_path / name / CASES_FILE).read_bytes()

    assert sample("a") == sample("b") == sample("c")


def test_the_unit_imported_twice_fails(tmp_path):
    with pytest.raises(RecordFailed, match="also import the unit as pkg_textkit"):
        from_tests(tmp_path, str(FIXTURES.parent / "suite" / "check_copy.py"), functions=["add"])


def test_a_function_the_tests_never_call_is_left_out_and_named_ones_fail(tmp_path):
    report, rec = from_tests(tmp_path, SUITE, functions=["divide", "shout"], require_named=False)
    assert "no generated, test or input call" in report.skipped["shout"]
    with pytest.raises(RecordFailed, match="shout has no cases"):
        from_tests(tmp_path / "named", SUITE, functions=["divide", "shout"])


def test_a_timed_out_test_run_leaves_nothing_running(tmp_path):
    import subprocess

    with pytest.raises(RecordFailed, match="longer than 3"):
        from_tests(tmp_path, str(FIXTURES.parent / "suite" / "check_hang.py"), functions=["add"], tests_timeout=3)
    import time

    # Killed processes take a moment to be reaped by init.
    deadline = time.monotonic() + 5
    while subprocess.run(["pgrep", "-f", "^sleep 31.5$"], capture_output=True).returncode == 0:
        assert time.monotonic() < deadline, "the process the tests started is still running"
        time.sleep(0.1)


def test_the_cli_takes_pytest_options_and_stores_portable_paths(tmp_path):
    import subprocess
    import sys

    out = tmp_path / "cli"
    root = Path(__file__).parent.parent
    suite = Path(SUITE).relative_to(root)
    run = subprocess.run(
        [sys.executable, "-m", "mojo_anything.record", FIXTURE, "--out", str(out), "--fn", "slugify", "--cases", "0",
         "--from-tests", f"{suite} -k test_slugify"],
        cwd=root, capture_output=True, text=True,
    )
    assert run.returncode == 0, run.stderr
    rec = read_recording(out)
    assert {c.fn for c in rec.cases} == {"slugify"}
    assert rec.unit["from_tests"]["command"] == [str(suite), "-k", "test_slugify"]


def test_generated_strings_hold_code_points_that_share_their_low_16_bits():
    """A port that keeps 16 bits of each code point must differ on some generated call of a
    two-string function: some call puts, in its two arguments, two code points with the same low
    16 bits (#54; the old alphabet never did)."""
    from mojo_anything.generate import calls_for

    def f(a: str, b: str) -> int:
        return 0

    for seed in range(5):
        calls = calls_for(f, 200, seed)
        assert any({ord(c) & 0xFFFF for c in a} & {ord(c) & 0xFFFF for c in b} and set(a) != set(b)
                   and any(ord(x) != ord(y) and ord(x) & 0xFFFF == ord(y) & 0xFFFF for x in a for y in b)
                   for (a, b), _ in calls), seed


# ---------------------------------------------------------------------------------------------
# Classes (docs/classes.md, #64)
# ---------------------------------------------------------------------------------------------


def test_a_class_is_recorded_with_its_state_before_and_after_each_call(tmp_path):
    from mojo_anything.cases import SCHEMA_CLASSES, read_recording

    out = tmp_path / "rec"
    record(str(Path(__file__).parent / "fixtures" / "analyze" / "stack.py"), out, functions=["Stack"], count=40)
    rec = read_recording(out)
    assert json.loads((out / "recording.json").read_text())["schema"] == SCHEMA_CLASSES
    assert rec.unit["classes"] == {"Stack": {"qualname": "stack.Stack", "fields": ["items"]}}
    pushes = [c for c in rec.cases if c.fn == "Stack.push" and c.has_ok]
    assert pushes and all(c.self_after["items"] == c.self_["items"] + c.args for c in pushes)
    assert any(c.fn == "Stack.pop" and c.has_ok for c in rec.cases)  # some states were not empty


def _unit(tmp_path, text):
    unit = tmp_path / "unit.py"
    unit.write_text(textwrap.dedent(text))
    return str(unit)


def test_a_class_whose_state_is_not_in_its_fields_is_refused(tmp_path):
    unit = _unit(tmp_path, """\
        class Tally:
            def __init__(self):
                self.n = 0
                self.key = 0

            def add(self, x: int) -> int:
                self.n += 1
                Tally.seen[id(self)] = Tally.seen.get(id(self), 0) + x  # kept outside the fields
                return Tally.seen[id(self)]


        Tally.seen = {}
        """)
    with pytest.raises(RecordFailed, match="Tally.add changes a class attribute or a module global"):
        record(unit, tmp_path / "rec", functions=["Tally"], count=20)


def test_a_field_holding_a_list_of_lists_is_recorded(tmp_path):
    unit = _unit(tmp_path, """\
        class Grid:
            def __init__(self, n: int):
                self.rows = [[0] * 2 for _ in range(abs(n) % 3 + 1)]
                self.cube = [[[n, 0]], [[0]]]

            def width(self) -> int:
                return len(self.rows[0])
        """)
    record(unit, tmp_path / "rec", functions=["Grid"], count=20)


@pytest.mark.parametrize(("rows", "why"), [
    ("[[0] * 2] * 2", "holds no row twice"),  # one row object, twice
    ("[[0, [1]]]", "list of such lists"),  # a row that is neither values nor rows
    ("[[[list(range(2))]]]", "three levels at most"),  # four levels: a port's type stops at three
])
def test_a_field_whose_rows_a_state_cannot_hold_is_refused(tmp_path, rows, why):
    unit = _unit(tmp_path, f"""\
        class Grid:
            def __init__(self, n: int):
                self.rows = {rows}

            def width(self) -> int:
                return len(self.rows[0])
        """)
    with pytest.raises(RecordFailed, match=why):
        record(unit, tmp_path / "rec", functions=["Grid"], count=20)


def test_a_row_of_a_field_returned_to_the_caller_is_refused(tmp_path):
    unit = _unit(tmp_path, """\
        class Grid:
            def __init__(self, n: int):
                self.rows = [[0] * 2 for _ in range(abs(n) % 3 + 1)]

            def first(self) -> list[int]:
                return self.rows[0]
        """)
    with pytest.raises(RecordFailed, match="also an argument or the result"):
        record(unit, tmp_path / "rec", functions=["Grid"], count=20)


@pytest.mark.parametrize(("body", "why"), [
    ("return [[0] * 2] * len(g)", "the same list twice inside its result"),
    ("return sorted(g)", "also inside an argument"),
    ("return g[0] if g else []", "also inside an argument"),
    ("return g", "returned its list argument itself"),
])
def test_a_result_sharing_a_row_is_refused(tmp_path, body, why):
    unit = _unit(tmp_path, f"""\
        def f(g: list[list[int]]) -> list:
            {body}
        """)
    with pytest.raises(RecordFailed, match=why):
        record(unit, tmp_path / "rec", count=20)


@pytest.mark.parametrize(("ret", "body", "why"), [
    ("dict[str, list[int]]", 'return {"a": xs}', "one of its list, bytearray or array arguments inside its result"),
    ("tuple[list[int], int]", "return (xs, 1)", "one of its list, bytearray or array arguments inside its result"),
    ("dict[str, list[int]]", 'return {"a": [xs[0]] if xs else []}', None),  # a list of its own
])
def test_a_list_argument_inside_a_result_is_refused(tmp_path, ret, body, why):
    unit = _unit(tmp_path, f"""\
        def f(xs: list[int]) -> {ret}:
            {body}
        """)
    _record_or_refuse(unit, tmp_path, why)


@pytest.mark.parametrize(("body", "why"), [
    ("return buf.append(1) or buf", "returned its bytearray argument itself"),
    ("return (buf, 1)", "one of its list, bytearray or array arguments inside its result"),
    ("return bytearray(buf)", None),  # a bytearray of its own
    ("b = bytearray(buf)\n            return (b, b)", None),  # a result's bytearray is the port's own object, twice too
])
def test_a_bytearray_argument_returned_is_refused(tmp_path, body, why):
    unit = _unit(tmp_path, f"""\
        def f(buf: bytearray) -> object:
            {body}
        """)
    _record_or_refuse(unit, tmp_path, why)


@pytest.mark.parametrize("unit", [
    "def f(x) -> dict:\n    return {'value': x}",  # untyped: the port gets the caller's object
    "def f(xs: list) -> dict:\n    return {'value': xs}",  # a bare list stays PythonObject
    "def f(x) -> tuple:\n    return (x, 1)",
    "def f(d: dict[str, list[int]]) -> dict:\n    return {'a': d.get('a', [])}",  # a dict is the caller's
    "class Box:\n    def __init__(self, n: int) -> None:\n        self.n: int = n\n\n    def wrap(self, x) -> dict:\n        return {'v': x}",
])
def test_an_argument_the_port_shares_may_be_inside_a_result(tmp_path, unit):
    path = tmp_path / "unit.py"
    path.write_text(unit + "\n")
    record(str(path), tmp_path / "rec", count=20)


def _record_or_refuse(unit, tmp_path, why):
    if why is None:
        record(unit, tmp_path / "rec", count=20)
    else:
        with pytest.raises(RecordFailed, match=why):
            record(unit, tmp_path / "rec", count=20)


def test_a_frozenset_parameter_is_drawn_as_a_frozenset(tmp_path):
    """A caller's frozenset hashes; a set drawn in its place would raise where the caller's never does."""
    unit = _unit(tmp_path, """\
        def h(s: frozenset[int]) -> int:
            return len({s: 1}) + sum(s)
        """)
    record(unit, tmp_path / "rec", count=30)
    lines = [json.loads(ln) for ln in (tmp_path / "rec" / CASES_FILE).read_text().splitlines() if ln.strip()]
    cases = [c for c in lines if c.get("fn") == "h"]
    assert cases and all("err" not in c and "$frozenset" in json.dumps(c["args"]) for c in cases), cases[:3]


def test_a_row_shared_by_two_fields_is_refused(tmp_path):
    unit = _unit(tmp_path, """\
        class Board:
            def __init__(self, n: int):
                self.a = [[0] * 2 for _ in range(abs(n) % 3 + 1)]
                self.b = [self.a[0]]

            def width(self) -> int:
                return len(self.a[0])
        """)
    with pytest.raises(RecordFailed, match="no row twice"):
        record(unit, tmp_path / "rec", functions=["Board"], count=20)


def test_a_flat_list_field_that_is_a_row_of_another_is_refused():
    """analyze refuses the source that would do it; record checks the state too."""
    from mojo_anything import _classes_worker as cw

    row = [0, 0]
    for order in (["a", "b"], ["b", "a"]):
        fields, rows = {"a": [row, [1, 1]], "b": row}, set()
        with pytest.raises(cw.SharesRows):
            for name in order:
                cw.check_field(dict, name, fields[name], "container", rows)


def test_state_kept_in_a_file_is_caught_by_the_call_on_a_rebuilt_instance(tmp_path):
    unit = _unit(tmp_path, """\
        from pathlib import Path

        LOG = Path(__file__).parent / "log.txt"


        class Log:
            def __init__(self):
                self.n = 0
                LOG.write_text("")

            def put(self, x: int) -> None:
                self.n += 1
                with open(LOG, "a") as f:
                    f.write("x\\n")

            def total(self) -> int:
                return len(LOG.read_text().splitlines())
        """)
    with pytest.raises(RecordFailed, match="Log"):
        record(unit, tmp_path / "rec", functions=["Log"], count=40)


def test_parameters_hinted_with_classes_of_the_unit_get_real_instances(tmp_path):
    unit = _unit(tmp_path, """\
        class A:
            def __init__(self, x: int):
                self.x = x


        class B:
            def __init__(self, y: int):
                self.y = y

            def dot(self, other: "B") -> int:
                return self.y * other.y

            def with_a(self, a: A) -> int:
                return self.y + a.x
        """)
    out = tmp_path / "rec"
    record(unit, out, functions=["A", "B"], count=40)
    rec = read_recording(out)
    dots = [c for c in rec.cases if c.fn == "B.dot"]
    assert dots and all(c.has_ok for c in dots)  # never None in place of an instance
    assert any(c.fn == "B.with_a" and c.has_ok for c in rec.cases)


def test_a_partner_that_cannot_be_built_leaves_the_step_out(tmp_path):
    unit = _unit(tmp_path, """\
        class P:
            def __init__(self, x: int):
                if x < 0:
                    raise ValueError("negative")
                self.x = x

            def __add__(self, other):
                return P(self.x + other.x)
        """)
    out = tmp_path / "rec"
    record(unit, out, functions=["P"], count=40)
    adds = [c for c in read_recording(out).cases if c.fn == "P.__add__"]
    assert adds and not any(c.err for c in adds)


def test_an_instance_handed_out_inside_another_value_is_refused(tmp_path):
    unit = _unit(tmp_path, """\
        class Node:
            def __init__(self, v: int):
                self.v = v

            def pair(self) -> list:
                return [self, self.v]
        """)
    with pytest.raises(RecordFailed, match="hands its instance out inside another value"):
        record(unit, tmp_path / "rec", functions=["Node"], count=40)


def test_a_file_a_method_reads_is_fingerprinted(tmp_path):
    (tmp_path / "data.txt").write_text("hello")
    unit = _unit(tmp_path, """\
        from pathlib import Path

        HERE = Path(__file__).parent


        class Reader:
            def __init__(self):
                self.n = 0

            def read(self) -> str:
                return (HERE / "data.txt").read_text()
        """)
    out = tmp_path / "rec"
    record(unit, out, functions=["Reader"], count=20)
    assert "data.txt" in read_recording(out).fingerprint["files"]


@pytest.mark.parametrize("code", [
    "def f(xs: list[int]) -> list[int]:\n    return xs\n",
    "def f(xs: list[int]) -> list[int]:\n    xs.sort()\n    return xs\n",
    "def f(n: int, *, xs: list[int]) -> list[int]:\n    return xs\n",
    "class C:\n    def __init__(self) -> None:\n        self.n = 0\n\n    def m(self, xs: list[int]) -> list[int]:\n        return xs\n",
    # an instance parameter beside it: the struct's, not a reason to judge nothing copied
    "class C:\n    def __init__(self) -> None:\n        self.n = 0\n\n    def m(self, o: \"C\", xs: list[int]) -> list[int]:\n        return xs\n",
])
def test_a_function_returning_its_own_list_argument_is_refused(tmp_path, code):
    """The original returns the caller's list; a port gets a copy of a `List` parameter and
    returns that, so a caller who changes one later would see them come apart, which no recorded
    value shows (#95)."""
    unit = tmp_path / "same.py"
    unit.write_text(code)
    with pytest.raises(RecordFailed, match="returned its list argument itself"):
        record(str(unit), tmp_path / "rec", count=20)


def test_an_argument_the_port_gets_as_the_callers_own_object_may_be_returned(tmp_path):
    """A copy, an immutable value, and what bridge passes through as PythonObject (a dict, a set,
    a list of tuples, an untyped parameter) reach the caller as the original's do."""
    unit = tmp_path / "copy.py"
    unit.write_text("def f(xs: list[int]) -> list[int]:\n    return list(xs)\n\n\n"
                    "def g(t: tuple[int, ...]) -> tuple[int, ...]:\n    return t\n\n\n"
                    "def h(d: dict[str, int]) -> dict[str, int]:\n    return d\n\n\n"
                    "def k(ps: list[tuple[int, int]]) -> list[tuple[int, int]]:\n    return ps\n\n\n"
                    "def u(xs):\n    return xs\n")
    record(str(unit), tmp_path / "rec", count=20, inputs=None)


# ---------------------------------------------------------------------------------------------
# Class hierarchies (docs/hierarchies.md, #85)
# ---------------------------------------------------------------------------------------------


def test_a_hierarchy_is_recorded_whole_each_call_under_the_class_it_is_made_on(tmp_path):
    from mojo_anything.cases import SCHEMA_HIERARCHIES, read_recording

    out = tmp_path / "rec"
    record(str(Path(__file__).parent / "fixtures" / "analyze" / "expr_hierarchy.py"), out, functions=["Neg"], count=40)
    rec = read_recording(out)
    assert json.loads((out / "recording.json").read_text())["schema"] == SCHEMA_HIERARCHIES
    classes = rec.unit["classes"]
    assert {n: c["base"] for n, c in classes.items()} == {"Expr": None, "Lit": "Expr", "Add": "Expr", "Neg": "Lit"}
    assert classes["Add"]["fields"] == ["a", "line", "b"]  # the order vars(obj) has
    fns = {c.fn for c in rec.cases}
    assert {"Neg.__init__", "Neg.describe", "Neg.eval", "Lit.describe", "Add.describe"} <= fns  # inherited methods, per class
    assert all(c.ok == -c.self_["v"] for c in rec.cases if c.fn == "Neg.eval")  # super().eval(), Lit's


def test_a_parameter_hinted_with_the_base_takes_every_class_of_its_hierarchy(tmp_path):
    unit = _unit(tmp_path, """\
        class Shape:
            def __init__(self, n: int):
                self.n = n

            def plus(self, other: "Shape") -> int:
                return self.n + other.n


        class Square(Shape):
            pass


        class Circle(Shape):
            def __init__(self, n: int, r: int):
                super().__init__(n)
                self.r = r
        """)
    out = tmp_path / "rec"
    record(unit, out, functions=["Shape"], count=60)
    lines = [json.loads(line) for line in (out / CASES_FILE).read_text().splitlines()]
    given = {c["args"][0]["$obj"][0] for c in lines if c["fn"].endswith(".plus")}
    assert given == {"unit.Shape", "unit.Square", "unit.Circle"}, given


@pytest.mark.parametrize(("extra", "why"), [
    # A subclass made outside the unit's source: the hierarchy is not closed.
    ("Made = type('Made', (Base,), {})\n", "is subclassed by unit.Made, outside the unit's classes"),
    # One class that cannot be recorded leaves its hierarchy out.
    ("class Bad(Base):\n    @staticmethod\n    def make() -> int:\n        return 1\n", "refused with its hierarchy: Bad"),
])
def test_a_hierarchy_that_is_not_closed_or_not_whole_is_refused(tmp_path, extra, why):
    unit = _unit(tmp_path, "class Base:\n    def __init__(self, n: int):\n        self.n = n\n\n\nclass Sub(Base):\n    pass\n\n\n")
    Path(unit).write_text(Path(unit).read_text() + extra)
    with pytest.raises(RecordFailed, match=why):
        record(unit, tmp_path / "rec", functions=["Sub"], count=20)


def test_a_hierarchy_is_left_out_whole_when_a_class_follows_another_left_out(tmp_path):
    """Review of #151: Other is refused, Mid takes an Other, so Mid goes, and its hierarchy with it."""
    unit = _unit(tmp_path, """\
        class Other:
            def __init__(self):
                self.items = []

            def all(self) -> list:
                return self.items


        class Base:
            def __init__(self, n: int):
                self.n = n


        class Mid(Base):
            def take(self, o: Other) -> int:
                return self.n


        class Leaf(Mid):
            def take(self, o: int) -> int:
                return o
        """)
    with pytest.raises(RecordFailed, match="refused with its hierarchy"):
        record(unit, tmp_path / "rec", functions=["Base", "Other"], count=20)


def test_a_class_with_two_bases_of_the_unit_takes_both_hierarchies_along(tmp_path):
    unit = _unit(tmp_path, """\
        class A:
            def __init__(self, n: int):
                self.n = n


        class B:
            def __init__(self, m: int):
                self.m = m


        class C(A, B):
            pass


        class Plain:
            def __init__(self, k: int):
                self.k = k
        """)
    out = tmp_path / "rec"
    rec = record(unit, out, count=20)
    assert json.loads((out / "recording.json").read_text())["unit"]["classes"].keys() == {"Plain"}
    assert all("refused with its hierarchy" in rec.skipped[n] for n in ("A", "B")), rec.skipped


def test_an_unhinted_other_is_any_class_of_the_hierarchy(tmp_path):
    unit = _unit(tmp_path, """\
        class Expr:
            def __init__(self, n: int):
                self.n = n

            def __eq__(self, other):
                return isinstance(other, Expr) and self.n == other.n


        class Lit(Expr):
            pass


        class Add(Expr):
            pass
        """)
    out = tmp_path / "rec"
    record(unit, out, functions=["Expr"], count=60)
    lines = [json.loads(line) for line in (out / CASES_FILE).read_text().splitlines()]
    given = {c["args"][0]["$obj"][0] for c in lines if c["fn"] == "Lit.__eq__"}
    assert "unit.Add" in given, given


GRAPH_UNIT = """\
    class Expr:
        def size(self) -> int:
            return 1


    class Lit(Expr):
        def __init__(self, v: int):
            self.v = v


    class Add(Expr):
        def __init__(self, a: Expr, b: Expr):
            self.a = a
            self.b = b

        def size(self) -> int:
            return 1 + self.a.size() + self.b.size()

        def left(self) -> Expr:
            return self.a

        def pick(self, e: Expr, first: bool) -> Expr:
            return e if first else self

        def wrap(self, e: Expr) -> Expr:
            return Add(self, e)
    """


def _lines(rec):
    return [json.loads(ln) for ln in (rec / CASES_FILE).read_text().splitlines() if ln.strip()]


def test_a_graph_class_is_recorded_with_its_sharing(tmp_path):
    """docs/hierarchies.md, part 2: recording@4, each class's nodes, DAGs drawn through the
    constructors, a node of self or an argument handed back as a `$ref`, `$self` inside a result,
    and the recording read back and run again on the original."""
    unit = _unit(tmp_path, GRAPH_UNIT)
    record(unit, tmp_path / "rec", functions=["Expr"], count=40)
    header = json.loads((tmp_path / "rec" / "recording.json").read_text())
    assert header["schema"] == "mojo-anything/recording@4"
    classes = header["unit"]["classes"]
    assert classes["Add"]["nodes"] == ["a", "b"] and classes["Lit"]["nodes"] == [] and classes["Add"]["base"] == "Expr"
    lines = _lines(tmp_path / "rec")
    texts = [json.dumps(c) for c in lines]
    assert any('"$ref"' in json.dumps(c["args"]) for c in lines), "no call was given a node twice"
    assert any(c["fn"] == "Add.left" and set(c.get("ok") or {}) == {"$ref"} for c in lines)
    assert any(c["fn"] == "Add.pick" and set(c.get("ok") or {}) == {"$ref"} for c in lines)  # an argument, returned
    assert any(c["fn"] == "Add.wrap" and '"a": {"$self": true}' in t for c, t in zip(lines, texts))
    rec = read_recording(tmp_path / "rec")
    assert {c.fn for c in rec.cases} >= {"Add.__init__", "Add.left", "Add.pick", "Add.wrap", "Lit.__init__"}
    verify(tmp_path / "rec", unit)


def test_given_nodes_are_shared_in_the_inputs(tmp_path):
    """A `$new` with a name, given again as `{"$new": name}` in the same call, is one instance."""
    unit = _unit(tmp_path, GRAPH_UNIT)
    lit = ["Lit", [1], {}, "x"]
    seq = {"seq": {"cls": "Add", "init": [[{"$new": lit}, {"$new": "x"}], {}], "steps": [["size", [], {}]]}}
    others = "".join(json.dumps({"seq": {"cls": c, "init": [a, {}], "steps": []}}) + "\n" for c, a in (("Expr", []), ("Lit", [2])))
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text(json.dumps(seq) + "\n" + others)
    record(unit, tmp_path / "rec", functions=["Expr"], count=0, inputs=inputs)
    init = next(c for c in _lines(tmp_path / "rec") if c["fn"] == "Add.__init__" and c["src"] == "inputs")
    assert init["args"] == [{"$obj": ["unit.Lit", {"v": 1}, 0]}, {"$ref": 0}], init
    assert init["self_after"] == {"a": {"$ref": 0}, "b": {"$ref": 0}}, init
    seq["seq"]["init"][0][1] = {"$new": "y"}
    inputs.write_text(json.dumps(seq) + "\n" + others)
    with pytest.raises(RecordFailed, match="names no instance built earlier"):
        record(unit, tmp_path / "rec2", functions=["Expr"], count=0, inputs=inputs)


def test_a_graph_class_next_to_others_leaves_their_recording_as_it_was(tmp_path):
    """The recording decides the numbering, not the source: a class recorded next to a graph
    class it never meets is written unnumbered, and the tools that call the original without
    saying (fuzz, gate) read and run its lines."""
    from mojo_anything.record import Original, call_original

    unit = _unit(tmp_path, GRAPH_UNIT + """

    class Pair:
        def __init__(self, x: int, y: int):
            self.x = x
            self.y = y

        def plus(self, other: "Pair") -> "Pair":
            return Pair(self.x + other.x, self.y + other.y)
    """)
    record(unit, tmp_path / "rec", functions=["Pair"], count=20)
    header = json.loads((tmp_path / "rec" / "recording.json").read_text())
    assert header["schema"] != "mojo-anything/recording@4" and set(header["unit"]["classes"]) == {"Pair"}
    verify(tmp_path / "rec", unit)
    original, registered = Original(unit, 10, 30), set()
    try:
        for line in _lines(tmp_path / "rec"):
            status, answer = call_original(original, line["fn"], line["args"], line["kwargs"], line.get("self"), registered)
            assert status == "ok" and "refused" not in answer, (line, answer)
    finally:
        original.close()
    record(unit, tmp_path / "all", count=20)
    assert json.loads((tmp_path / "all" / "recording.json").read_text())["schema"] == "mojo-anything/recording@4"


@pytest.mark.parametrize("init, why", [
    ([{"$new": ["Lit", [1], {}, "x"]}, {"$new": ["Lit", [2], {}, "x"]}], "given to two instances"),
    ([{"$dict": [["k", {"$new": ["Lit", [1], {}]}]]}, {"$new": ["Lit", [2], {}]}], "inside a dict"),
])
def test_given_instances_are_refused_when_misplaced(tmp_path, init, why):
    unit = _unit(tmp_path, GRAPH_UNIT)
    inputs = tmp_path / "inputs.jsonl"
    inputs.write_text(json.dumps({"seq": {"cls": "Add", "init": [init, {}], "steps": []}}) + "\n")
    with pytest.raises(RecordFailed, match=why):
        record(unit, tmp_path / "rec", functions=["Expr"], count=8, inputs=inputs)


@pytest.mark.parametrize("change, why", [
    ("if isinstance(self.a, Lit): self.a.v = 0", "changes a Lit once built"),  # a node of self, changed in place
    ("if isinstance(e, Lit): e.v = 0", "changes a Lit once built"),  # an argument
    ("object.__setattr__(self, 'b', e)", "changes a Add once built"),  # self itself
])
def test_a_graph_class_must_keep_its_instances_unchanged(tmp_path, change, why):
    unit = _unit(tmp_path, GRAPH_UNIT + f"""
        def touch(self, e: Expr) -> None:
            {change}
    """)
    with pytest.raises(RecordFailed, match=why):
        record(unit, tmp_path / "rec", functions=["Expr"], count=60)


def test_a_graph_that_reaches_itself_is_refused(tmp_path):
    unit = _unit(tmp_path, """\
        class Node:
            def __init__(self, nxt: "Node | None"):
                self.nxt = nxt
                if nxt is not None and nxt.nxt is None:
                    object.__setattr__(nxt, "nxt", self)

            def last(self) -> bool:
                return self.nxt is None
        """)
    with pytest.raises(RecordFailed, match="a cycle"):
        record(unit, tmp_path / "rec", functions=["Node"], count=40)
