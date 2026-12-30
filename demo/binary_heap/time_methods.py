"""Time the original's methods and the port's through its shim, per heap size (bench times only
what matches the recording, and the accepted known differences keep it from timing these).

From the repo root, after `bridge build demo/binary_heap/port`:

    taskset -c 3 pixi run python demo/binary_heap/time_methods.py
"""

import random
import sys
import timeit
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "port"), str(HERE / "original")]
import heap as original  # noqa: E402
import heap_port as port  # noqa: E402

random.seed(7)


def filled(module, values):
    h = module.BinaryHeap()
    for v in values:
        h.insert(v)
    return h


def fmt(seconds: float) -> str:
    return f"{seconds * 1e6:.1f} µs" if seconds < 1e-3 else f"{seconds * 1e3:.2f} ms"


print("| Calls | Heap size | Original | Port | Speedup |")
print("| --- | --- | ---: | ---: | ---: |")
for n in (10, 1_000, 100_000):
    values = [random.randint(-10**9, 10**9) for _ in range(n)]
    for label, work in (
        ("`insert` one value", lambda h: h.insert(0)),
        ("`remove_min` then `insert`", lambda h: (h.insert(h.remove_min()))),
    ):
        times = []
        for module in (original, port):
            h = filled(module, values)
            calls = 2000
            best = min(timeit.repeat(lambda: work(h), number=calls, repeat=5)) / calls
            times.append(best)
        print(f"| {label} | {n:,} | {fmt(times[0])} | {fmt(times[1])} | {times[0] / times[1]:.1f}x |")
    t = []
    for module in (original, port):
        t.append(min(timeit.repeat(lambda: filled(module, values), number=1, repeat=3)))
    print(f"| {n:,} × `insert` from empty | {n:,} | {fmt(t[0])} | {fmt(t[1])} | {t[0] / t[1]:.1f}x |")
