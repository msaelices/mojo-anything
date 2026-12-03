"""Functions whose behavior depends on something besides their arguments, written the ways that
slip past a naive check."""

import functools
import getpass
import itertools
import os
import platform
import time as time_module
from datetime import date
from os import environ
from time import time

import sibling

import lazy_helper_marker  # noqa: F401  (imported at load time; the lazy one is below)


class _Counter:
    def __init__(self):
        self.n = 0

    def bump(self) -> int:
        self.n += 1
        return self.n


_state = _Counter()


@functools.lru_cache
def _cached_home() -> str:
    return os.environ.get("HOME", "")


@functools.cache
def _expensive_setup() -> int:
    time_module.sleep(1.0)
    return 0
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


def lazy_fresh(x: int) -> int:
    """Imports inside the call with the import system's folder cache cleared, so finding the
    module lists the folder during the call."""
    import importlib

    importlib.invalidate_caches()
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


class _Toggle:
    n = 0


def _flip() -> int:
    _Toggle.n += 1
    return _Toggle.n % 2


def toggle(x: int) -> int:
    return _flip() + x


def year(x: int) -> int:
    from datetime import datetime

    return datetime.now().year + x


def today_text(x: int) -> str:
    return str(date.today()) + str(x)


def env_via_sibling(x: int) -> str:
    return sibling.home() + str(x)


def env_via_cached_helper(x: int) -> str:
    return _cached_home() + str(x)


def where(x: int) -> str:
    return os.getcwd() + str(x)


def tilde(x: int) -> str:
    return os.path.expanduser("~") + str(x)


def naps(x: int) -> int:
    time_module.sleep(0.001)
    return x


def slowish(x: int) -> int:
    # Slow only the first time it ever runs (a marker next to the unit), so it times out in
    # one run and finishes in the other on any machine.
    marker = os.path.join(os.path.dirname(__file__), "slowish.marker")
    if not os.path.exists(marker):
        open(marker, "w").close()
        time_module.sleep(30)
    return x


def warm(x: int) -> int:
    return _expensive_setup() + x


def user_name(x: int) -> str:
    return getpass.getuser() + str(x)


def host(x: int) -> str:
    return platform.node() + str(x)


def uid(x: int) -> int:
    return os.getuid() + x


def computed_lookup(x: int) -> str:
    return getattr(os, "env" + "iron").get("USER", "") + str(x)


class Cfg:
    @staticmethod
    def user() -> str:
        return os.environ.get("USER", "")


def via_static_method(x: int) -> str:
    return Cfg.user() + str(x)


def data(x: int) -> str:
    with open(os.path.join(os.path.dirname(__file__), "data.txt")) as f:
        return f.read() + str(x)


def outside(x: int) -> str:
    with open("/etc/hostname" if os.path.exists("/etc/hostname") else "/etc/hosts") as f:
        return f.read()[:0] + str(x)


class _Settings:
    def lang(self) -> str:
        return os.environ.get("LANG", "")


_settings = _Settings()


def via_instance_method(x: int) -> str:
    return _settings.lang() + str(x)


def listing(x: int) -> int:
    return len(os.listdir(os.path.dirname(__file__))) * 0 + x


def maybe_fast(x: int) -> int:
    """Uses an optional module when there is one, as many libraries do."""
    try:
        import fastpath_optional

        return fastpath_optional.g(x)
    except ImportError:
        return x + 1
