"""What a generated Python shim (`<module>_port.py`) uses to call the Mojo port.

The shim has the original's exact signature, so arguments, keywords and defaults bind exactly as
they would in the original; then each value is checked against the port's Mojo type, the port is
called, and an error the port raises is turned back into the Python exception it names.

A port raises a Python exception by raising `Error("ValueError: message")`. An error that names
no Python exception, or a value the port's types cannot take, raises one of the two classes
below: they never match a recorded exception. Python code the port calls through `python_call`
raises its own exception, class and arguments kept.
"""

from __future__ import annotations

from mojo_anything import command

import builtins
import importlib.util
import re
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

from mojo_anything import mojo_types

_NAMED = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?::\s?(.*))?$", re.DOTALL)


class PortCannotTake(TypeError):
    """An argument the port's Mojo types cannot hold. Not behavior of the original: `diff` counts
    it as a difference, never as a match for a recorded TypeError."""


class PortError(Exception):
    """The port raised an `Error` that names no Python exception."""


def load_extension(shim_file: str, filename: str):
    """Import exactly the built extension `filename` next to the shim (never another file that
    happens to match the module name)."""
    path = Path(shim_file).resolve().parent / filename
    if not path.is_file():
        raise ImportError(f"{filename} is not built: run `{command('bridge')} build {path.parent}`")
    name = filename.split(".")[0]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=None)
def _type(text: str) -> mojo_types.MojoType:
    return mojo_types.parse(text)


def check(value: Any, mojo_type: str, fn: str, param: str) -> None:
    why = mojo_types.fits(value, _type(mojo_type))
    if why:
        raise PortCannotTake(f"the port of {fn} takes {param}: {mojo_type}, got {why}; if the original takes it, declare {param} as PythonObject in port.mojo and run bridge refresh")


def exception_for(message: str) -> Exception:
    """The Python exception a port's error message names, or `PortError`.

    Only builtin `Exception` subclasses that take a message: `SystemExit`, `KeyboardInterrupt`
    and other `BaseException`s, and exceptions built from several arguments
    (`UnicodeDecodeError`, `ExceptionGroup`), give `PortError`.
    """
    match = _NAMED.match(message)
    if match:
        cls = getattr(builtins, match.group(1), None)
        if isinstance(cls, type) and issubclass(cls, Exception) and cls not in (PortCannotTake, PortError):
            text = match.group(2)
            try:
                return cls(text) if text is not None else cls()
            except Exception:  # noqa: BLE001 - needs other arguments
                pass
    return PortError(message)


def distinct(values: tuple, mutated: list[str], names: list[str], fn: str) -> None:
    """Refuse the same object passed for a list the port changes and another parameter: the port
    gets two copies, the original one object."""
    for name in mutated:
        i = names.index(name)
        for j, other in enumerate(values):
            if j != i and other is values[i]:
                raise PortCannotTake(f"{fn} gets the same list for {name} and {names[j]}; the port changes copies, so it cannot share the change")


_raised = threading.local()


def python_call(function, *args, **kwargs):
    """For a port: call Python code so that an exception it raises reaches the caller as itself.

    Mojo turns a Python exception into an `Error` holding only its text (`str(exception)`): the
    class is lost. This keeps the exception, and `call` raises it again when the port's error
    carries the same text, so a port that lets it propagate raises what the original raises.
    """
    try:
        return function(*args, **kwargs)
    except Exception as e:
        _raised.exception = e
        raise


def call(function, *args):
    """Call the port; turn the error it raised into the exception it names, or into the Python
    exception it let through from `python_call`. Every exception from the extension arrives as a
    plain Exception carrying the Mojo error's text."""
    _raised.exception = None
    try:
        return function(*args)
    except Exception as e:  # noqa: BLE001
        kept = getattr(_raised, "exception", None)
        if kept is None or str(kept) != str(e):
            raise exception_for(str(e)) from None
    finally:
        _raised.exception = None  # one the port caught and handled is not kept past the call
    # Raised outside the except clause, so it keeps its own __cause__ and __context__.
    raise kept.with_traceback(None)


def unwrap(value: Any) -> Any:
    """A shim instance as the Mojo value it wraps (docs/classes.md); lists and tuples inside too."""
    obj = getattr(type(value), "__slots__", ())
    if "_mojo_anything_obj" in obj:
        return value._mojo_anything_obj
    if isinstance(value, list):
        return [unwrap(v) for v in value]
    if isinstance(value, tuple):
        return tuple(unwrap(v) for v in value)
    return value


def frozen(value: Any) -> Any:
    """A field read through the shim: a read-only view of a container, so a caller's change fails
    loudly instead of changing a copy (docs/classes.md, Aliasing)."""
    import types

    if isinstance(value, list):
        return FrozenList(value)
    if isinstance(value, set):
        return frozenset(value)
    if isinstance(value, dict):
        return types.MappingProxyType(value)
    return value


class FrozenList(list):
    """A list field read through the shim: equal to the list, but a change raises (the port's
    instance would not see it)."""

    def _refuse(self, *args, **kwargs):
        raise AttributeError("a list read from a ported instance is a read-only copy: the instance would not see the change")

    append = extend = insert = pop = remove = clear = sort = reverse = __setitem__ = __delitem__ = __iadd__ = __imul__ = _refuse
