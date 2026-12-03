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

import argparse
import json
import os
import statistics
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from mojo_anything import bridge, diff
from mojo_anything.cases import _atomic_write, case_line, read_recording
from mojo_anything.diff import KNOWN_DIFFS_FILE, DiffFailed, Port, denied_paths, preflight
from mojo_anything.record import DEFAULT_LOAD_TIMEOUT, Original, RecordFailed

DEFAULT_MIN_TIME = 0.05  # seconds one sample takes at least
DEFAULT_SAMPLES = 7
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

    def first_line(self) -> str:
        counts = {v: sum(1 for t in self.timings if t.verdict == v) for v in ("faster", "same", "slower")}
        line = f"bench: {len(self.timings)} functions timed: {counts['faster']} faster, {counts['same']} same, {counts['slower']} slower"
        if self.not_benched:
            line += f"; {len(self.not_benched)} not timed"
        notes = [f"both sides pinned to CPU {self.cpu}" if self.cpu is not None else "CPUs not pinned: the port may use more cores than the original"]
        if not self.isolated:
            notes.append("the port was not isolated from the original (--no-isolation)")
        if self.python_calls:
            notes.append(f"the port calls back into Python in {len(self.python_calls)} places")
        return line + f" ({'; '.join(notes)})"

    def text(self) -> str:
        out = [self.first_line(), ""]
        width = max((len(t.fn) for t in self.timings), default=0)
        for t in sorted(self.timings, key=lambda t: t.speedup):
            line = (f"  {t.fn:<{width}}  {t.verdict:<6}  {t.speedup:6.2f}x  original {_ns(t.original_ns)}, port {_ns(t.port_ns)} per call"
                    f"  (margin {t.margin:.0%}, {t.cases} recorded calls)")
            out.append(line)
            if t.python_share is not None and self.python_calls:
                share = "under 1%" if t.python_share < 0.01 else f"at least {t.python_share:.0%}"
                out.append(f"  {'':<{width}}  {share} of the port's time runs Python functions it calls back into (built-ins not counted)")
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


def _cpu() -> int | None:
    """The CPU both sides run on: the last one allowed (the first usually handles most of the
    machine's interrupts)."""
    try:
        return max(os.sched_getaffinity(0))
    except (AttributeError, OSError, ValueError):
        return None


def _checked(answer, side: str, samples: int, status: str = "ok", fn: str = "") -> dict:
    """A timing from a worker, checked: the port's process is untrusted, so is what it sends."""
    if status != "ok":
        raise BenchFailed(f"timing {fn} on the {side} failed: {status}: {str(answer).splitlines()[0] if answer else ''}")
    def number(x) -> bool:
        return type(x) in (int, float) and x > 0 and x == x and x != float("inf")

    share = answer.get("python_share") if type(answer) is dict else None
    ok = (type(answer) is dict
          and type(answer.get("per_call_ns")) is list and len(answer["per_call_ns"]) == samples and all(number(x) for x in answer["per_call_ns"])
          and type(answer.get("threads")) is int and type(answer.get("loops")) is int and answer["loops"] > 0
          and (share is None or (type(share) in (int, float) and 0 <= share <= 1)))
    if not ok:
        raise BenchFailed(f"the {side}'s process sent a timing bench cannot read")
    return answer


def _summary(original: list[float], port: list[float]) -> tuple[float, float]:
    """The speedup and its margin, from samples taken in pairs (one of each side, one after the
    other, so a change in the machine's load hits both): the median of the pairs' ratios, and
    twice their median distance from it, relative, never under MIN_MARGIN."""
    ratios = [o / p for o, p in zip(original, port)]
    speedup = statistics.median(ratios)
    spread = statistics.median(abs(r - speedup) for r in ratios) / speedup
    return speedup, max(MIN_MARGIN, 2 * spread)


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
        verified, spec, shim = preflight(recording_dir, port_dir, target, isolation=isolation, load_timeout=load_timeout)
    except DiffFailed as e:
        raise BenchFailed(str(e)) from None
    rec = read_recording(recording_dir)
    build_info = json.loads((port_dir / bridge.BUILD_FILE).read_text("utf-8"))
    result = Result(cpu=_cpu(), samples=samples, min_time=min_time, isolated=isolation,
                    python_calls=list(build_info.get("python_calls") or []),
                    run={"nonce": nonce if nonce is not None else uuid.uuid4().hex, "extension_sha256": build_info["extension_sha256"],
                         "cases_sha256": verdict.run["cases_sha256"]})
    differing = {fn for fn, _ in verdict.groups}
    cases: dict[str, list] = {}
    changes_args: set[str] = set()  # functions that change their arguments: fresh ones for every call
    for case in rec.cases:
        if case.fn not in spec["functions"]:
            result.not_benched[case.fn] = "not in the port"
        elif case.fn in differing:
            result.not_benched[case.fn] = "differs from the recording: bench times only what passes diff"
        elif case.err is not None or case.has_ok:
            line = json.loads(case_line(case))
            cases.setdefault(case.fn, []).append([line["args"], line["kwargs"]])
            if line["args_after"] != line["args"] or line["kwargs_after"] != line["kwargs"]:
                changes_args.add(case.fn)
    for fn in sorted({c.fn for c in rec.cases} - set(cases) - set(result.not_benched)):
        result.not_benched[fn] = "no recorded call returned or raised (only timeouts or crashes)"

    original = Original(target, BENCH_TIMEOUT, load_timeout)
    port = Port(shim, verified.module, verified.file, port_dir, recording_dir,
                denied_paths(verified.file, rec.fingerprint, recording_dir) if isolation else None, BENCH_TIMEOUT, load_timeout)
    try:
        for fn, calls in sorted(cases.items()):
            fresh = fn in changes_args
            loops, timed = {}, {}
            for side, worker in (("original", original), ("port", port)):  # how many passes make one sample
                status, answer = worker.request(("bench", fn, calls, min_time, 1, result.cpu, fresh, None, side == "port"), BENCH_TIMEOUT)
                timed[side] = _checked(answer, side, 1, status, fn)
                loops[side] = answer["loops"]
            samples_ns: dict[str, list[float]] = {"original": [], "port": []}
            for _ in range(samples):  # in pairs, one side after the other
                for side, worker in (("original", original), ("port", port)):
                    status, answer = worker.request(("bench", fn, calls, min_time, 1, result.cpu, fresh, loops[side], False), BENCH_TIMEOUT)
                    samples_ns[side] += _checked(answer, side, 1, status, fn)["per_call_ns"]
            speedup, margin = _summary(samples_ns["original"], samples_ns["port"])
            t = Timing(fn, len(calls), statistics.median(samples_ns["original"]), statistics.median(samples_ns["port"]), speedup, margin,
                       original_samples=samples_ns["original"], port_samples=samples_ns["port"],
                       python_share=timed["port"].get("python_share"), port_threads=timed["port"]["threads"])
            notes = []
            if t.verdict == "slower" and t.original_ns < SMALL_CALL_NS:
                notes.append(f"the original takes {_ns(t.original_ns)} per call, less than crossing the bridge costs: "
                             "port it together with its caller, or pass the work in batches")
            if result.cpu is None and t.port_threads > timed["original"]["threads"]:
                notes.append(f"the port ran {t.port_threads} threads and the original {timed['original']['threads']}: "
                             "the numbers compare different core counts")
            t.note = "; ".join(notes)
            result.timings.append(t)
    except RecordFailed as e:
        raise BenchFailed(str(e)) from None
    finally:
        original.close()
        port.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mojo_anything.bench", description=__doc__.split("\n\n")[0])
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
