"""What a port imports to call Python code: `python_call`, and nothing else a port could reach
through it (docs/bridge.md, Raising Python exceptions).

Mojo turns a Python exception into an `Error` holding only its text (`str(exception)`): the class
is lost. `python_call` keeps the exception, and the shim (`bridge_runtime.call`) raises it again
when the port's error carries the same text.
"""

import threading as _threading

_raised = _threading.local()


def python_call(function, *args, **kwargs):
    """Call Python code so that an exception it raises reaches the port's caller as itself."""
    try:
        return function(*args, **kwargs)
    except Exception as e:
        _raised.exception = e
        raise
