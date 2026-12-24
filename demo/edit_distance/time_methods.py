"""Time the original's methods and the port's through its shim, per word size (bench times the recorded mix).

From the repo root, after `bridge build demo/edit_distance/port`:

    taskset -c 3 pixi run python demo/edit_distance/time_methods.py
"""

import random
import sys
import timeit
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "port"), str(HERE / "original")]
import edit_distance as original  # noqa: E402
import edit_distance_port as port  # noqa: E402

random.seed(7)


def word(n: int, alphabet: str = "abcdefghij") -> str:
    return "".join(random.choice(alphabet) for _ in range(n))


ROWS = [
    ("6 × 7 (`kitten`/`sitting`)", "kitten", "sitting"),
    ("30 × 30", word(30), word(30)),
    ("100 × 100", word(100), word(100)),
    ("400 × 400", word(400), word(400)),
    ("60 × 60, accents, CJK and emoji", word(60, "aé日😀"), word(60, "aé日😀")),
]


def best(call) -> float:
    number, _ = timeit.Timer(call).autorange()
    return min(timeit.repeat(call, number=number, repeat=5)) / number


def shown(seconds: float) -> str:
    return f"{seconds * 1e6:.1f} µs" if seconds < 1e-3 else f"{seconds * 1e3:.2f} ms"


def main() -> None:
    sys.setrecursionlimit(5000)  # the original's top-down method recurses once per code point
    print("| Method | Words | Original | Port | Speedup |\n| --- | --- | ---: | ---: | ---: |")
    for method in ("min_dist_bottom_up", "min_dist_top_down"):
        o, p = original.EditDistance(), port.EditDistance()
        for label, a, b in ROWS:
            if method == "min_dist_top_down" and len(a) > 200:
                continue
            assert getattr(o, method)(a, b) == getattr(p, method)(a, b)
            to, tp = best(lambda: getattr(o, method)(a, b)), best(lambda: getattr(p, method)(a, b))
            print(f"| `{method}` | {label} | {shown(to)} | {shown(tp)} | {to / tp:.0f}x |")
    p = port.EditDistance()
    p.min_dist_bottom_up(word(100), word(100))
    print(f"\nreading fields after a 100 × 100 call: dp {shown(best(lambda: p.dp))}, word1 {shown(best(lambda: p.word1))}")


if __name__ == "__main__":
    main()
