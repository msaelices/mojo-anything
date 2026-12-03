"""Timing a function over recorded calls, the same way for the original and for the port. Runs
inside their worker processes; never imported by the parent's logic.

Both sides: pinned to the same one CPU (so neither can use more cores than the other), output
sent to /dev/null, the garbage collector off while a sample runs, and the arguments decoded
before the clock starts (a call that changes its arguments gets fresh ones every time).
"""

from __future__ import annotations

import gc
import io
import os
import pickle
import sys
import time

from mojo_anything.cases import decode_value

MAX_LOOPS = 1 << 20


CHUNK_BYTES = 64 << 20  # fresh argument copies prepared at once, at most, measured pickled
PREP_BUDGET = 2.0  # seconds preparing one sample's fresh copies may take: calibration stops there


def pin(cpu: int | None) -> int | None:
    """Run this thread on one CPU; return it, or None where that cannot be done. bench pins the
    workers before they start, so every thread they make (the Mojo runtime's too) inherits it;
    this only makes sure."""
    if cpu is None or not hasattr(os, "sched_setaffinity"):
        return None
    try:
        os.sched_setaffinity(0, {cpu})
    except OSError:
        return None
    return cpu


def threads() -> int:
    try:
        return len(os.listdir("/proc/self/task"))
    except OSError:
        return 0


def all_pinned(cpu: int | None) -> bool:
    """Whether every thread of this process may run only on `cpu`."""
    if cpu is None:
        return False
    try:
        return all(os.sched_getaffinity(int(tid)) == {cpu} for tid in os.listdir("/proc/self/task"))
    except (OSError, ValueError):
        return False


def _decoded(cases: list) -> list:
    return [([decode_value(a) for a in args], {k: decode_value(v) for k, v in kwargs.items()}) for args, kwargs in cases]


def queued_ns() -> int | None:
    """Nanoseconds this process's threads have spent ready to run but waiting for a CPU
    (/proc/self/task/*/schedstat, second field), or None where that cannot be read (a kernel
    without scheduler statistics). Unlike CPU time, it does not grow when a function waits on
    purpose (sleeps, blocks)."""
    total, read = 0, False
    try:
        for tid in os.listdir("/proc/self/task"):
            try:
                with open(f"/proc/self/task/{tid}/schedstat") as f:
                    total += int(f.read().split()[1])
                    read = True
            except (OSError, ValueError, IndexError):
                pass
    except OSError:
        pass
    return total if read else None


def _run(fn, batch: list) -> tuple[int, int | None]:
    """(wall, queued) nanoseconds: how long the calls took, and how much of it the process
    waited for its CPU behind something else."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        queued = queued_ns()
        start = time.perf_counter_ns()
        for args, kwargs in batch:
            try:
                fn(*args, **kwargs)
            except BaseException:  # noqa: BLE001 - raising is part of what the function does
                pass
        wall = time.perf_counter_ns() - start
        after = queued_ns()
        return wall, (after - queued if queued is not None and after is not None else None)
    finally:
        if enabled:
            gc.enable()


def run_passes(fn, cases: list, loops: int, fresh: bool) -> tuple[int, int, float]:
    """Time `loops` passes over the calls. A function that changes its arguments (the
    recording's args_after say so) gets fresh copies for every call, made before the clock
    starts, in chunks of at most CHUNK_BYTES pickled; any other gets the same decoded ones.
    Returns (wall, queued) nanoseconds and the seconds spent preparing arguments."""
    prep_start = time.perf_counter()
    once = _decoded(cases)
    if not fresh:
        batch = once * loops
        prep = time.perf_counter() - prep_start
        return (*_run(fn, batch), prep)
    blob = pickle.dumps(once)  # copies through pickle: C code, far cheaper than decoding again
    per_chunk = max(1, CHUNK_BYTES // max(len(blob), 1))
    wall = queued = 0
    prep = time.perf_counter() - prep_start
    done = 0
    while done < loops:
        n = min(per_chunk, loops - done)
        t = time.perf_counter()
        batch = [call for _ in range(n) for call in pickle.loads(blob)]
        prep += time.perf_counter() - t
        w, q = _run(fn, batch)
        wall, queued, done = wall + w, (queued + q if queued is not None and q is not None else None), done + n
    return wall, queued, prep


def time_calls(fn, cases: list, *, min_time: float, samples: int, cpu: int | None, fresh: bool = True, loops: int | None = None) -> dict:
    """Time `fn` over `cases` ([args, kwargs], encoded). Returns `per_call_ns` (wall time, one
    per sample, averaged over the cases), `queued_share` (per sample: the share of it the process
    waited for its CPU behind something else), `loops` (passes per sample: found so one sample
    takes `min_time`, unless given or preparing fresh arguments would take over PREP_BUDGET:
    then `short` is true), whether every thread was pinned, and the thread count."""
    pinned = pin(cpu)
    saved_fd, saved_stdout = os.dup(1), sys.stdout
    sink = os.open(os.devnull, os.O_WRONLY)
    os.dup2(sink, 1)
    os.close(sink)
    sys.stdout = io.TextIOWrapper(io.FileIO(1, "w", closefd=False), write_through=True)
    try:
        calibrate = loops is None
        loops = min(MAX_LOOPS, loops or 1)
        short = False
        while calibrate:  # enough passes for one sample to take min_time
            elapsed, _, prep = run_passes(fn, cases, loops, fresh)
            if elapsed >= min_time * 1e9 or loops >= MAX_LOOPS:
                break
            grown = min(MAX_LOOPS, loops * 2 if elapsed < min_time * 1e9 / 4 else int(loops * min_time * 1e9 / max(elapsed, 1)) + 1)
            if prep * grown / loops > PREP_BUDGET:  # preparing the arguments would take too long
                short = True
                break
            loops = grown
        timed = [run_passes(fn, cases, loops, fresh) for _ in range(samples)]
    finally:
        sys.stdout.flush()
        sys.stdout = saved_stdout
        os.dup2(saved_fd, 1)
        os.close(saved_fd)
    return {"per_call_ns": [w / (loops * len(cases)) for w, _, _ in timed], "queued_share": [None if q is None else (q / w if w else 0.0) for w, q, _ in timed],
            "loops": loops, "short": short, "cpu": pinned, "all_pinned": all_pinned(pinned),
            "threads": threads()}
