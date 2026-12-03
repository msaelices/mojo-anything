"""Functions whose behavior depends on something besides their arguments, written the ways that
slip past a naive check."""

import itertools
import os
from os import environ
from time import time

import lazy_helper_marker  # noqa: F401  (imported at load time; the lazy one is below)


class _Counter:
    def __init__(self):
        self.n = 0

    def bump(self) -> int:
        self.n += 1
        return self.n


_state = _Counter()
_ticks = itertools.count()


def home_via_name(x: int) -> str:
    return environ.get("HOME", "") + str(x)


def clock_via_name(x: int) -> float:
    return time() + x


def _helper_clock() -> float:
    return time()


def clock_via_helper(x: int) -> float:
    return _helper_clock() + x


def _helper_env() -> str:
    return os.environ.get("HOME", "")


def env_via_helper(x: int) -> str:
    return _helper_env() + str(x)


def via_method(x: int) -> int:
    return _state.bump() + x


def via_count(x: int) -> int:
    return next(_ticks) + x


def lazy(x: int) -> int:
    import lazy_dep

    return lazy_dep.double(x)


def selfref(x: int) -> list:
    a = []
    a.append(a)
    return a


def read_stdin(x: int) -> bytes:
    return os.read(0, 20)


def same(a: int, b: int) -> bool:
    return a == b
