"""A pytest plugin that captures the calls a test suite makes to the unit: `record --from-tests`.

Loaded into the test run with `-p mojo_anything._capture`; never imported by the parent. When it
is imported (before any conftest or test module) it replaces the unit's public functions with
wrappers, so both `import unit` and `from unit import f` get the wrapper. A wrapper writes down
the arguments of an outermost call into the unit as they were before the call, then calls the
original. Calls the unit makes to itself while a test's call runs (recursion, one public function
calling another) are not captured, and the recursion limit is raised by the frames the wrapper
adds, so a test sees the same results as without the plugin. Calls made later, from a generator
the unit returned or a thread it started, are captured: they are real calls too.

Only the arguments are kept; `record` runs them again on the original in a fresh process, so
fixtures and mocks of the test run never leak into the recording. Configured by environment
variables (see `_capture_env`); writes one JSON file when the run ends.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import io
import json
import os
import random
import sys
import threading
from collections import Counter, defaultdict

from mojo_anything import _worker
from mojo_anything._capture_env import ENV_LIMIT, ENV_ONLY, ENV_OUT, ENV_SEED, ENV_TARGET
from mojo_anything.cases import UnencodableValue, encode_value


class Capture:
    """Distinct calls per function, reservoir-sampled over the whole run (not the first N)."""

    def __init__(self, limit: int, seed: int):
        self.limit = limit
        self.rng = random.Random(seed)
        self.lock = threading.Lock()
        self.kept: dict[str, list[dict]] = defaultdict(list)
        self.distinct: Counter = Counter()  # distinct calls seen per function
        self.calls: Counter = Counter()  # every outermost call seen per function
        self.skipped: Counter = Counter()  # reason -> calls that could not be written down
        self.known: set[bytes] = set()  # digests of the distinct calls
        self.error: str | None = None
        self.module = None

    def add(self, fn: str, args: tuple, kwargs: dict) -> None:
        try:
            line = {"fn": fn, "args": [encode_value(a) for a in args], "kwargs": {k: encode_value(v) for k, v in kwargs.items()}}
        except UnencodableValue:
            reason = _why_unencodable(list(args) + list(kwargs.values()))
        except RecursionError:
            reason = "an argument nested too deeply or containing itself"
        else:
            reason = None
        with self.lock:
            self.calls[fn] += 1
            if reason is not None:
                self.skipped[reason] += 1
                return
            key = hashlib.sha256(json.dumps(line, sort_keys=True).encode()).digest()
            if key in self.known:
                return
            self.known.add(key)
            self.distinct[fn] += 1
            kept = self.kept[fn]
            if len(kept) < self.limit:
                kept.append(line)
            else:
                j = self.rng.randrange(self.distinct[fn])
                if j < self.limit:
                    kept[j] = line

    def result(self) -> dict:
        return {
            "error": self.error,
            "calls": [line for fn in sorted(self.kept) for line in self.kept[fn]],
            "seen": dict(sorted(self.calls.items())),
            "distinct": dict(sorted(self.distinct.items())),
            "skipped": dict(sorted(self.skipped.items())),
        }


def _why_unencodable(values: list) -> str:
    """A short reason, for the summary, for the first value that cannot be recorded."""
    for value in values:
        try:
            encode_value(value)
        except UnencodableValue:
            if isinstance(value, io.IOBase):
                return "an open file"
            if callable(value):
                return "a callable (a callback or a mock)"
            return f"a value of type {type(value).__qualname__}"
        except RecursionError:
            return "an argument nested too deeply or containing itself"
    return "a value record cannot hold"


_inside = threading.local()


class _Limit:
    """The recursion limit is per interpreter, not per thread: raise it while any thread is
    inside the unit, and put it back when the last one leaves, unless the unit changed it."""

    lock = threading.Lock()
    active = 0
    original = raised = 0

    @classmethod
    def enter(cls) -> None:
        with cls.lock:
            if cls.active == 0:
                cls.original = sys.getrecursionlimit()
                cls.raised = cls.original * 2
                sys.setrecursionlimit(cls.raised)
            cls.active += 1

    @classmethod
    def leave(cls) -> None:
        with cls.lock:
            cls.active -= 1
            if cls.active == 0 and sys.getrecursionlimit() == cls.raised:
                sys.setrecursionlimit(cls.original)


def _wrap(capture: Capture, name: str, fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if getattr(_inside, "depth", 0):
            return fn(*args, **kwargs)  # the unit calling itself: not a test's call
        try:
            capture.add(name, args, kwargs)
        except Exception as e:  # noqa: BLE001 - capturing must never change what the test sees
            capture.error = capture.error or f"capturing a call to {name} failed: {type(e).__name__}: {e}"
        # Each recursive call now goes through one extra frame (this wrapper): allow for it.
        _Limit.enter()
        _inside.depth = 1
        try:
            return fn(*args, **kwargs)
        finally:
            _inside.depth = 0
            _Limit.leave()

    return wrapper


def _install(capture: Capture, target: str) -> None:
    module = _worker.load(target)
    # Every public function is wrapped, as before, so a call the unit makes to itself is never taken
    # for a test's; a private one too when --fn names it. record keeps only the functions asked for.
    named = {n for n in os.environ.get(ENV_ONLY, "").split(",") if n}
    for name, fn in list(vars(module).items()):
        if not (_worker._exported(name, fn, module, None) or (name in named and _worker._exported(name, fn, module, [name]))):
            continue
        setattr(module, name, _wrap(capture, name, fn))
    capture.module = module


def _try_install() -> str | None:
    """Install the wrappers; return why that failed, or None."""
    try:
        _install(_capture, os.environ[ENV_TARGET])
    except Exception as e:  # noqa: BLE001 - reported in the result, and record fails
        return f"could not import {os.environ[ENV_TARGET]} in the test run: {type(e).__name__}: {e}"
    return None


def _other_copies(module) -> list[str]:
    """Names under which the tests imported the unit's file again, as a separate module whose
    functions the wrappers do not see."""
    path = os.path.realpath(module.__file__)
    return sorted(
        name for name, other in list(sys.modules.items())
        if other is not module and getattr(other, "__file__", None) and os.path.realpath(other.__file__) == path
    )


_capture = Capture(int(os.environ.get(ENV_LIMIT, "500")), int(os.environ.get(ENV_SEED, "0")))
# Install at plugin import, before any conftest can bind a name from the unit. A unit importable
# only once a conftest has set sys.path up is retried when pytest is configured.
_failed = _try_install() if os.environ.get(ENV_TARGET) else "no unit to capture"


def pytest_configure(config):
    global _failed
    if _failed and os.environ.get(ENV_TARGET):
        _failed = _try_install()


def pytest_unconfigure(config):
    _capture.error = _capture.error or _failed
    if _capture.error is None and _capture.module is not None:
        copies = _other_copies(_capture.module)
        if copies:
            _capture.error = (f"the tests also import the unit as {', '.join(copies)}: calls through that name are not seen. "
                              f"Record the unit under the name the tests use")
    out = os.environ.get(ENV_OUT)
    if out:
        partial = out + ".partial"
        with open(partial, "w", encoding="utf-8") as f:
            json.dump(_capture.result(), f)
        os.replace(partial, out)
