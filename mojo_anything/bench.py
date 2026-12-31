"""`bench`: time the original against the Mojo port, as callers call it, bridge included.

    python -m mojo_anything.bench <recording dir> <port dir> --target <unit.py> [--json] [--out FILE]

Runs `diff` first and times only the functions that pass it. Each side runs in its own process
(the port isolated as for diff, through its shim, so the cost of crossing the bridge is in the
numbers), over the recorded calls of each function that returned or raised, pinned to the same
single CPU, with the arguments prepared before the clock starts. Each function gets several
samples; the margin comes from how much they vary, and the verdict is `faster`, `same` or
`slower` beyond it. bench is not part of `gate`: a slower port is still a correct one.
"""

from __future__ import annotations

from mojo_anything import command

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from mojo_anything import bridge, diff
from mojo_anything.cases import SCHEMA_GRAPHS, _atomic_write, _schema, case_line, read_recording
from mojo_anything.diff import KNOWN_DIFFS_FILE, DiffFailed, Port, denied_paths, in_port, preflight
from mojo_anything._timing import MAX_LOOPS
from mojo_anything.record import DEFAULT_LOAD_TIMEOUT, Original, RecordFailed

DEFAULT_MIN_TIME = 0.05  # seconds one sample takes at least
DEFAULT_SAMPLES = 3  # pairs of samples per round
ROUNDS = 5  # each in a fresh pair of processes: what changes from one process to the next is in the margin
QUEUED = 0.1  # a sample whose process waited for its CPU more than this share of the time was disturbed
SIBLING_BUSY = 0.5  # a pair during which the CPU's hyper-thread siblings were busier than this was disturbed
MIN_MARGIN = 0.10  # never call a difference below 10% faster or slower
SMALL_CALL_NS = 2_000  # an original call this cheap is dominated by crossing the bridge
BENCH_TIMEOUT = 600.0  # seconds one side may take to time one function


class BenchFailed(Exception):
    """bench cannot run: there are no numbers to trust."""


@dataclass
class Timing:
    fn: str
    cases: int
    original_ns: float  # per call, the median sample
    port_ns: float
    speedup: float  # the median of the paired samples' ratios, original over port
    margin: float
    original_samples: list[float] = field(default_factory=list)
    port_samples: list[float] = field(default_factory=list)
    python_share: float | None = None  # at least this share of the port's time runs Python code it calls
    port_threads: int = 1
    note: str = ""

    @property
    def verdict(self) -> str:
        if self.speedup >= 1 + self.margin:
            return "faster"
        if self.speedup <= 1 / (1 + self.margin):
            return "slower"
        return "same"


@dataclass
class Result:
    timings: list[Timing] = field(default_factory=list)
    not_benched: dict[str, str] = field(default_factory=dict)  # function -> why
    cpu: int | None = None
    samples: int = DEFAULT_SAMPLES
    min_time: float = DEFAULT_MIN_TIME
    isolated: bool = True
    python_calls: list[str] = field(default_factory=list)
    run: dict = field(default_factory=dict)
    rounds: int = ROUNDS
    unpinned: bool = False  # some thread of a side could run on other CPUs
    disturbed: int = 0  # pairs dropped because a side waited for its CPU
    wait_unmeasured: bool = False  # this kernel does not say how long a process waited for its CPU
    notes: list[str] = field(default_factory=list)  # from verify

    def first_line(self) -> str:
        counts = {v: sum(1 for t in self.timings if t.verdict == v) for v in ("faster", "same", "slower")}
        line = f"bench: {len(self.timings)} functions timed: {counts['faster']} faster, {counts['same']} same, {counts['slower']} slower"
        if self.not_benched:
            line += f"; {len(self.not_benched)} not timed"
        if self.cpu is None:
            notes = ["CPUs not pinned: the port may use more cores than the original"]
        elif self.unpinned:
            notes = [f"CPU {self.cpu} asked for, but not every thread was held to it: the port may have used more cores than the original"]
        else:
            notes = [f"both sides pinned to CPU {self.cpu}, every thread"]
        if self.wait_unmeasured:
            notes.append("waiting for the CPU could not be measured here (no scheduler statistics): a busy machine is not detected")
        if self.disturbed:
            notes.append(f"{self.disturbed} sample pairs left out: a side waited for its CPU behind something else, or shared its core (the machine was busy)")
        if not self.isolated:
            notes.append("the port was not isolated from the original (--no-isolation)")
        if self.python_calls:
            notes.append(f"the port calls back into Python in {len(self.python_calls)} places")
        return line + f" ({'; '.join(notes + self.notes)})"

    def text(self) -> str:
        out = [self.first_line(), ""]
        width = max((len(t.fn) for t in self.timings), default=0)
        for t in sorted(self.timings, key=lambda t: t.speedup):
            line = (f"  {t.fn:<{width}}  {t.verdict:<6}  {t.speedup:6.2f}x  original {_ns(t.original_ns)}, port {_ns(t.port_ns)} per call"
                    f"  (margin {t.margin:.0%}, {t.cases} recorded calls)")
            out.append(line)
            if t.python_share is not None and self.python_calls:
                share = "under 1%" if t.python_share < 0.01 else f"about {t.python_share:.0%}"
                out.append(f"  {'':<{width}}  {share} of the port's time runs Python functions it calls back into (an estimate; built-ins count only through python_call)")
            if t.note:
                out.append(f"  {'':<{width}}  {t.note}")
        for fn, why in self.not_benched.items():
            out.append(f"  {fn:<{width}}  not timed: {why}")
        return "\n".join(out)

    def to_json(self) -> dict:
        return {
            "cpu": self.cpu,
            "samples": self.samples,
            "min_time": self.min_time,
            "isolated": self.isolated,
            "python_calls": self.python_calls,
            "run": self.run,
            "rounds": self.rounds,
            "unpinned": self.unpinned,
            "disturbed": self.disturbed,
            "wait_unmeasured": self.wait_unmeasured,
            "functions": [{"fn": t.fn, "verdict": t.verdict, "speedup": t.speedup, "original_ns": t.original_ns, "port_ns": t.port_ns, "margin": t.margin, "cases": t.cases,
                           "python_share": t.python_share, "port_threads": t.port_threads, "note": t.note,
                           "original_samples_ns": t.original_samples, "port_samples_ns": t.port_samples} for t in self.timings],
            "not_benched": self.not_benched,
        }


def _ns(ns: float) -> str:
    for unit, scale in (("s", 1e9), ("ms", 1e6), ("µs", 1e3)):
        if ns >= scale:
            return f"{ns / scale:.3g} {unit}"
    return f"{ns:.3g} ns"


def _ticks() -> dict[int, tuple[int, int]]:
    """Per CPU: (idle, total) ticks since boot."""
    out = {}
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            parts = line.split()
            if parts and parts[0].startswith("cpu") and parts[0] != "cpu":
                values = [int(v) for v in parts[1:]]
                out[int(parts[0][3:])] = (values[3] + values[4], sum(values[:8]))
    except (OSError, ValueError, IndexError):
        pass
    return out


def _busy(before: dict, after: dict, cpus) -> float:
    """How busy `cpus` were between two `_ticks` readings, 0 to 1 (0 when it cannot be told)."""
    idle = sum(after.get(c, (0, 0))[0] - before.get(c, (0, 0))[0] for c in cpus)
    total = sum(after.get(c, (0, 0))[1] - before.get(c, (0, 0))[1] for c in cpus)
    return 1 - idle / total if total > 0 else 0.0


def siblings(cpu: int) -> set[int]:
    """The other CPUs on the same core (hyper-threads): when they are busy, `cpu` is slower."""
    try:
        text = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/core_cpus_list").read_text().strip()
    except OSError:
        return set()
    out = set()
    for part in text.split(","):
        lo, _, hi = part.partition("-")
        out.update(range(int(lo), int(hi or lo) + 1))
    return out - {cpu}


def _max_freq(cpu: int) -> int:
    """A CPU's top clock, to prefer the fast cores where they differ (performance and
    efficiency cores): runs should not land on different kinds."""
    try:
        return int(Path(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/cpuinfo_max_freq").read_text())
    except (OSError, ValueError):
        return 0


def _cpu() -> int | None:
    """The CPU both sides run on: the last one of the most idle core (its hyper-threads
    counted) among those allowed; the first CPU usually handles most interrupts."""
    try:
        allowed = os.sched_getaffinity(0)
    except (AttributeError, OSError):
        return None
    if not allowed:
        return None
    before = _ticks()
    time.sleep(0.2)
    after = _ticks()
    return min(allowed, key=lambda c: (round(_busy(before, after, {c} | siblings(c)), 1), -_max_freq(c), -c))


def _start_pinned(workers: list, cpu: int | None) -> None:
    """Start the workers' processes while this one is pinned to `cpu`: a process inherits the
    mask, and so does every thread it makes, the Mojo runtime's pool included, which would
    escape pinning done later."""
    saved = None
    if cpu is not None:
        try:
            saved = os.sched_getaffinity(0)
            os.sched_setaffinity(0, {cpu})
        except OSError:
            saved = None
    try:
        for w in workers:
            w._start()
    finally:
        if saved is not None:
            os.sched_setaffinity(0, saved)


def _checked(answer, side: str, samples: int, status: str = "ok", fn: str = "") -> dict:
    """A timing from a worker, checked: the port's process is untrusted, so is what it sends."""
    if status != "ok":
        raise BenchFailed(f"timing {fn} on the {side} failed: {status}: {str(answer).splitlines()[0] if answer else ''}")
    def number(x) -> bool:
        return type(x) in (int, float) and x > 0 and x == x and x != float("inf")

    share = answer.get("python_share") if type(answer) is dict else None
    ok = (type(answer) is dict
          and type(answer.get("per_call_ns")) is list and len(answer["per_call_ns"]) == samples and all(number(x) for x in answer["per_call_ns"])
          and type(answer.get("threads")) is int and type(answer.get("loops")) is int and 0 < answer["loops"] <= MAX_LOOPS
          and type(answer.get("all_pinned")) is bool
          and type(answer.get("queued_share")) is list and len(answer["queued_share"]) == samples
          and all(x is None or (type(x) in (int, float) and 0 <= x < 1e6) for x in answer["queued_share"])
          and type(answer.get("short")) is bool
          and (share is None or (type(share) in (int, float) and 0 <= share <= 1)))
    if not ok:
        raise BenchFailed(f"the {side}'s process sent a timing bench cannot read")
    return answer


def _summary(rounds: list[list[float]]) -> tuple[float, float]:
    """The speedup and its margin, from the ratios (original over port) of sample pairs, per
    round. The speedup is the median of all of them. The margin adds what varies within rounds
    (twice the ratios' median distance from it) and between them (the rounds' medians, from
    lowest to highest), relative, and is never under MIN_MARGIN."""
    ratios = [r for one in rounds for r in one]
    speedup = statistics.median(ratios)
    within = 2 * statistics.median(abs(r - speedup) for r in ratios) / speedup
    medians = [statistics.median(one) for one in rounds if one]
    between = (max(medians) - min(medians)) / speedup if len(medians) > 1 else 0.0
    return speedup, max(MIN_MARGIN, within + between)


def bench(
    recording_dir: Path,
    port_dir: Path,
    target: str,
    *,
    min_time: float = DEFAULT_MIN_TIME,
    samples: int = DEFAULT_SAMPLES,
    known_diffs: Path | None = None,
    load_timeout: float = DEFAULT_LOAD_TIMEOUT,
    isolation: bool = True,
    nonce: str | None = None,
) -> Result:
    if samples < 3:
        raise BenchFailed("--samples must be at least 3: the margin comes from how they vary")
    if not min_time > 0:
        raise BenchFailed("--min-time must be positive")
    recording_dir, port_dir = Path(recording_dir), Path(port_dir)
    try:
        verdict = diff.diff(recording_dir, port_dir, target, known_diffs=known_diffs, load_timeout=load_timeout, isolation=isolation)
        # recording@4 (docs/hierarchies.md, part 2): timed once bridge builds such ports.
        verified, spec, shim = preflight(recording_dir, port_dir, target, isolation=isolation, load_timeout=load_timeout, c_unit=True,
                                         graphs_built=bridge.GRAPH_BINDINGS)
    except DiffFailed as e:
        raise BenchFailed(str(e)) from None
    if spec is None:  # a C unit (#21): both libraries in one C program
        return _bench_c(verified, verdict, recording_dir, port_dir, min_time=min_time, samples=samples, isolation=isolation, nonce=nonce)
    rec = read_recording(recording_dir)
    numbering = _schema(rec.unit) == SCHEMA_GRAPHS  # each call's values one case's numbering, decoded whole on both sides
    build_info = json.loads((port_dir / bridge.BUILD_FILE).read_text("utf-8"))
    result = Result(cpu=_cpu(), samples=samples, min_time=min_time, isolated=isolation,
                    python_calls=list(build_info.get("python_calls") or []),
                    run={"nonce": nonce if nonce is not None else uuid.uuid4().hex, "extension_sha256": build_info["extension_sha256"],
                         "cases_sha256": verdict.run["cases_sha256"]}, notes=list(verified.notes))
    differing = {fn for fn, _ in verdict.groups}
    cases: dict[str, list] = {}
    changes_args: set[str] = set()  # functions that change their arguments: fresh ones for every call
    for case in rec.cases:
        if not in_port(spec, case.fn):
            result.not_benched[case.fn] = "not in the port"
        elif case.fn in differing:
            result.not_benched[case.fn] = "differs from the recording: bench times only what passes diff"
        elif case.fn in verdict.accepted_fns:
            result.not_benched[case.fn] = "a known difference was accepted for it: bench times only what matches the recording"
        elif case.err is not None or case.has_ok:
            line = json.loads(case_line(case))
            # A method's call carries the instance's state before it: both sides build the
            # instance from it before the clock starts, a fresh one for every call.
            cases.setdefault(case.fn, []).append([line["args"], line["kwargs"], *([line["self"]] if "self" in line else [])])
            if line["args_after"] != line["args"] or line["kwargs_after"] != line["kwargs"] or "." in case.fn:
                changes_args.add(case.fn)
    for fn in sorted({c.fn for c in rec.cases} - set(cases) - set(result.not_benched)):
        result.not_benched[fn] = "no recorded call returned or raised (only timeouts or crashes)"

    denied = denied_paths(verified.file, rec.fingerprint, recording_dir) if isolation else None
    sibling_cpus = siblings(result.cpu) if result.cpu is not None else set()
    loops: dict[tuple[str, str], int] = {}
    pairs: dict[str, list[list[float]]] = {fn: [] for fn in cases}  # per round: the pairs' ratios
    medians: dict[str, dict[str, list[float]]] = {fn: {"original": [], "port": []} for fn in cases}
    first: dict[str, dict] = {}
    for round_ in range(ROUNDS):
        original = Original(target, BENCH_TIMEOUT, load_timeout)
        port = Port(shim, verified.module, verified.file, port_dir, recording_dir, denied, BENCH_TIMEOUT, load_timeout, bench=True)
        workers = {"original": original, "port": port}
        try:
            _start_pinned([original, port], result.cpu)
            if spec.get("classes"):  # instances given as arguments are rebuilt as the recorded classes
                status, answer = original.request(("register_classes", sorted(spec["classes"])), load_timeout)
                if status != "ok":
                    raise BenchFailed(f"the original cannot register its classes: {status}: {answer}")

            def timing(side: str, fn: str, calls: list, *, calibrate: bool = False, share: bool = False) -> dict:
                request = ("bench", fn, calls, min_time, 1, result.cpu, fn in changes_args, None if calibrate else loops[side, fn], share,
                           *([True] if numbering else []))
                status, answer = workers[side].request(request, BENCH_TIMEOUT)
                answer = _checked(answer, side, 1, status, fn)
                if result.cpu is not None and not answer["all_pinned"]:
                    result.unpinned = True
                return answer

            for fn, calls in sorted(cases.items()):
                if round_ == 0:  # how many passes make one sample, and what the port spends in Python
                    for side in ("original", "port"):
                        first.setdefault(fn, {})[side] = timing(side, fn, calls, calibrate=True, share=side == "port")
                        loops[side, fn] = first[fn][side]["loops"]
                ratios = []
                for i in range(samples):  # in pairs, alternating which side goes first
                    order = ("original", "port") if (round_ * samples + i) % 2 == 0 else ("port", "original")
                    before = _ticks()
                    got = {side: timing(side, fn, calls) for side in order}
                    shared = _busy(before, _ticks(), sibling_cpus) if sibling_cpus else 0.0
                    queued = [got[side]["queued_share"][0] for side in got]
                    if None in queued:
                        result.wait_unmeasured = True
                    if any(q is not None and q > QUEUED for q in queued) or shared > SIBLING_BUSY:
                        result.disturbed += 1
                        continue
                    ratios.append(got["original"]["per_call_ns"][0] / got["port"]["per_call_ns"][0])
                    for side in got:
                        medians[fn][side].append(got[side]["per_call_ns"][0])
                pairs[fn].append(ratios)
        except RecordFailed as e:
            raise BenchFailed(str(e)) from None
        finally:
            original.close()
            port.close()

    for fn, calls in sorted(cases.items()):
        if sum(len(r) for r in pairs[fn]) < 3:
            result.not_benched[fn] = "the machine was too busy: fewer than 3 undisturbed sample pairs"
            continue
        speedup, margin = _summary(pairs[fn])
        t = Timing(fn, len(calls), statistics.median(medians[fn]["original"]), statistics.median(medians[fn]["port"]), speedup, margin,
                   original_samples=medians[fn]["original"], port_samples=medians[fn]["port"],
                   python_share=first[fn]["port"].get("python_share"), port_threads=first[fn]["port"]["threads"])
        notes = []
        if t.verdict == "slower" and t.original_ns < SMALL_CALL_NS:
            notes.append(f"the original takes {_ns(t.original_ns)} per call, less than crossing the bridge costs: "
                         "port it together with its caller, or pass the work in batches")
        short = [side for side in ("original", "port") if first[fn][side]["short"]]
        if short:
            what = "a fresh instance for each call takes" if "." in fn else "fresh copies of its arguments take"
            notes.append(f"samples shorter than --min-time on the {' and '.join(short)}: {what} long to "
                         "prepare, so the numbers are noisier")
        t.note = "; ".join(notes)
        result.timings.append(t)
    if not result.timings:
        raise BenchFailed("no function could be timed: " + "; ".join(f"{fn} {why}" for fn, why in result.not_benched.items()))
    return result


def _bench_c(verified, verdict, recording_dir: Path, port_dir: Path, *, min_time: float, samples: int, isolation: bool, nonce: str | None) -> Result:
    """bench for a C unit (#21): the original's library (compiled as record compiles it) and the
    port's in one C program (`c_bench`), each sample pair a fresh process pinned to one CPU."""
    from mojo_anything import c_bench, c_port, c_unit

    rec = verified.recording
    result = Result(cpu=_cpu(), samples=samples, min_time=min_time, isolated=isolation, notes=list(verified.notes),
                    run={"nonce": nonce if nonce is not None else uuid.uuid4().hex, "cases_sha256": verdict.run["cases_sha256"]})
    differing = {fn for fn, _ in verdict.groups}
    cases: dict[str, list] = {}
    recorded: dict[str, list] = {}
    for case in rec.cases:
        if case.fn in differing:
            result.not_benched[case.fn] = "differs from the recording: bench times only what passes diff"
        elif case.fn in verdict.accepted_fns:
            result.not_benched[case.fn] = "a known difference was accepted for it: bench times only what matches the recording"
        elif case.has_ok:
            cases.setdefault(case.fn, []).append(list(case.args))
            recorded.setdefault(case.fn, []).append(case)
    for fn in sorted({c.fn for c in rec.cases} - set(cases) - set(result.not_benched)):
        result.not_benched[fn] = "no recorded call returned (only timeouts or crashes)"
    if not cases:
        raise BenchFailed("no function could be timed: " + "; ".join(f"{fn} {why}" for fn, why in result.not_benched.items()))
    sibling_cpus = siblings(result.cpu) if result.cpu is not None else set()
    with c_bench.scratch_dir() as scratch:
        scratch = Path(scratch)
        denied = c_port.denied_paths(Path(verified.file), rec.fingerprint, recording_dir, port_dir, scratch) if isolation else None
        try:
            harness, port_sha = c_bench.prepare(scratch, Path(verified.file), port_dir, rec.unit, cases, result.cpu, denied)
            if port_sha != verdict.run.get("extension_sha256"):
                raise BenchFailed("port.mojo built to another library than the one diff just checked (changed meanwhile?): run bench again")
            result.run["extension_sha256"] = port_sha
            for fn, calls in sorted(cases.items()):
                d = rec.unit["functions"][fn]
                c_bench.check(harness, c_unit.Function(fn, d["params"], d["returns"]), recorded[fn])
                first = c_bench.calibrate(harness, fn, min_time)
                pairs: list[list[float]] = []
                medians = {"original": [], "port": []}
                threads = first["threads"]
                for round_ in range(ROUNDS):
                    ratios = []
                    for i in range(samples):  # alternating which side goes first
                        before = _ticks()
                        got = c_bench.pair(harness, fn, first["passes"], (round_ * samples + i) % 2)
                        shared = _busy(before, _ticks(), sibling_cpus) if sibling_cpus else 0.0
                        threads = max(threads, got["threads"])
                        if result.cpu is not None and not (got["pinned"] and first["pinned"]):
                            result.unpinned = True
                        if None in got["queued"]:
                            result.wait_unmeasured = True
                        if any(q is not None and q > QUEUED for q in got["queued"]) or shared > SIBLING_BUSY:
                            result.disturbed += 1
                            continue
                        ratios.append(got["ns"][0] / got["ns"][1])
                        medians["original"].append(got["ns"][0])
                        medians["port"].append(got["ns"][1])
                    pairs.append(ratios)
                if sum(len(r) for r in pairs) < 3:
                    result.not_benched[fn] = "the machine was too busy: fewer than 3 undisturbed sample pairs"
                    continue
                speedup, margin = _summary(pairs)
                short = [side for side, s in zip(("original", "port"), first["short"]) if s]
                result.timings.append(Timing(fn, len(calls), statistics.median(medians["original"]), statistics.median(medians["port"]),
                                             speedup, margin, original_samples=medians["original"], port_samples=medians["port"],
                                             port_threads=threads,
                                             note=f"samples shorter than --min-time on the {' and '.join(short)}: the most passes"
                                                  " a sample makes were not enough, so the numbers are noisier" if short else ""))
        except c_bench.CBenchFailed as e:
            raise BenchFailed(str(e)) from None
    if not result.timings:
        raise BenchFailed("no function could be timed: " + "; ".join(f"{fn} {why}" for fn, why in result.not_benched.items()))
    result.notes.append("both libraries in one C program, each call through a function pointer, each side's results checked"
                        f" against the recording first; the original built with {' '.join(c_unit_flags())}")
    return result


def c_unit_flags() -> list[str]:
    from mojo_anything import c_unit

    return [*c_unit.compiler(), *c_unit.cflags()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=command("bench"), description=__doc__.split("\n\n")[0])
    parser.add_argument("recording", type=Path, help="the recording's folder")
    parser.add_argument("port", type=Path, help="the built port folder (bridge build)")
    parser.add_argument("--target", required=True, help="the original: the .py file or module the recording was made from")
    parser.add_argument("--samples", type=int, default=DEFAULT_SAMPLES, help=f"timed samples per function and side (default {DEFAULT_SAMPLES})")
    parser.add_argument("--min-time", type=float, default=DEFAULT_MIN_TIME, help=f"seconds a sample takes at least (default {DEFAULT_MIN_TIME})")
    parser.add_argument("--known-diffs", type=Path, help=f"for the diff run first (default: {KNOWN_DIFFS_FILE} in the recording's folder)")
    parser.add_argument("--load-timeout", type=float, default=DEFAULT_LOAD_TIMEOUT)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--nonce", help="echoed in the JSON result's run.nonce (default: a random one)")
    parser.add_argument("--out", type=Path, help="also write the JSON result here (removed first, written only when bench finishes)")
    parser.add_argument("--no-isolation", action="store_true", help="run the port without OS isolation from the original")
    args = parser.parse_args(argv)
    if args.out is not None:
        args.out.unlink(missing_ok=True)
    try:
        result = bench(args.recording, args.port, args.target, min_time=args.min_time, samples=args.samples, known_diffs=args.known_diffs,
                       load_timeout=args.load_timeout, isolation=not args.no_isolation, nonce=args.nonce)
    except Exception as e:  # noqa: BLE001 - no numbers: never exit as if it ran
        message = str(e) if isinstance(e, BenchFailed) else f"a bug in mojo-anything: {type(e).__name__}: {e}"
        print(json.dumps({"error": message}) if args.json else f"bench failed: {message}", file=sys.stdout if args.json else sys.stderr)
        return 2
    data = result.to_json()
    if args.out is not None:
        _atomic_write(args.out, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    print(json.dumps(data, indent=2, ensure_ascii=False) if args.json else result.text())
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    sys.exit(main())
