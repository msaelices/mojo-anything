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


CHUNK_BYTES = 64 << 20  # fresh argument copies prepared at once, at most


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


def _run(fn, batch: list) -> tuple[int, int]:
    """(wall, CPU) nanoseconds the calls took."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        start, cpu_start = time.perf_counter_ns(), time.process_time_ns()
        for args, kwargs in batch:
            try:
                fn(*args, **kwargs)
            except BaseException:  # noqa: BLE001 - raising is part of what the function does
                pass
        return time.perf_counter_ns() - start, time.process_time_ns() - cpu_start
    finally:
        if enabled:
            gc.enable()


def run_passes(fn, cases: list, loops: int, fresh: bool) -> tuple[int, int]:
    """Time `loops` passes over the calls. A function that changes its arguments (the
    recording's args_after say so) gets fresh copies for every call, made before the clock
    starts, in chunks of at most CHUNK_BYTES; any other gets the same decoded ones."""
    once = _decoded(cases)
    if not fresh:
        return _run(fn, once * loops)
    blob = pickle.dumps(once)  # copies through pickle: C code, far cheaper than decoding again
    per_chunk = max(1, CHUNK_BYTES // max(len(blob), 1))
    wall = cpu = 0
    done = 0
    while done < loops:
        n = min(per_chunk, loops - done)
        w, c = _run(fn, [call for _ in range(n) for call in pickle.loads(blob)])
        wall, cpu, done = wall + w, cpu + c, done + n
    return wall, cpu


def time_calls(fn, cases: list, *, min_time: float, samples: int, cpu: int | None, fresh: bool = True, loops: int | None = None) -> dict:
    """Time `fn` over `cases` ([args, kwargs], encoded). Returns `per_call_ns` (wall time, one
    per sample, averaged over the cases), `cpu_share` (CPU time over wall time, per sample: under
    1 when the process waited for its CPU), `loops` (passes per sample: found so one sample takes
    `min_time`, unless given), whether every thread was pinned, and the thread count."""
    pinned = pin(cpu)
    saved_fd, saved_stdout = os.dup(1), sys.stdout
    sink = os.open(os.devnull, os.O_WRONLY)
    os.dup2(sink, 1)
    os.close(sink)
    sys.stdout = io.TextIOWrapper(io.FileIO(1, "w", closefd=False), write_through=True)
    try:
        calibrate = loops is None
        loops = min(MAX_LOOPS, loops or 1)
        while calibrate:  # enough passes for one sample to take min_time
            elapsed, _ = run_passes(fn, cases, loops, fresh)
            if elapsed >= min_time * 1e9 or loops >= MAX_LOOPS:
                break
            loops = min(MAX_LOOPS, loops * 2 if elapsed < min_time * 1e9 / 4 else int(loops * min_time * 1e9 / max(elapsed, 1)) + 1)
        timed = [run_passes(fn, cases, loops, fresh) for _ in range(samples)]
    finally:
        sys.stdout.flush()
        sys.stdout = saved_stdout
        os.dup2(saved_fd, 1)
        os.close(saved_fd)
    return {"per_call_ns": [w / (loops * len(cases)) for w, _ in timed], "cpu_share": [c / w if w else 1.0 for w, c in timed],
            "loops": loops, "cpu": pinned, "all_pinned": all_pinned(pinned), "threads": threads()}
