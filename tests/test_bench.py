"""bench: the original against the port, as callers call it. Uses selftest's kit; builds ports
with mojo. Timing assertions compare each function with itself across runs, or with a cost
(crossing the bridge) far larger than any noise."""

import json

import pytest

from mojo_anything import bench, bridge, selftest

PYJSON = selftest.Row("pyjson", (), "calls a Python function from shout",
                      port={"shout": f"def {selftest.SIGNATURES['shout']}:\n    var json = Python.import_module(\"json\")\n"
                                     "    _ = json.dumps(PythonObject(s))\n    return s.upper() + \"!\"\n"})

PYCALL = selftest.Row("pycall", (), "calls a Python function from shout through python_call",
                      port={"shout": f"def {selftest.SIGNATURES['shout']}:\n    var json = Python.import_module(\"json\")\n"
                                     "    var rt = Python.import_module(\"_mojo_planted_rt\")\n"
                                     "    _ = rt.python_call(json.dumps, PythonObject(s))\n    return s.upper() + \"!\"\n"})


@pytest.fixture(scope="module")
def kit(tmp_path_factory):
    work = tmp_path_factory.mktemp("bench")
    selftest.prepare(work, [selftest.BY_NAME["correct"], selftest.BY_NAME["off-by-one"]])
    for row in (PYJSON, PYCALL):
        out = work / "ports" / row.name
        out.mkdir(parents=True)
        (out / "port.mojo").write_text(selftest.port_source(row, work))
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
    assert result.cpu is not None and "pinned to CPU" in result.first_line() and "every thread" in result.first_line()
    assert not result.unpinned and add.port_threads > 1  # the Mojo runtime's threads, held to the same CPU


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
    # Words' constructor and methods too, __eq__ with another instance rebuilt on each side.
    assert {t.fn for t in result.timings} == {"greet", "safe_div", "scale", "shout", "Words.__init__", "Words.add", "Words.loud", "Words.__eq__", "mask", "invert", "Shape.__init__", "Shape.label", "Shape.grown", "Shape.kind", "Square.__init__", "Square.label", "Square.grown", "Square.kind"}


@pytest.mark.parametrize("port", ["pyjson", "pycall"])
def test_time_in_python_the_port_calls_back_into_is_reported(kit, port):
    result = _bench(kit, port)
    shares = {t.fn: t.python_share for t in result.timings}
    assert shares["shout"] > 0.02, result.text()  # python_call runs the port's Python, not the harness's
    assert all(shares[fn] < 0.01 for fn in ("add", "greet", "safe_div", "scale")), shares  # no Python there
    assert "runs Python functions it calls back into" in result.text()
    assert "calls back into Python in" in result.first_line()


def test_a_timing_the_port_sends_is_checked():
    good = {"per_call_ns": [1.0, 2.0, 3.0], "queued_share": [0.0, 0.05, 0.0], "loops": 1, "short": False, "cpu": 0, "all_pinned": True,
            "threads": 1, "python_share": 0.5}
    assert bench._checked(good, "port", 3) is good
    for bad in ({**good, "per_call_ns": [1.0, 2.0]}, {**good, "per_call_ns": [1.0, -2.0, 3.0]}, {**good, "per_call_ns": [1.0, float("nan"), 3.0]},
                {**good, "python_share": 2.0}, {**good, "threads": "1"}, {**good, "loops": 1 << 40}, {**good, "all_pinned": 1},
                {**good, "queued_share": [1.0]}, {**good, "queued_share": [0.0, "x", 0.0]}, {**good, "short": None}, [1, 2], None):
        with pytest.raises(bench.BenchFailed, match="cannot read"):
            bench._checked(bad, "port", 3)


def test_cli_writes_a_fresh_result_file_with_the_nonce(kit, tmp_path, capsys):
    out = tmp_path / "bench.json"
    out.write_text('{"stale": true}')
    args = [str(kit / "rec"), str(kit / "ports" / "correct"), "--target", str(kit / "unit" / "planted.py"), "--samples", "3",
            "--min-time", "0.01", "--out", str(out), "--nonce", "abc"]
    assert bench.main(args) == 0
    data = json.loads(out.read_text())
    assert data["run"]["nonce"] == "abc" and {f["fn"] for f in data["functions"]} == {"add", "greet", "safe_div", "scale", "shout", "Words.__init__", "Words.add", "Words.loud", "Words.__eq__", "mask", "invert", "Shape.__init__", "Shape.label", "Shape.grown", "Shape.kind", "Square.__init__", "Square.label", "Square.grown", "Square.kind"}
    assert "bench:" in capsys.readouterr().out
    # A run that cannot happen removes the old file and writes none.
    assert bench.main(args[:3] + [str(kit / "unit" / "planted.py"), "--samples", "2", "--out", str(out)]) == 2
    assert not out.exists()


def test_a_function_with_an_accepted_known_difference_is_not_timed(kit, tmp_path):
    import shutil

    rec = tmp_path / "rec"
    shutil.copytree(kit / "rec", rec)
    (rec / "known-diffs.jsonl").write_text(json.dumps({"fn": "add", "args": [20, 5], "kwargs": {}, "reason": "test"}) + "\n")
    result = bench.bench(rec, kit / "ports" / "off-by-one", str(kit / "unit" / "planted.py"), samples=3, min_time=0.01)
    assert "known difference was accepted" in result.not_benched["add"]


def test_fresh_arguments_are_prepared_in_bounded_chunks(monkeypatch):
    from mojo_anything import _timing

    monkeypatch.setattr(_timing, "CHUNK_BYTES", 200)
    seen = []

    def set_first(xs):
        seen.append(id(xs))
        xs[0] = 9.0

    cases = [[[[1.0] * 10], {}]]
    _timing.run_passes(set_first, cases, 50, fresh=True)
    assert len(seen) == 50 and len(set(seen)) > 1  # every call had its own list, made a chunk at a time


def test_waiting_on_purpose_is_not_waiting_for_the_cpu():
    import time

    from mojo_anything import _timing

    # On the idlest CPU; a busy machine can still make a thread wait once it wakes, so one quiet
    # sample of several is required: sleeping itself never counts as waiting.
    timed = _timing.time_calls(lambda: time.sleep(0.0002), [[[], {}]], min_time=0.01, samples=5, cpu=bench._cpu())
    assert min(timed["queued_share"]) < 0.1, timed


def test_preparing_fresh_arguments_has_a_time_budget(monkeypatch):
    from mojo_anything import _timing

    monkeypatch.setattr(_timing, "PREP_BUDGET", 0.01)
    timed = _timing.time_calls(lambda xs: xs.append(1), [[[[0.0] * 20000], {}]], min_time=1.0, samples=1, cpu=None, fresh=True)
    assert timed["short"] and timed["loops"] < 1000


def test_timing_nothing_is_a_failure(kit, monkeypatch):
    monkeypatch.setattr(bench, "QUEUED", -1.0)  # every pair counts as disturbed
    with pytest.raises(bench.BenchFailed, match="no function could be timed"):
        _bench(kit, "correct", samples=3, min_time=0.005)


def test_a_kernel_without_scheduler_statistics_is_said_so(kit, monkeypatch):
    from mojo_anything import _timing

    monkeypatch.setattr(_timing, "queued_ns", lambda: None)
    assert all(q is None for q in _timing.time_calls(lambda: None, [[[], {}]], min_time=0.005, samples=2, cpu=None)["queued_share"])
    result = bench.Result(cpu=3, wait_unmeasured=True)
    assert "waiting for the CPU could not be measured" in result.first_line()


def test_each_call_of_a_method_gets_its_own_instance_built_before_the_clock(monkeypatch):
    from mojo_anything import _timing

    monkeypatch.setattr(_timing, "CHUNK_BYTES", 200)
    built, called = [], []

    class Box:
        def __init__(self, items):
            self.items = items

        def take(self):
            called.append(id(self))
            return self.items.pop()  # empties the instance: a reused one would raise on the next call

    def prepare(args, kwargs, state):
        obj = Box(state["items"])
        built.append(obj)
        return obj.take, args, kwargs

    _timing.run_passes(None, [[[], {}, {"items": [1]}]], 30, fresh=True, prepare=prepare)
    assert len(called) == 30 and len(built) == 30 and all(not b.items for b in built)  # one instance per call, each emptied once


def test_a_ported_class_has_its_constructor_and_methods_timed(tmp_path):
    import shutil
    from pathlib import Path

    demo = tmp_path / "edit_distance"
    shutil.copytree(Path(__file__).parents[1] / "demo" / "edit_distance", demo)
    bridge.build(demo / "port")
    result = bench.bench(demo / "recording", demo / "port", str(demo / "original" / "edit_distance.py"), samples=3, min_time=0.01)
    timed = {t.fn: t for t in result.timings}
    assert set(timed) == {"EditDistance.__init__", "EditDistance.min_dist_bottom_up", "EditDistance.min_dist_top_down"}, result.text()
    assert not result.not_benched, result.text()
    # The table's work dwarfs crossing the bridge: each method is several times faster.
    assert timed["EditDistance.min_dist_bottom_up"].verdict == "faster", result.text()
    assert timed["EditDistance.min_dist_top_down"].verdict == "faster", result.text()
    assert timed["EditDistance.min_dist_bottom_up"].cases == sum(
        1 for line in (demo / "recording" / "cases.jsonl").read_text().splitlines() if '"EditDistance.min_dist_bottom_up"' in line)


def test_building_the_instances_is_not_timed():
    import time

    from mojo_anything import _timing

    class Box:
        def noop(self):
            return None

    def prepare(args, kwargs, state):
        time.sleep(0.001)  # far longer than the call
        return Box().noop, args, kwargs

    timed = _timing.time_calls(None, [[[], {}, {}]], min_time=0.01, samples=3, cpu=None, prepare=prepare)
    assert max(timed["per_call_ns"]) < 100_000, timed  # under 0.1 ms: the 1 ms of building is outside the clock


def test_the_original_rebuilds_each_instance_without_its_constructor(tmp_path):
    from mojo_anything import _worker

    unit = tmp_path / "slow_init.py"
    unit.write_text("import time\n\n\nclass Slow:\n    def __init__(self):\n        time.sleep(0.01)\n        self.n = 0\n\n"
                    "    def get(self) -> int:\n        return self.n\n")
    state = _worker.State()
    _worker.handle(state, str(unit), ("load",))
    timed = _worker.handle(state, str(unit), ("bench", "Slow.get", [[[], {}, {"n": 3}]], 0.01, 3, None, False, None, False))
    assert max(timed["per_call_ns"]) < 1_000_000, timed  # the 10 ms __init__ never runs: built from the recorded state
    init = _worker.handle(state, str(unit), ("bench", "Slow.__init__", [[[], {}]], 0.01, 3, None, False, 1, False))
    assert min(init["per_call_ns"]) > 5_000_000, init  # a constructor's time is the constructor's


def test_chunks_are_sized_by_what_a_pass_holds_in_memory(monkeypatch):
    import pickle

    from mojo_anything import _timing

    sizes = []
    real = _timing._run

    def run(batch, watch=None):
        sizes.append(len(batch))
        return real(batch, watch)

    monkeypatch.setattr(_timing, "_run", run)
    state = {"items": list(range(1000, 101000))}  # about 0.5 MB pickled, ten times that in memory
    pickled = len(pickle.dumps([([], {}, state)]))
    monkeypatch.setattr(_timing, "CHUNK_BYTES", 50 * pickled)  # by pickled size, 50 passes would make one chunk

    def prepare(args, kwargs, self_state):
        return self_state["items"].__len__, args, kwargs

    _timing.run_passes(None, [[[], {}, state]], 40, fresh=True, prepare=prepare)
    assert sum(sizes) == 40 and max(sizes) <= 10, sizes  # chunks sized by memory, not by pickled bytes


def test_a_recording_of_graph_classes_is_timed_each_call_on_its_own_nodes(graph_kit, monkeypatch):
    """recording@4 (docs/hierarchies.md, part 2): each call's self and arguments are decoded as one
    case and rebuilt once each on both sides, before the clock starts, as diff replays them."""
    root, target = graph_kit
    with pytest.raises(bench.BenchFailed, match=r"recording@4"):  # until step 5d lifts it
        bench.bench(root / "rec", root / "port", target, min_time=0.01, samples=3)
    monkeypatch.setattr(bridge, "GRAPH_BINDINGS", True)
    result = bench.bench(root / "rec", root / "port", target, min_time=0.01, samples=3)
    assert {t.fn for t in result.timings} == {"Expr.__init__", "Lit.__init__", "Lit.one", "Lit.combine", "Add.__init__", "Add.square",
                                              "Add.apart", "Add.pick"}, result.text()
    assert not result.not_benched, result.text()


_TRUNCATE = """\
import json, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from mojo_anything import _port_worker, _timing
from mojo_anything.bridge import shim_name
P = __import__(shim_name("graph_share"))
cases = [json.loads(line) for line in open(sys.argv[3])]
before = P._mojo_anything_lengths()
grown = []
for fn in ("Add.square", "Add.__init__", "Lit.one"):
    mine = [[c["args"], c["kwargs"], *([c["self"]] if "self" in c else [])] for c in cases if c["fn"] == fn]
    _, prepare = _port_worker.bench_target(P, fn, numbering=True)
    release = prepare.release  # the lengths each chunk grew to, before it is dropped
    prepare.release = lambda lengths, release=release: (grown.append(P._mojo_anything_lengths()), release(lengths))
    _timing.run_passes(None, mine, 50, True, prepare, numbering=True)
print(json.dumps([before, P._mojo_anything_lengths(), max(g["ExprId"] for g in grown)]))
held = P.Lit(True)  # a wrapper above the lengths: the arena cannot shrink under it
try:
    P._mojo_anything_truncate(before)
except RuntimeError as e:
    print("refused:", e)
"""


def test_bench_drops_each_chunks_nodes_from_the_ports_arena(graph_kit):
    """bench rebuilds every call's nodes before the clock starts; after each chunk the arena goes
    back to its length before it, as the original frees its instances (docs/hierarchies.md)."""
    import subprocess
    import sys
    from pathlib import Path

    root, target = graph_kit
    run = subprocess.run([sys.executable, "-W", "error", "-c", _TRUNCATE, str(root / "port"), str(Path(__file__).parent.parent),
                          str(root / "rec" / "cases.jsonl")], capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr
    lines = run.stdout.splitlines()
    before, after, chunk = json.loads(lines[0])
    assert chunk > 50 and after == before and before["ExprId"] == 0, lines
    assert lines[1].startswith("refused: the arena cannot shrink: wrappers of [('ExprId', 0)]"), lines
