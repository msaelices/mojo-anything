"""What a port imports to call Python code: `python_call`, and nothing else a port could reach
through it (docs/bridge.md, Raising Python exceptions).

Mojo turns a Python exception into an `Error` holding only its text (`str(exception)`): the class
is lost. `python_call` keeps the exception, and the shim (`bridge_runtime.call`) raises it again
when the port's error carries the same text.
"""

import threading as _threading

_raised = _threading.local()


class UnreadableText(Exception):
    """What `python_call` raises in place of an exception whose text Mojo cannot read whole."""


def _readable(exception):
    """The exception's text if Mojo reads it whole, else None. Mojo aborts the process on a text
    `str()` fails to give or that is not valid UTF-8 (a lone surrogate), and stops at a NUL."""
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
    except Exception as e:
        text = _readable(e)
        if text is None:
            text = f"unreadable text of a Python {type(e).__name__}, kept by python_call"
            _raised.exception, _raised.text = e, text
            raise UnreadableText(text) from None
        _raised.exception, _raised.text = e, text
        raise
