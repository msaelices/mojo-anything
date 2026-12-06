"""What a port imports to call Python code: `python_call`, and nothing else a port could reach
through it (docs/bridge.md, Raising Python exceptions).

Mojo turns a Python exception into an `Error` holding only its text (`str(exception)`): the class
is lost. `python_call` keeps the exception, and the shim (`bridge_runtime.call`) raises it again
when the port's error carries the same text.
"""

import itertools as _itertools
import threading as _threading

_raised = _threading.local()
_serial = _itertools.count(1)  # next() on it is atomic: two threads never share a number


class PythonError(Exception):
    """What `python_call` raises in place of the exception: its text, read once, as Mojo reads it."""


def _readable(exception):
    """The exception's text if Mojo reads it whole, else None. Mojo aborts the process on a text
    `str()` fails to give or that is not valid UTF-8 (a lone surrogate), and the text is cut at a
    NUL on its way back to Python."""
    try:
        text = str(exception)
        text.encode("utf-8")
    except Exception:  # noqa: BLE001 - any failure here is an abort in Mojo
        return None
    return None if "\0" in text else text


def python_call(function, *args, **kwargs):
    """Call Python code so that an exception it raises reaches the port's caller as itself."""
    try:
        return function(*args, **kwargs)
    except BaseException as e:
        text = _readable(e)
        if text is None:
            # Unique, so two kept exceptions of the same class are never taken for each other.
            text = f"unreadable text of a Python exception, kept by python_call (#{next(_serial)})"
        if isinstance(e, Exception):
            _raised.exception, _raised.text = e, text
        else:  # not kept (KeyboardInterrupt, SystemExit): the shim gives PortError, not an older one
            _raised.exception = None
        # Mojo reads this text, not str(e) a second time, which could fail where the first did not.
        raise PythonError(text) from None
