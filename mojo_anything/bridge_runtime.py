"""What a generated Python shim (`<module>_port.py`) uses to call the Mojo port.

The shim has the original's exact signature, so arguments, keywords and defaults bind exactly as
they would in the original; then each value is checked against the port's Mojo type, the port is
called, and an error the port raises is turned back into the Python exception it names.

A port raises a Python exception by raising `Error("ValueError: message")`. An error that names
no Python exception, or a value the port's types cannot take, raises one of the two classes
below: they never match a recorded exception.
"""

from __future__ import annotations

import builtins
import importlib.util
import re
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


def load_extension(shim_file: str, name: str):
    """Import the built extension next to the shim."""
    folder = Path(shim_file).resolve().parent
    candidates = sorted(folder.glob(f"{name}.*so")) + sorted(folder.glob(f"{name}.*pyd"))
    if not candidates:
        raise ImportError(f"{name} is not built: run `python -m mojo_anything.bridge build {folder}`")
    spec = importlib.util.spec_from_file_location(name, candidates[0])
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


def exception_for(message: str) -> BaseException:
    """The Python exception a port's error message names, or `PortError`."""
    match = _NAMED.match(message)
    if match:
        cls = getattr(builtins, match.group(1), None)
        if isinstance(cls, type) and issubclass(cls, BaseException) and cls not in (PortCannotTake, PortError):
            text = match.group(2)
            return cls(text) if text is not None else cls()
    return PortError(message)


def call(function, *args):
    """Call the port; turn a raised Mojo `Error` into the exception it names."""
    try:
        return function(*args)
    except Exception as e:  # noqa: BLE001 - every error from the extension is a Mojo Error
        if type(e) is not Exception:
            raise  # raised by Python code the port called back into: keep it as it is
        raise exception_for(str(e)) from None
