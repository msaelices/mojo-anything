"""The runtime a port runs with: bridge copies this file, unchanged, into every port folder as
`_mojo_<module>_rt.py`, so a port needs neither mojo-anything nor anything but Python's standard
library (docs/bridge.md, What a port ships). `bridge check` refuses a copy that differs from the
one its version writes. Keep this file standard library only: gate runs the port without
mojo-anything importable.

The generated shim (`<module>_port.py`) has the original's exact signature, so arguments,
keywords and defaults bind exactly as they would in the original; then each value is checked
against the port's Mojo type (`check`), the port is called (`call`), and an error the port raises
is turned back into the Python exception it names.

A port raises a Python exception by raising `Error("ValueError: message")`. An error that names
no Python exception, or a value the port's types cannot take, raises one of the two classes
below: they never match a recorded exception. Python code the port calls through `python_call`
raises its own exception, class and arguments kept.
"""

from __future__ import annotations

import array
import builtins
import importlib.util
import itertools
import re
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------------------------
# Mojo types, as written in the port's signatures, and whether a Python value fits one
# ---------------------------------------------------------------------------------------------

SCALARS = {"Int": int, "Float64": float, "Bool": bool, "String": str}
SUPPORTED = "Int, Float64, Bool, String, PythonObject, NoneType (returns only), List[UInt8] (a bytes; `mut`, a bytearray), `mut List[E]` for an array.array parameter (E its typecode's element: Int8 to UInt64, Float32, Float64), `Span[E, _]` for a memoryview or NumPy array parameter (read in place), List[T] and Optional[T] of Int, Float64, Bool or String, List[List[T]] and List[List[List[T]]] of those, and Tuple[T, ...] of the four or PythonObject"
INT_MIN, INT_MAX = -(2**63), 2**63 - 1
# What an array.array's items are in Mojo, by typecode: `l` and `L` are 4 or 8 bytes by platform.
ARRAY_ELEMENTS = ("Int8", "UInt8", "Int16", "UInt16", "Int32", "UInt32", "Int64", "UInt64", "Float32", "Float64")


def view_element(view: memoryview) -> str | tuple[None, str]:
    """The Mojo element type of a memoryview a port reads in place (one dimension, C-contiguous,
    a native numeric format: `@i` is `i`), or (None, why not)."""
    try:
        fmt, ndim, contiguous = view.format, view.ndim, view.c_contiguous
    except ValueError:
        return None, "a released memoryview"
    if ndim != 1:
        return None, f"a memoryview of {ndim} dimensions (only one is taken)"
    if not contiguous:
        return None, "a memoryview with strides (only a C-contiguous one is taken)"
    typecode = fmt[1:] if fmt.startswith("@") else fmt
    element = array_element(typecode) if len(typecode) == 1 else None
    return element if element else (None, f"a memoryview of format {fmt!r} (only the native numeric ones)")


def ndarray_element(value: Any) -> str | tuple[None, str]:
    """The Mojo element type of a NumPy array a port reads in place (one dimension, C-contiguous,
    a native fixed-width int or float32/float64 dtype), or (None, why not)."""
    if value.ndim != 1:
        return None, f"a NumPy array of {value.ndim} dimensions (only one is taken)"
    if not value.flags.c_contiguous:
        return None, "a NumPy array with strides (only a C-contiguous one is taken)"
    dtype = value.dtype
    if dtype.byteorder not in "=|":
        return None, f"a NumPy array of non-native byte order ({dtype.str})"
    if dtype.kind not in "iuf" or dtype.itemsize not in ((4, 8) if dtype.kind == "f" else (1, 2, 4, 8)):
        return None, f"a NumPy array of dtype {dtype.name} (only fixed-width ints, float32 and float64)"
    if not value.flags.aligned:
        return None, "a NumPy array whose items are not aligned (a Mojo span reads aligned ones)"
    return {"i": "Int", "u": "UInt", "f": "Float"}[dtype.kind] + str(8 * dtype.itemsize)


def _is_ndarray(value: Any) -> bool:
    t = type(value)
    return t.__name__ == "ndarray" and t.__module__ == "numpy"


def array_element(typecode: str) -> str | None:
    """The Mojo element type of an array of `typecode`; None for a non-numeric one."""
    if typecode not in "bBhHiIlLqQfd":
        return None
    size = array.array(typecode).itemsize
    if typecode in "fd":
        return "Float32" if size == 4 else "Float64"
    return ("Int" if typecode.islower() else "UInt") + str(8 * size)


class UnsupportedType(ValueError):
    pass


@dataclass(frozen=True)
class MojoType:
    name: str  # Int, Float64, Bool, String, PythonObject, NoneType, List, Optional, Tuple, Bytes, ByteArray, Array, View
    args: tuple[MojoType, ...] = ()

    def __str__(self) -> str:
        # A `bytes`, and a `bytearray` (`mut`, written back): their own types here, so nothing
        # takes them for a list. Both are `List[UInt8]` in Mojo.
        if self.name in ("Bytes", "ByteArray"):
            return "List[UInt8]"
        if self.name == "Array":  # an array.array (`mut`, written back), its element type the typecode's
            return f"List[{self.args[0].name}]"
        if self.name in ("View", "NDArray"):  # a memoryview, a NumPy array: read in place
            return f"Span[{self.args[0].name}, _]"
        return self.name if not self.args else f"{self.name}[{', '.join(map(str, self.args))}]"

    @property
    def spelled(self) -> str:
        """What `parse` reads back: as a parameter writes it, the convention included; an
        array.array's `mut Array[E]` (port.mojo writes `mut List[E]`, which bridge reads as one
        only for a parameter the original hints array.array)."""
        if self.name == "Array":
            return f"mut Array[{self.args[0].name}]"
        if self.name in ("View", "NDArray"):
            return f"{self.name}[{self.args[0].name}]"
        return "mut List[UInt8]" if self.name == "ByteArray" else str(self)

    @property
    def shown(self) -> str:
        """As port.mojo writes it."""
        return f"mut {self}" if self.name == "Array" else str(self) if self.name in ("View", "NDArray") else self.spelled

    @property
    def ident(self) -> str:
        """A name usable in a Mojo identifier."""
        return self.name if not self.args else self.name + "_" + "_".join(a.ident for a in self.args)


def parse(text: str) -> MojoType:
    """Parse a Mojo type as written in a signature; raise `UnsupportedType` for others. The one
    convention read is `mut List[UInt8]`: a bytearray."""
    text = text.strip()
    if text.startswith("mut ") and " ".join(text[4:].split()) == "List[UInt8]":
        return MojoType("ByteArray")
    compact = "".join(text.split())
    if compact.startswith("mutArray[") and compact.endswith("]") and compact[9:-1] in ARRAY_ELEMENTS:
        return MojoType("Array", (MojoType(compact[9:-1]),))
    for held in ("View", "NDArray"):
        if compact.startswith(held + "[") and compact.endswith("]") and compact[len(held) + 1:-1] in ARRAY_ELEMENTS:
            return MojoType(held, (MojoType(compact[len(held) + 1:-1]),))
    if "[" not in text:
        if text in SCALARS or text in ("PythonObject", "NoneType"):
            return MojoType(text)
        raise UnsupportedType(f"bridge cannot convert {text!r}; it converts {SUPPORTED}")
    if not text.endswith("]"):
        raise UnsupportedType(f"cannot read the type {text!r}")
    name, inner = text[: text.index("[")].strip(), text[text.index("[") + 1 : -1]
    if name == "List" and inner.strip() == "UInt8":
        return MojoType("Bytes")
    args = tuple(parse(part) for part in split_top_level(inner))
    if name in ("List", "Optional") and len(args) == 1 and args[0].name in SCALARS:
        return MojoType(name, args)
    if name == "List" and len(args) == 1 and args[0].name == "List" and _depth(args[0]) < 3:
        return MojoType(name, args)
    if name == "Tuple" and args and all(a.name in SCALARS or a.name == "PythonObject" for a in args):
        return MojoType(name, args)
    raise UnsupportedType(f"bridge cannot convert {text!r}; it converts {SUPPORTED}")


def _depth(t: MojoType) -> int:
    """How many Lists deep: three at most, the depth record and fuzz fill with values."""
    return 1 + _depth(t.args[0]) if t.name == "List" else 0


def split_top_level(text: str, sep: str = ",") -> list[str]:
    """Split on `sep` outside brackets and parentheses."""
    parts, depth, current = [], 0, []
    for ch in text:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    if "".join(current).strip():
        parts.append("".join(current))
    return [p.strip() for p in parts]


def _a(noun: str) -> str:
    return ("an " if noun[:1] in "aeiou" else "a ") + noun


def fits(value: Any, t: MojoType) -> str | None:
    """None when `value` converts to `t` without changing; otherwise why not."""
    if t.name == "PythonObject":
        return None
    if t.name in SCALARS:
        if type(value) is not SCALARS[t.name]:
            return f"{_a(type(value).__name__)}, not {_a(SCALARS[t.name].__name__)}"
        if t.name == "Int" and not INT_MIN <= value <= INT_MAX:
            return "an int beyond 64 bits (int-beyond-i64)"
        if t.name == "String":
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                return "a str with lone surrogates, which a Mojo String cannot hold"
        return None
    if t.name == "Bytes":
        if type(value) is bytearray:  # its copy would come back as a bytes, never changed in place
            return "a bytearray, not a bytes (a function takes a bytearray as `mut List[UInt8]`)"
        return None if type(value) is bytes else f"{_a(type(value).__name__)}, not a bytes"
    if t.name == "ByteArray":
        if type(value) is bytes:
            return "a bytes, which is immutable: the port changes it in place, and only a bytearray can take the change"
        return None if type(value) is bytearray else f"{_a(type(value).__name__)}, not a bytearray"
    if t.name == "Array":
        if type(value) is not array.array:
            return f"{_a(type(value).__name__)}, not an array.array"
        element = array_element(value.typecode)
        if element != t.args[0].name:
            return f"an array of typecode {value.typecode!r}" + (f" ({element} items)" if element else "") + f", not one of {t.args[0].name} items"
        return None
    if t.name == "View":
        if type(value) is not memoryview:
            return f"{_a(type(value).__name__)}, not a memoryview"
        element = view_element(value)
        if isinstance(element, tuple):
            return element[1]
        if element != t.args[0].name:
            return f"a memoryview of format {value.format!r} ({element} items), not one of {t.args[0].name} items"
        return None
    if t.name == "NDArray":
        if not _is_ndarray(value):
            return f"{_a(type(value).__name__)}, not a NumPy array (numpy.ndarray)"
        element = ndarray_element(value)
        if isinstance(element, tuple):
            return element[1]
        if element != t.args[0].name:
            return f"a NumPy array of dtype {value.dtype.name} ({element} items), not one of {t.args[0].name} items"
        return None
    if t.name == "Optional":
        return None if value is None else fits(value, t.args[0])
    if t.name == "List":
        if type(value) is not list:
            return f"{_a(type(value).__name__)}, not a list"
        for i, item in enumerate(value):
            why = fits(item, t.args[0])
            if why:
                return f"item {i} is {why}"
        return None
    if t.name == "Tuple":
        if type(value) is not tuple or len(value) != len(t.args):
            return f"not a tuple of {len(t.args)}"
        for i, (item, arg) in enumerate(zip(value, t.args)):
            why = fits(item, arg)
            if why:
                return f"item {i} is {why}"
        return None
    if t.name == "NoneType":
        return None if value is None else f"{_a(type(value).__name__)}, not None"
    return f"unknown type {t}"


# ---------------------------------------------------------------------------------------------
# python_call: what the port's Mojo code calls Python through, so an exception keeps its class
# ---------------------------------------------------------------------------------------------

# Mojo turns a Python exception into an `Error` holding only its text (`str(exception)`): the
# class is lost. `python_call` keeps the exception, and `call` raises it again when the port's
# error carries the same text.
_raised = threading.local()
_serial = itertools.count(1)  # next() on it is atomic: two threads never share a number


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


# ---------------------------------------------------------------------------------------------
# What the shim calls
# ---------------------------------------------------------------------------------------------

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
        raise ImportError(f"{filename} is not built: run `mojo-anything bridge build {path.parent}`")
    name = filename.split(".")[0]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=None)
def _type(text: str) -> MojoType:
    return parse(text)


def check(value: Any, mojo_type: str, fn: str, param: str) -> None:
    why = fits(value, _type(mojo_type))
    if why:
        raise PortCannotTake(f"the port of {fn} takes {param}: {_type(mojo_type).shown}, got {why}; if the original takes it, declare {param} as PythonObject in port.mojo and run bridge refresh")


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
    """Refuse a list, bytearray or array the port changes that is also another parameter, or inside one
    at any depth (a row of a list of lists): the port gets copies, the original one object."""
    for name in mutated:
        i = names.index(name)
        for j, other in enumerate(values):
            if j != i and _holds(other, values[i], set()):
                where = names[j] if other is values[i] else f"inside {names[j]}"
                kind = {bytearray: "bytearray", array.array: "array"}.get(type(values[i]), "list")
                raise PortCannotTake(f"{fn} gets the same {kind} for {name} and {where}; the port changes copies, so it cannot share the change")
            if type(other) is memoryview and _views(other, values[i]):
                raise PortCannotTake(f"{fn} gets a memoryview over {name} for {names[j]}; the port changes a copy of {name}, so the view would not see the change")
            if _is_ndarray(other) and type(values[i]) in (bytearray, array.array) and _shares(other, values[i]):
                raise PortCannotTake(f"{fn} gets a NumPy array over {name} for {names[j]}; the port changes a copy of {name}, so the array would not see the change")


def _shares(ndarray: Any, target: Any) -> bool:
    """Whether a NumPy array may share memory with `target` (NumPy is loaded: the array is one)."""
    import sys

    return bool(sys.modules["numpy"].may_share_memory(ndarray, target))


def _views(view: memoryview, target: Any) -> bool:
    try:
        return view.obj is target
    except ValueError:  # released
        return False


def _holds(value: Any, target: Any, seen: set[int]) -> bool:
    if value is target:
        return True
    if isinstance(value, (list, tuple)) and id(value) not in seen:
        seen.add(id(value))
        return any(_holds(v, target, seen) for v in value)
    return False


def check_views(views: tuple) -> None:
    """Check memoryviews and NumPy arrays before the bindings hold their buffers: `views` is
    (value, type, value, type...), each type as `spelled` gives it (`View[Int32]`, `NDArray[Float64]`).
    Here as well as in the shim's `check`: the bindings rely on it, and the extension can be called
    without the shim."""
    for value, spelled in zip(views[::2], views[1::2]):
        t = parse(str(spelled))
        problem = fits(value, t)
        if problem:
            what = "a memoryview" if t.name == "View" else "a NumPy array"
            raise TypeError(f"{what} of {t.args[0].name} items expected, got {problem}")


def call(function, *args):
    """Call the port; turn the error it raised into the exception it names, or into the Python
    exception it let through from `python_call`. Every exception from the extension arrives as a
    plain Exception carrying the Mojo error's text."""
    _raised.exception = None
    try:
        return function(*args)
    except Exception as e:  # noqa: BLE001
        kept = getattr(_raised, "exception", None)
        if kept is None or _raised.text != str(e):
            raise exception_for(str(e)) from None
    finally:
        _raised.exception = None  # one the port caught and handled is not kept past the call
    # Raised outside the except clause, so it keeps its own __cause__ and __context__.
    raise kept.with_traceback(None)


def unwrap(value: Any) -> Any:
    """A shim instance as the Mojo value it wraps (docs/classes.md); lists and tuples inside too."""
    # A class of a hierarchy declares the slot on its root only (docs/hierarchies.md).
    if any("_mojo_anything_obj" in vars(c).get("__slots__", ()) for c in type(value).__mro__):
        return value._mojo_anything_obj
    if isinstance(value, list):
        return [unwrap(v) for v in value]
    if isinstance(value, tuple):
        return tuple(unwrap(v) for v in value)
    return value


def frozen(value: Any, lists: int | None = None) -> Any:
    """A field read through the shim: a read-only view of a container, so a caller's change fails
    loudly instead of changing a copy (docs/classes.md, Aliasing). `lists`: how many Lists deep
    the field's type is, when the shim knows it: the items below are not looked at one by one."""
    import types

    if isinstance(value, list) and lists is not None:
        return FrozenList(value) if lists <= 1 else FrozenList([frozen(v, lists - 1) for v in value])
    if isinstance(value, list):
        return FrozenList(frozen(v) for v in value)
    if isinstance(value, set):
        return frozenset(value)
    if isinstance(value, dict):
        return types.MappingProxyType(value)
    return value


class FrozenList(list):
    """A list field read through the shim: equal to the list, but a change raises (the port's
    instance would not see it). A copy of it, or a pickle, is a plain list."""

    def __copy__(self):
        return list(self)

    def __deepcopy__(self, memo):
        import copy

        return [copy.deepcopy(v, memo) for v in self]

    def __reduce_ex__(self, protocol):
        return (list, (list(self),))

    def _refuse(self, *args, **kwargs):
        raise AttributeError("a list read from a ported instance is a read-only copy: the instance would not see the change")

    append = extend = insert = pop = remove = clear = sort = reverse = __setitem__ = __delitem__ = __iadd__ = __imul__ = _refuse
