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


def pin(cpu: int | None) -> int | None:
    """Run this process on one CPU; return it, or None where that cannot be done."""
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


def _batch(cases: list, loops: int, fresh: bool) -> list:
    """The calls of `loops` passes. Fresh arguments for every call only when the function changes
    them (the recording's args_after say so); otherwise the same decoded ones, which is far
    cheaper to prepare."""
    once = [([decode_value(a) for a in args], {k: decode_value(v) for k, v in kwargs.items()}) for args, kwargs in cases]
    if not fresh:
        return once * loops
    blob = pickle.dumps(once)  # copies through pickle: C code, far cheaper than decoding again
    return [call for _ in range(loops) for call in pickle.loads(blob)]


def _run(fn, batch: list) -> int:
    enabled = gc.isenabled()
    gc.disable()
    try:
        start = time.perf_counter_ns()
        for args, kwargs in batch:
            try:
                fn(*args, **kwargs)
            except BaseException:  # noqa: BLE001 - raising is part of what the function does
                pass
        return time.perf_counter_ns() - start
    finally:
        if enabled:
            gc.enable()


def time_calls(fn, cases: list, *, min_time: float, samples: int, cpu: int | None, fresh: bool = True, loops: int | None = None) -> dict:
    """Time `fn` over `cases` ([args, kwargs], encoded). Returns `per_call_ns` (one per sample,
    averaged over the cases), `loops` (passes over the cases per sample: found so one sample
    takes `min_time`, unless given), the CPU it ran on and the threads the process had
    afterwards."""
    pinned = pin(cpu)
    saved_fd, saved_stdout = os.dup(1), sys.stdout
    sink = os.open(os.devnull, os.O_WRONLY)
    os.dup2(sink, 1)
    os.close(sink)
    sys.stdout = io.TextIOWrapper(io.FileIO(1, "w", closefd=False), write_through=True)
    try:
        calibrate = loops is None
        loops = loops or 1
        while calibrate:  # enough passes for one sample to take min_time
            elapsed = _run(fn, _batch(cases, loops, fresh))
            if elapsed >= min_time * 1e9 or loops >= MAX_LOOPS:
                break
            loops = min(MAX_LOOPS, loops * 2 if elapsed < min_time * 1e9 / 4 else int(loops * min_time * 1e9 / max(elapsed, 1)) + 1)
        per_call = [_run(fn, _batch(cases, loops, fresh)) / (loops * len(cases)) for _ in range(samples)]
    finally:
        sys.stdout.flush()
        sys.stdout = saved_stdout
        os.dup2(saved_fd, 1)
        os.close(saved_fd)
    return {"per_call_ns": per_call, "loops": loops, "cpu": pinned, "threads": threads()}
