"""bench: the original against the port, as callers call it. Uses selftest's kit; builds ports
with mojo. Timing assertions compare each function with itself across runs, or with a cost
(crossing the bridge) far larger than any noise."""

import json

import pytest

from mojo_anything import bench, bridge, selftest

PYJSON = selftest.Row("pyjson", (), "calls a Python function from shout",
                      port={"shout": f"def {selftest.SIGNATURES['shout']}:\n    var json = Python.import_module(\"json\")\n"
                                     "    _ = json.dumps(PythonObject(s))\n    return s.upper() + \"!\"\n"})


@pytest.fixture(scope="module")
def kit(tmp_path_factory):
    work = tmp_path_factory.mktemp("bench")
    selftest.prepare(work, [selftest.BY_NAME["correct"], selftest.BY_NAME["off-by-one"]])
    out = work / "ports" / "pyjson"
    out.mkdir(parents=True)
    (out / "port.mojo").write_text(selftest.port_source(PYJSON, work))
    bridge.new(str(work / "unit" / "planted.py"), out)
    bridge.build(out)
    return work


def _bench(kit, port, **kw):
    return bench.bench(kit / "rec", kit / "ports" / port, str(kit / "unit" / "planted.py"), **kw)


def test_a_trivial_function_is_slower_through_the_bridge_and_says_why(kit):
    result = _bench(kit, "correct")
    add = next(t for t in result.timings if t.fn == "add")
    assert add.verdict == "slower" and add.speedup < 0.5, result.text()
    assert "less than crossing the bridge costs" in add.note and "batches" in add.note
    assert result.cpu is not None and "pinned to CPU" in result.first_line()


def test_numbers_are_stable_across_runs_within_the_stated_margin(kit):
    first, second = _bench(kit, "correct"), _bench(kit, "correct")
    for a in first.timings:
        b = next(t for t in second.timings if t.fn == a.fn)
        margin = max(a.margin, b.margin)
        assert 1 / (1 + margin) <= a.speedup / b.speedup <= 1 + margin, (a.fn, a.speedup, b.speedup, margin)


def test_only_functions_that_pass_diff_are_timed(kit):
    result = _bench(kit, "off-by-one")
    assert "add" not in {t.fn for t in result.timings}
    assert "passes diff" in result.not_benched["add"]
    assert {t.fn for t in result.timings} == {"greet", "safe_div", "scale", "shout"}


def test_time_in_python_the_port_calls_back_into_is_reported(kit):
    result = _bench(kit, "pyjson")
    shares = {t.fn: t.python_share for t in result.timings}
    assert shares["shout"] > 0.02, result.text()
    assert all(shares[fn] < 0.01 for fn in ("add", "greet", "safe_div", "scale")), shares  # no Python there
    assert "runs Python functions it calls back into" in result.text()
    assert "calls back into Python in" in result.first_line()


def test_a_timing_the_port_sends_is_checked():
    good = {"per_call_ns": [1.0, 2.0, 3.0], "loops": 1, "cpu": 0, "threads": 1, "python_share": 0.5}
    assert bench._checked(good, "port", 3) is good
    for bad in ({**good, "per_call_ns": [1.0, 2.0]}, {**good, "per_call_ns": [1.0, -2.0, 3.0]}, {**good, "per_call_ns": [1.0, float("nan"), 3.0]},
                {**good, "python_share": 2.0}, {**good, "threads": "1"}, [1, 2], None):
        with pytest.raises(bench.BenchFailed, match="cannot read"):
            bench._checked(bad, "port", 3)


def test_cli_writes_a_fresh_result_file_with_the_nonce(kit, tmp_path, capsys):
    out = tmp_path / "bench.json"
    out.write_text('{"stale": true}')
    args = [str(kit / "rec"), str(kit / "ports" / "correct"), "--target", str(kit / "unit" / "planted.py"), "--samples", "3",
            "--min-time", "0.01", "--out", str(out), "--nonce", "abc"]
    assert bench.main(args) == 0
    data = json.loads(out.read_text())
    assert data["run"]["nonce"] == "abc" and {f["fn"] for f in data["functions"]} == {"add", "greet", "safe_div", "scale", "shout"}
    assert "bench:" in capsys.readouterr().out
    # A run that cannot happen removes the old file and writes none.
    assert bench.main(args[:3] + [str(kit / "unit" / "planted.py"), "--samples", "2", "--out", str(out)]) == 2
    assert not out.exists()
