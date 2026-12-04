"""Speed fixtures: a call that never ends, noise on stdout and stderr, a helper, files."""

import os
import sys


def count_to(n: int) -> int:
    total = 0
    for i in range(n):  # generated n reaches 2**63: never ends
        total += i
    return total


def tiny(a: int, b: int) -> int:
    return helper(a) + b


def helper(a: int) -> int:
    return a * 2


def noisy(a: int) -> int:
    print("noise on stdout")
    sys.stderr.write("noise on stderr\n")
    os.write(1, b"raw noise on fd 1\n")
    os.write(2, b"raw noise on fd 2\n")
    return a


def touch(name: str) -> int:
    with open("speed-probe-" + name.replace("/", "_")[:20], "a") as f:  # relative: a scratch folder
        f.write("x")
    return len(name)


def is_even(n: int) -> bool:
    return True if n == 0 else is_odd(abs(n) - 1) if abs(n) < 50 else n % 2 == 0


def is_odd(n: int) -> bool:
    return False if n == 0 else is_even(abs(n) - 1) if abs(n) < 50 else n % 2 == 1


def crunch(n: int) -> int:
    total = 0
    for i in range(min(abs(n), 10**6)):
        total = (total + i * i) % 1000003
    return total


def total(xs: list[float]) -> float:
    return sum(xs)
