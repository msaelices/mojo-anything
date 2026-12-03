"""A pytest plugin that captures the calls a test suite makes to the unit: `record --from-tests`.

Loaded into the test run with `-p mojo_anything._capture`; never imported by the parent's logic.
It replaces the unit's public functions with wrappers before the tests are collected, so both
`import unit` and `from unit import f` get the wrapper. A wrapper writes down the arguments as
they were before the call and then calls the original, untouched: it never changes what the
test sees. Only the arguments are kept; `record` runs them again on the original in a fresh
process, so fixtures and mocks of the test run never leak into the recording.

Configured by environment variables (`MOJO_ANYTHING_CAPTURE_*`); writes one JSON file when the
run ends.
"""

from __future__ import annotations

import functools
import inspect
import io
import json
import os
import random
from collections import Counter, defaultdict

from mojo_anything import _worker
from mojo_anything.cases import UnencodableValue, encode_value

ENV_TARGET = "MOJO_ANYTHING_CAPTURE_TARGET"
ENV_OUT = "MOJO_ANYTHING_CAPTURE_OUT"
ENV_LIMIT = "MOJO_ANYTHING_CAPTURE_LIMIT"
ENV_SEED = "MOJO_ANYTHING_CAPTURE_SEED"


class Capture:
    """Distinct calls per function, reservoir-sampled over the whole run (not the first N)."""

    def __init__(self, limit: int, seed: int):
        self.limit = limit
        self.rng = random.Random(seed)
        self.kept: dict[str, list[dict]] = defaultdict(list)
        self.distinct: Counter = Counter()  # distinct calls seen per function
        self.calls: Counter = Counter()  # every call seen per function
        self.skipped: Counter = Counter()  # reason -> calls that could not be written down
        self.known: set[str] = set()
        self.error: str | None = None

    def add(self, fn: str, args: tuple, kwargs: dict) -> None:
        self.calls[fn] += 1
        try:
            line = {"fn": fn, "args": [encode_value(a) for a in args], "kwargs": {k: encode_value(v) for k, v in kwargs.items()}}
        except UnencodableValue:
            self.skipped[_why_unencodable(list(args) + list(kwargs.values()))] += 1
            return
        except RecursionError:
            self.skipped["an argument that contains itself (a cycle)"] += 1
            return
        key = json.dumps(line, sort_keys=True)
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
                return "a function or other callable (a callback)"
            return f"a value of type {type(value).__qualname__}"
        except RecursionError:
            return "an argument that contains itself (a cycle)"
    return "a value record cannot hold"


def _wrap(capture: Capture, name: str, fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            capture.add(name, args, kwargs)
        except Exception as e:  # noqa: BLE001 - capturing must never change what the test sees
            capture.error = capture.error or f"capturing a call to {name} failed: {type(e).__name__}: {e}"
        return fn(*args, **kwargs)

    return wrapper


def _install(capture: Capture, target: str) -> None:
    module = _worker.load(target)
    for name, fn in list(vars(module).items()):
        if name.startswith("_") or not inspect.isfunction(fn) or fn.__module__ != module.__name__:
            continue
        setattr(module, name, _wrap(capture, name, fn))


def _try_install() -> str | None:
    """Install the wrappers; return why that failed, or None."""
    try:
        _install(_capture, os.environ[ENV_TARGET])
    except Exception as e:  # noqa: BLE001 - reported in the result, and record fails
        return f"could not import {os.environ[ENV_TARGET]} in the test run: {type(e).__name__}: {e}"
    return None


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
    out = os.environ.get(ENV_OUT)
    if out:
        with open(out, "w", encoding="utf-8") as f:
            json.dump(_capture.result(), f)
