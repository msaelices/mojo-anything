"""A small unit for record's tests: pure functions, mutation, printing, errors, and functions
record must leave out."""

import os
import time

from helpers import clean

SEPARATORS = ["-", "_"]  # read only: fine
_CACHE = {}  # written by memo below: module state


def slugify(text: str, sep: str = "-", *, max_length: int | None = None) -> str:
    words = [w for w in clean(text).replace(".", " ").split() if w.isalnum()]
    slug = sep.join(words)
    return slug if max_length is None else slug[:max_length]


def add(a, b):
    return a + b


def divide(a: int, b: int) -> float:
    return a / b


def sort_in_place(xs: list[int]) -> None:
    xs.sort()


def shout(text: str) -> int:
    print(text.upper())
    return len(text)


def pick_separator(i: int) -> str:
    return SEPARATORS[i % len(SEPARATORS)]


def hang(n: int) -> int:
    while n == 7:
        pass
    return n


def numbers(n: int):
    yield from range(n)


def total(*values: int) -> int:
    return sum(values)


def apply(fn, x: int) -> int:
    return fn(x)


def home() -> str:
    return os.environ.get("HOME", "")


def now() -> float:
    return time.time()


def memo(key: str) -> int:
    _CACHE[key] = _CACHE.get(key, 0) + 1
    return _CACHE[key]


def remember(x: int, seen=[]) -> int:
    seen.append(x)
    return len(seen)


def parse_int(text: str) -> int:
    return int(text)


def make_object(x: int) -> object:
    return object()


def _private(x: int) -> int:
    return x
