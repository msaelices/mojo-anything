"""The recording format: `cases.jsonl` plus its `recording.json` sidecar.

`cases.jsonl` holds one call of the original per line. `recording.json` says which schema the
lines follow, what the original was (fingerprint), the settings the recording was made with, and
how many lines it holds and their hash, so an edited, truncated or stale recording is detected.
See docs/cases-schema.md.
"""

from __future__ import annotations

import array
import copy
import hashlib
import json
import math
import os
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "mojo-anything/recording@1"  # functions only: what every recording without a class is
SCHEMA_CLASSES = "mojo-anything/recording@2"  # with ported classes: `unit.classes`, `self`, `self_after`
SCHEMA_HIERARCHIES = "mojo-anything/recording@3"  # and a class hierarchy: each class's `base` in `unit.classes`
# And fields holding instances (docs/hierarchies.md, part 2): each class's `nodes` too, and instances
# numbered per case (`$obj` with a number, `$ref`), so sharing is recorded.
SCHEMA_GRAPHS = "mojo-anything/recording@4"
# array.array typecodes a recording holds: the numeric ones (`u` and `w` are characters).
ARRAY_TYPECODES = "bBhHiIlLqQfd"
SCHEMA_C = "mojo-anything/recording-c@1"  # a C unit (#19): `unit.functions`, `errno` on each returned call
SCHEMAS = (SCHEMA, SCHEMA_CLASSES, SCHEMA_HIERARCHIES, SCHEMA_GRAPHS, SCHEMA_C)
CASES_FILE = "cases.jsonl"
SIDECAR_FILE = "recording.json"


def view_typecode(view: memoryview) -> str | tuple[None, str]:
    """The array typecode of a memoryview a port takes (one dimension, C-contiguous, a numeric
    format: `@i` is `i`), or (None, why not)."""
    try:
        fmt, ndim, contiguous = view.format, view.ndim, view.c_contiguous
    except ValueError:
        return None, "a released memoryview"
    typecode = fmt[1:] if fmt.startswith("@") else fmt
    if ndim != 1:
        return None, f"a memoryview of {ndim} dimensions (only one is taken)"
    if not contiguous:
        return None, "a memoryview with strides (only a C-contiguous one is taken)"
    if len(typecode) != 1 or typecode not in ARRAY_TYPECODES:
        return None, f"a memoryview of format {fmt!r} (only the native numeric ones: {ARRAY_TYPECODES})"
    return typecode


# NumPy dtypes a recording holds, and the array typecode of each (to draw values of its range).
NUMPY_DTYPES = {"int8": "b", "uint8": "B", "int16": "h", "uint16": "H", "int32": "i", "uint32": "I",
                "int64": "q", "uint64": "Q", "float32": "f", "float64": "d"}


def is_ndarray(value: Any) -> bool:
    """Whether `value` is exactly a NumPy array (not a subclass), without importing NumPy."""
    t = type(value)
    return t.__name__ == "ndarray" and t.__module__ == "numpy"


def ndarray_dtype(value: Any) -> str | tuple[None, str]:
    """The dtype name of a NumPy array a port takes (one dimension, C-contiguous, a native
    fixed-width int or float32/float64), or (None, why not)."""
    if value.ndim != 1:
        return None, f"a NumPy array of {value.ndim} dimensions (only one is taken)"
    if not value.flags.c_contiguous:
        return None, "a NumPy array with strides (only a C-contiguous one is taken)"
    if value.dtype.byteorder not in "=|":
        return None, f"a NumPy array of non-native byte order ({value.dtype.str})"
    if value.dtype.name not in NUMPY_DTYPES:
        return None, f"a NumPy array of dtype {value.dtype.name} (only {', '.join(NUMPY_DTYPES)})"
    if not value.flags.aligned:
        return None, "a NumPy array whose items are not aligned (a Mojo span reads aligned ones)"
    return value.dtype.name


def copy_value(value: Any) -> Any:
    """`copy.deepcopy(value)`, a memoryview in it (an argument's) copied as one over a new array of
    its items. Not through `copyreg`: that would let the original pickle and copy memoryviews too,
    where Python raises TypeError, and record would keep behavior the original does not have."""
    memo: dict[int, Any] = {}

    def views(v: Any) -> None:
        if type(v) is memoryview and id(v) not in memo:
            typecode = view_typecode(v)
            if isinstance(typecode, tuple):  # never an argument record made: loudly, not a shared view
                raise TypeError(f"cannot copy {typecode[1]}")
            memo[id(v)] = memoryview(array.array(typecode, v.tolist()))
        elif isinstance(v, (list, tuple)):
            for item in v:
                views(item)
        elif isinstance(v, dict):
            for item in v.values():
                views(item)

    views(value)  # `value` keeps the views alive, so their ids in `memo` stay theirs
    return copy.deepcopy(value, memo)


# Ints whose magnitude is at most this cross as plain JSON numbers; larger ones as {"$int": ...},
# so tools that read JSON numbers as doubles never round them.
MAX_SAFE_INT = 2**53

OUTCOMES = ("ok", "err", "crash", "timeout")
SOURCES = ("generated", "inputs", "tests", "fuzz")
SETTINGS_KEYS = ("compare_messages", "float_tolerance")
RECORD_AGAIN = "record the unit again"


class UnencodableValue(TypeError):
    """A value the schema cannot hold. `record` must count and report it, never drop it silently."""


class RecordingError(Exception):
    """A recording that cannot be trusted: missing, edited, truncated or of another schema."""


@dataclass(frozen=True)
class Obj:
    """An instance of a ported class, as a value: its class's qualified name and its fields, in
    the class's order. Compared by fields, never by the class's `__eq__` (which could make equal
    instances encode differently). The side that needs a real instance builds it from these."""

    qualname: str
    fields: tuple[tuple[str, Any], ...]

    @staticmethod
    def of(qualname: str, fields: dict[str, Any]) -> Obj:
        return Obj(qualname, tuple(fields.items()))

    def state(self) -> dict[str, Any]:
        return dict(self.fields)

    # Equal when their encodings are: `1` and `True`, `0.0` and `-0.0` differ, NaN equals NaN.
    # In a numbering of their own, so the sharing inside each counts; two values holding several
    # instances (`[a, a]` and `[a, b]`) compare by their whole encodings, never by `==`.
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Obj):
            return False
        with numbered():
            mine = _canonical(encode_value(self))
        with numbered():
            theirs = _canonical(encode_value(other))
        return mine == theirs

    def __hash__(self) -> int:
        with numbered():
            return hash(_canonical(encode_value(self)))


class _Nodes:
    """One case's numbering of instances (recording@4): the k-th instance the walk meets first is
    `objs[k]`; met again, it is `{"$ref": k}`. `None` in `objs` is an instance whose fields are
    still being walked, which a `$ref` to it would make a cycle."""

    def __init__(self, objs: list | None = None) -> None:
        self.objs: list[Obj | None] = list(objs or [])
        self.ids = {id(o): k for k, o in enumerate(self.objs) if o is not None}
        self.held: list[Obj] = [o for o in self.objs if o is not None]  # keeps every id alive while numbered

    def first(self, k: int) -> _Nodes:
        """The numbering as it was when `k` instances had been met."""
        return _Nodes(self.objs[:k])


_NODES: ContextVar[_Nodes | None] = ContextVar("mojo_anything_nodes", default=None)
_IN_SET: ContextVar[bool] = ContextVar("mojo_anything_in_set", default=False)


@contextmanager
def numbered(on: bool = True):
    """Encode and decode instances numbered, as recording@4 does, until the block ends: one case's
    values, walked in the case's order (`Case.to_json`, `Case.from_json`), share one numbering."""
    token, outside = _NODES.set(_Nodes() if on else None), _IN_SET.set(False)
    try:
        yield
    finally:
        _IN_SET.reset(outside)
        _NODES.reset(token)


_numbering = numbered  # for the methods whose parameter is named `numbered`


@contextmanager
def _unordered():
    """Inside a set or a dict key, where iteration order is not the walk's: no instance, numbered
    or not, so the numbering never depends on hashing."""
    token = _IN_SET.set(True)
    try:
        yield
    finally:
        _IN_SET.reset(token)


class _Self:
    """The value a method returned when it returned `self` itself (identity, not a copy)."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "SELF"


SELF = _Self()


# ---------------------------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------------------------


def encode_value(value: Any) -> Any:
    """Turn a Python value into JSON-compatible data that `decode_value` turns back exactly.

    Exactly means same type and same value: `True`, `1` and `1.0` stay distinct, as do lists and
    tuples, `-0.0` and `0.0`, and NaN survives (its sign does not). Each value has exactly one
    encoding, so equal values give equal bytes and hashes.
    """
    if value is None or isinstance(value, bool):
        return value
    if value is NotImplemented:
        return {"$NotImplemented": True}
    if value is SELF:
        return {"$self": True}
    if isinstance(value, Obj):
        if type(value.qualname) is not str or not value.qualname or type(value.fields) is not tuple \
                or not all(type(p) is tuple and len(p) == 2 and type(p[0]) is str for p in value.fields):
            raise UnencodableValue(f"malformed instance value {value!r}")
        nodes = _NODES.get()
        if nodes is None:
            return {"$obj": [value.qualname, {k: encode_value(v) for k, v in value.fields}]}
        if _IN_SET.get():
            raise UnencodableValue("cannot record instances of a ported class inside a set or a dict key")
        k = nodes.ids.get(id(value))
        if k is not None:
            if nodes.objs[k] is None:
                raise UnencodableValue(f"an instance of {value.qualname} reaches itself: a cycle, which a recording cannot hold")
            return {"$ref": k}
        k = len(nodes.objs)
        nodes.objs.append(None)
        nodes.ids[id(value)] = k
        nodes.held.append(value)
        fields = {name: encode_value(v) for name, v in value.fields}
        nodes.objs[k] = value
        return {"$obj": [value.qualname, fields, k]}
    if isinstance(value, int):
        value = int(value)  # a subclass (IntEnum, ...) is recorded as its value
        if -MAX_SAFE_INT <= value <= MAX_SAFE_INT:
            return value
        return {"$int": str(value)}
    if isinstance(value, float):
        value = float(value)
        if math.isnan(value):
            return {"$float": "nan"}
        if math.isinf(value):
            return {"$float": "inf" if value > 0 else "-inf"}
        return value
    if isinstance(value, str):
        value = str(value)
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            # Lone surrogates (e.g. from errors="surrogateescape") cannot be written as UTF-8.
            return {"$str": [ord(c) for c in value]}
        return value
    if isinstance(value, bytes):
        return {"$bytes": value.hex()}
    if isinstance(value, bytearray):
        return {"$bytearray": bytes(value).hex()}
    if isinstance(value, array.array):
        if value.typecode not in ARRAY_TYPECODES:
            raise UnencodableValue(f"cannot record an array of typecode {value.typecode!r} (only the numeric ones: {ARRAY_TYPECODES})")
        return {"$array": [value.typecode, [encode_value(v) for v in value]]}
    if isinstance(value, memoryview):  # its items and their format; decoded over a new array.array
        typecode = view_typecode(value)
        if isinstance(typecode, tuple):
            raise UnencodableValue(f"cannot record {typecode[1]}")
        return {"$memoryview": [typecode, [encode_value(v) for v in value.tolist()]]}
    if is_ndarray(value):  # its items and dtype; decoded as a new array
        dtype = ndarray_dtype(value)
        if isinstance(dtype, tuple):
            raise UnencodableValue(f"cannot record {dtype[1]}")
        return {"$ndarray": [dtype, [encode_value(v) for v in value.tolist()]]}
    if isinstance(value, list):
        return [encode_value(v) for v in value]
    if isinstance(value, tuple):
        return {"$tuple": [encode_value(v) for v in value]}
    if isinstance(value, (set, frozenset)):
        if any(isinstance(v, Obj) for v in value):
            # Two distinct instances with equal fields are two members in Python, one here.
            raise UnencodableValue("cannot record instances of a ported class inside a set")
        # Iteration order of a set comes from hashing; sort so the recording is deterministic.
        with _unordered():
            items = sorted((encode_value(v) for v in value), key=_canonical)
        return {"$frozenset" if isinstance(value, frozenset) else "$set": items}
    if isinstance(value, dict):
        if all(type(k) is str and not k.startswith("$") for k in value):
            return {k: encode_value(v) for k, v in value.items()}
        if any(isinstance(k, Obj) for k in value):
            raise UnencodableValue("cannot record instances of a ported class as dict keys")
        # Non-string keys, or keys that would read as markers: keep order as pairs.
        def key(k):
            with _unordered():
                return encode_value(k)
        return {"$dict": [[key(k), encode_value(v)] for k, v in value.items()]}
    raise UnencodableValue(f"cannot record a value of type {type(value).__qualname__}")


def decode_value(data: Any) -> Any:
    """Inverse of `encode_value`. Refuses anything `encode_value` would not have written."""
    nodes = _NODES.get()
    met = len(nodes.objs) if nodes is not None else 0
    try:
        value = _decode(data)
        # One encoding per value: refuse aliases such as {"$int": 1.9}, {"$set": "abc"},
        # unsorted sets or ints beyond 2**53 written as plain numbers. In a numbering, encoded
        # from where it stood before this value.
        token = _NODES.set(nodes.first(met)) if nodes is not None else None
        try:
            canonical = _canonical(encode_value(value)) == _canonical(data)
        finally:
            if token is not None:
                _NODES.reset(token)
    except RecordingError:
        raise
    except (TypeError, ValueError, AttributeError, OverflowError, RecursionError, UnencodableValue) as e:
        raise RecordingError(f"malformed value {_short(data)}: {type(e).__name__}: {e}") from None
    if not canonical:
        raise RecordingError(f"not the canonical encoding of its value: {_short(data)}")
    return value


def _decode(data: Any) -> Any:
    if data is None or isinstance(data, (bool, int, float, str)):
        return data
    if isinstance(data, list):
        return [_decode(v) for v in data]
    if isinstance(data, dict):
        if len(data) == 1:
            ((key, inner),) = data.items()
            if key.startswith("$"):
                return _decode_marker(key, inner)
        if any(k.startswith("$") for k in data):
            raise RecordingError(f"malformed marker object: {sorted(data)}")
        return {k: _decode(v) for k, v in data.items()}
    raise RecordingError(f"not JSON data: {type(data).__qualname__}")


def _expect(inner: Any, kind: type, key: str) -> Any:
    if type(inner) is not kind:
        raise RecordingError(f"{key} needs a {kind.__name__}, got {_short(inner)}")
    return inner


def _decode_marker(key: str, inner: Any) -> Any:
    if key == "$int":
        return int(_expect(inner, str, key))
    if key == "$float":
        if inner not in ("nan", "inf", "-inf"):
            raise RecordingError(f"bad $float: {_short(inner)}")
        return float(inner)
    if key == "$str":
        return "".join(chr(_expect(c, int, key)) for c in _expect(inner, list, key))
    if key == "$bytes":
        return bytes.fromhex(_expect(inner, str, key))
    if key == "$bytearray":
        return bytearray.fromhex(_expect(inner, str, key))
    if key == "$array":
        pair = _expect(inner, list, key)
        if len(pair) != 2 or pair[0] not in ARRAY_TYPECODES or type(pair[1]) is not list:
            raise RecordingError(f"$array needs [numeric typecode, [items]], got {_short(inner)}")
        return array.array(pair[0], [_decode(v) for v in pair[1]])
    if key == "$memoryview":
        pair = _expect(inner, list, key)
        if len(pair) != 2 or pair[0] not in ARRAY_TYPECODES or type(pair[1]) is not list:
            raise RecordingError(f"$memoryview needs [numeric format, [items]], got {_short(inner)}")
        return memoryview(array.array(pair[0], [_decode(v) for v in pair[1]]))
    if key == "$ndarray":
        pair = _expect(inner, list, key)
        if len(pair) != 2 or pair[0] not in NUMPY_DTYPES or type(pair[1]) is not list:
            raise RecordingError(f"$ndarray needs [dtype, [items]], dtype one of {', '.join(NUMPY_DTYPES)}, got {_short(inner)}")
        try:
            import numpy
        except ImportError:
            raise RecordingError("$ndarray needs NumPy installed") from None
        # Through an array of the dtype's typecode: an item it cannot hold raises, as for $array.
        items = array.array(NUMPY_DTYPES[pair[0]], [_decode(v) for v in pair[1]])
        return numpy.frombuffer(items, dtype=pair[0]).copy() if items else numpy.zeros(0, dtype=pair[0])
    if key == "$tuple":
        return tuple(_decode(v) for v in _expect(inner, list, key))
    if key == "$set":
        return {_decode(v) for v in _expect(inner, list, key)}
    if key == "$frozenset":
        return frozenset(_decode(v) for v in _expect(inner, list, key))
    if key == "$NotImplemented":
        if inner is not True:
            raise RecordingError(f"$NotImplemented needs true, got {_short(inner)}")
        return NotImplemented
    if key == "$self":
        if inner is not True:
            raise RecordingError(f"$self needs true, got {_short(inner)}")
        return SELF
    if key == "$obj":
        pair = _expect(inner, list, key)
        nodes = _NODES.get()
        if nodes is None:
            if len(pair) != 2 or type(pair[0]) is not str or not pair[0] or type(pair[1]) is not dict:
                raise RecordingError(f"$obj needs [qualified class name, {{fields}}], got {_short(inner)}")
            return Obj.of(pair[0], {k: _decode(v) for k, v in pair[1].items()})
        if len(pair) != 3 or type(pair[0]) is not str or not pair[0] or type(pair[1]) is not dict or type(pair[2]) is not int:
            raise RecordingError(f"$obj needs [qualified class name, {{fields}}, number] in recording@4, got {_short(inner)}")
        k = len(nodes.objs)
        if pair[2] != k:
            raise RecordingError(f"$obj number {pair[2]}, but it is instance {k} of the case's walk: numbers count from 0 in walk order")
        nodes.objs.append(None)
        obj = Obj.of(pair[0], {name: _decode(v) for name, v in pair[1].items()})
        nodes.objs[k] = obj
        nodes.ids[id(obj)] = k
        nodes.held.append(obj)
        return obj
    if key == "$ref":
        nodes = _NODES.get()
        if nodes is None:
            raise RecordingError("$ref belongs to recording@4, whose instances are numbered")
        if type(inner) is not int or not 0 <= inner < len(nodes.objs):
            raise RecordingError(f"$ref {_short(inner)} names no instance met before it in the case")
        if nodes.objs[inner] is None:
            raise RecordingError(f"$ref {inner} is inside instance {inner} itself: a cycle")
        return nodes.objs[inner]
    if key == "$dict":
        pairs = _expect(inner, list, key)
        if not all(type(p) is list and len(p) == 2 for p in pairs):
            raise RecordingError("$dict needs [key, value] pairs")
        return {_decode(k): _decode(v) for k, v in pairs}
    raise RecordingError(f"unknown marker {key!r}")


def _canonical(encoded: Any) -> str:
    """JSON text that tells `1`, `1.0` and `true` apart and keeps dict order."""
    return json.dumps(encoded, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _short(data: Any) -> str:
    text = repr(data)
    return text if len(text) <= 80 else text[:77] + "..."


def snapshot(value: Any) -> Any:
    """A deep, independent copy of a recordable value, taken through the encoding. Outside any
    numbering: instances shared within `value` come back as copies, so a case whose sharing counts
    (recording@4) is built from its line (`Case.from_json`), never through `Case.returned` or
    `Case.raised`, which snapshot each value apart."""
    with _numbering(False):
        return decode_value(encode_value(value))


# ---------------------------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------------------------


def exception_type_name(exc: BaseException) -> str:
    """`ValueError` for built-ins, `package.module.QualName` for everything else."""
    cls = type(exc)
    if cls.__module__ == "builtins":
        return cls.__qualname__
    return f"{cls.__module__}.{cls.__qualname__}"


@dataclass
class Case:
    """One call of the original and what it did.

    Exactly one outcome is set: `ok` (the return value, with `has_ok=True`), `err` (the
    exception's `type` and `message`), `crash` (a signal name, C only) or `timeout`.
    `args_after` and `kwargs_after` are required: the arguments as they were after the call.
    Whoever runs the call must snapshot the arguments *before* it (`snapshot(args)`) and pass
    that as `args`; passing the post-call objects as both would record a mutated input and let a
    no-op port pass. `Case.returned` / `Case.raised` snapshot again when the case is built, so
    later mutation of the caller's objects cannot reach the case.
    """

    fn: str
    args: list[Any]
    kwargs: dict[str, Any]
    args_after: list[Any]
    kwargs_after: dict[str, Any]
    ok: Any = None
    has_ok: bool = False
    err: dict[str, str] | None = None
    crash: str | None = None
    timeout: bool = False
    stdout: str = ""
    src: str = "generated"
    # A call on an instance of a ported class (fn "Class.method", or "Class.__init__"): the
    # instance's fields before the call (absent for the constructor) and after it (absent when
    # the constructor raised; equal to `self_` after a timeout or crash). None for a function.
    self_: dict[str, Any] | None = None
    self_after: dict[str, Any] | None = None
    # A C function's call that returned: errno after it (set to 0 before). None otherwise.
    errno: int | None = None
    # recording@4: the case's instances are numbered (`$obj` with a number, `$ref`), in walk order:
    # self, args, kwargs, the outcome, args_after, kwargs_after, self_after.
    numbered: bool = field(default=False, compare=False)

    def outcome(self) -> str:
        if type(self.has_ok) is not bool or type(self.timeout) is not bool:
            raise RecordingError("`has_ok` and `timeout` must be true or false")
        if self.ok is not None and not self.has_ok:
            raise RecordingError("`ok` is set but `has_ok` is false")
        present = [
            name
            for name, is_set in (
                ("ok", self.has_ok),
                ("err", self.err is not None),
                ("crash", self.crash is not None),
                ("timeout", self.timeout),
            )
            if is_set
        ]
        if len(present) != 1:
            raise RecordingError(f"a case needs exactly one outcome, got {present or 'none'}")
        return present[0]

    @staticmethod
    def returned(fn, args, kwargs, value, *, args_after, kwargs_after, **extra) -> Case:
        _snapshot_states(extra)
        return Case(
            fn, snapshot(list(args)), snapshot(dict(kwargs)), snapshot(list(args_after)),
            snapshot(dict(kwargs_after)), ok=snapshot(value), has_ok=True, **extra,
        )

    @staticmethod
    def raised(fn, args, kwargs, exc: BaseException, *, args_after, kwargs_after, **extra) -> Case:
        _snapshot_states(extra)
        err = {"type": exception_type_name(exc), "message": str(exc)}
        return Case(
            fn, snapshot(list(args)), snapshot(dict(kwargs)), snapshot(list(args_after)),
            snapshot(dict(kwargs_after)), err=err, **extra,
        )

    def to_json(self, numbered: bool | None = None) -> dict[str, Any]:
        """The case as a line. `numbered` (recording@4; the case's own flag when None) numbers its
        instances, walking its values in one order whatever order the line's keys have."""
        _validate_fields(self.fn, self.args, self.kwargs, self.args_after, self.kwargs_after, self.stdout, self.src)
        kind = self.outcome()
        _validate_instance(self.fn, self.self_, self.self_after, kind)
        with _numbering(self.numbered if numbered is None else numbered):
            before = {k: encode_value(v) for k, v in self.self_.items()} if self.self_ is not None else None
            out: dict[str, Any] = {
                "fn": self.fn,
                "args": [encode_value(a) for a in self.args],
                "kwargs": {k: encode_value(v) for k, v in self.kwargs.items()},
            }
            if kind == "ok":
                out["ok"] = encode_value(self.ok)
            elif kind == "err":
                out["err"] = _validate_err(self.err)
            elif kind == "crash":
                out["crash"] = _validate_crash(self.crash)
            else:
                out["timeout"] = True
            out["stdout"] = self.stdout
            out["args_after"] = [encode_value(a) for a in self.args_after]
            out["kwargs_after"] = {k: encode_value(v) for k, v in self.kwargs_after.items()}
            out["src"] = self.src
            if before is not None:
                out["self"] = before
            if self.self_after is not None:
                out["self_after"] = {k: encode_value(v) for k, v in self.self_after.items()}
        if self.errno is not None:
            out["errno"] = _validate_errno(self.errno, kind)
        return out

    @staticmethod
    def from_json(data: Any, numbered: bool = False) -> Case:
        """A case from its line; `numbered` for a recording@4 line (see `to_json`)."""
        with _numbering(numbered):
            case = Case._from_json(data)
        case.numbered = numbered
        return case

    @staticmethod
    def _from_json(data: Any) -> Case:
        if type(data) is not dict:
            raise RecordingError(f"a case is a JSON object, got {_short(data)}")
        missing = {"fn", "args", "kwargs", "stdout", "args_after", "kwargs_after", "src"} - data.keys()
        if missing:
            raise RecordingError(f"case is missing {sorted(missing)}")
        unknown = data.keys() - {"fn", "args", "kwargs", "stdout", "args_after", "kwargs_after", "src", "self", "self_after", "errno", *OUTCOMES}
        if unknown:
            raise RecordingError(f"case has unknown fields {sorted(unknown)}")
        present = [k for k in OUTCOMES if k in data]
        if len(present) != 1:
            raise RecordingError(f"a case needs exactly one outcome, got {present or 'none'}")
        _validate_fields(data["fn"], data["args"], data["kwargs"], data["args_after"], data["kwargs_after"], data["stdout"], data["src"])
        if "self" in data:  # first in the walk
            if type(data["self"]) is not dict:
                raise RecordingError(f"`self` must be an object of fields, got {_short(data['self'])}")
            before = {k: decode_value(v) for k, v in data["self"].items()}
        else:
            before = None
        args, kwargs = [decode_value(a) for a in data["args"]], {k: decode_value(v) for k, v in data["kwargs"].items()}
        kind = present[0]
        ok = decode_value(data["ok"]) if kind == "ok" else None
        case = Case(
            fn=data["fn"],
            args=args,
            kwargs=kwargs,
            args_after=[decode_value(a) for a in data["args_after"]],
            kwargs_after={k: decode_value(v) for k, v in data["kwargs_after"].items()},
            stdout=data["stdout"],
            src=data["src"],
        )
        case.self_ = before
        if "self_after" in data:
            if type(data["self_after"]) is not dict:
                raise RecordingError(f"`self_after` must be an object of fields, got {_short(data['self_after'])}")
            case.self_after = {k: decode_value(v) for k, v in data["self_after"].items()}
        if kind == "ok":
            case.ok, case.has_ok = ok, True
        elif kind == "err":
            case.err = _validate_err(data["err"])
        elif kind == "crash":
            case.crash = _validate_crash(data["crash"])
        else:
            if data["timeout"] is not True:
                raise RecordingError(f"`timeout` must be true, got {_short(data['timeout'])}")
            case.timeout = True
        _validate_instance(case.fn, case.self_, case.self_after, kind)
        if "errno" in data:
            case.errno = _validate_errno(data["errno"], kind)
        return case


def _snapshot_states(extra: dict) -> None:
    """`self_` and `self_after` are copied when a case is built, like the arguments."""
    for name in ("self_", "self_after"):
        if extra.get(name) is not None:
            extra[name] = snapshot(dict(extra[name]))


def _validate_instance(fn: str, self_, self_after, kind: str) -> None:
    """Where `self` and `self_after` must be, from the call's name and outcome (docs/classes.md)."""
    if "." not in fn:
        if self_ is not None or self_after is not None:
            raise RecordingError(f"`self` and `self_after` belong to calls on an instance, not to the function {fn!r}")
        return
    cls, _, method = fn.partition(".")
    if not cls.isidentifier() or not method.isidentifier():
        raise RecordingError(f"`fn` {fn!r} is neither a function nor Class.method")
    for name, state in (("self", self_), ("self_after", self_after)):
        if state is not None and (type(state) is not dict or not all(type(k) is str for k in state)):
            raise RecordingError(f"`{name}` must be an object of fields, got {_short(state)}")
    if method == "__init__":
        if self_ is not None:
            raise RecordingError(f"{fn}: a constructor call has no `self` before it")
        if (self_after is not None) != (kind == "ok"):
            raise RecordingError(f"{fn}: a constructor call has `self_after` exactly when it returned")
        return
    if self_ is None or self_after is None:
        raise RecordingError(f"{fn}: a method call needs `self` and `self_after`")
    if kind in ("timeout", "crash") and _state_key(self_after) != _state_key(self_):
        raise RecordingError(f"{fn}: after a {kind}, `self_after` repeats `self`")


def _state_key(state: dict) -> str:
    return _canonical({k: encode_value(v) for k, v in state.items()})


def _validate_fields(fn, args, kwargs, args_after, kwargs_after, stdout, src) -> None:
    if type(fn) is not str or not fn:
        raise RecordingError(f"`fn` must be a non-empty string, got {_short(fn)}")
    for name, value in (("args", args), ("args_after", args_after)):
        if type(value) is not list:
            raise RecordingError(f"`{name}` must be a list, got {_short(value)}")
    for name, value in (("kwargs", kwargs), ("kwargs_after", kwargs_after)):
        if type(value) is not dict or not all(type(k) is str for k in value):
            raise RecordingError(f"`{name}` must be a dict with string keys, got {_short(value)}")
    if type(stdout) is not str:
        raise RecordingError(f"`stdout` must be a string, got {_short(stdout)}")
    if src not in SOURCES:
        raise RecordingError(f"unknown case source {_short(src)}")


def _validate_err(err: Any) -> dict[str, str]:
    if type(err) is not dict or set(err) != {"type", "message"}:
        raise RecordingError(f"`err` needs exactly `type` and `message`, got {_short(err)}")
    if type(err["type"]) is not str or not err["type"] or type(err["message"]) is not str:
        raise RecordingError(f"`err.type` must be a non-empty string and `err.message` a string, got {_short(err)}")
    return dict(err)


def _validate_errno(errno: Any, kind: str) -> int:
    if type(errno) is not int or errno < 0:
        raise RecordingError(f"`errno` must be a non-negative int, got {_short(errno)}")
    if kind != "ok":
        raise RecordingError("`errno` is recorded only for a call that returned")
    return errno


def _validate_crash(crash: Any) -> str:
    if type(crash) is not str or not crash:
        raise RecordingError(f"`crash` must be a signal name, got {_short(crash)}")
    return crash


def case_line(case: Case, numbered: bool | None = None) -> str:
    return json.dumps(case.to_json(numbered), ensure_ascii=False, allow_nan=False)


def _call_key(case: Case, numbered: bool | None = None) -> str:
    """What makes two cases the same call. `numbered` (recording@4; the case's own flag when None):
    `self`, `args` and `kwargs` open the case's walk, so their numbered encodings, sharing
    included, are the line's; keys only compare between cases of the same flag."""
    if case.numbered if numbered is None else numbered:
        with _numbering():
            before = [{k: encode_value(v) for k, v in case.self_.items()}] if case.self_ is not None else []
            return _canonical([case.fn, [encode_value(a) for a in case.args], {k: encode_value(v) for k, v in case.kwargs.items()}, *before])
    key = [case.fn, [encode_value(a) for a in case.args], {k: encode_value(v) for k, v in case.kwargs.items()}]
    if case.self_ is not None:  # the same method and arguments on two states are two calls
        key.append({k: encode_value(v) for k, v in case.self_.items()})
    return _canonical(key)


def _outcome_key(line: dict[str, Any], compare_messages: bool) -> str:
    """What must agree between two recordings of the same call: what `diff` would compare."""
    key = {k: v for k, v in line.items() if k != "src"}
    if "err" in key and not compare_messages:
        key["err"] = {"type": key["err"]["type"]}
    return _canonical(key)


# ---------------------------------------------------------------------------------------------
# Recording on disk
# ---------------------------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass
class Recording:
    cases: list[Case]
    fingerprint: dict[str, Any]
    settings: dict[str, Any] = field(default_factory=lambda: {"compare_messages": False, "float_tolerance": None})
    unit: dict[str, Any] = field(default_factory=dict)


def _schema(unit) -> str:
    """recording@3 when the unit has a class hierarchy (its classes name their bases), recording@2
    when it has ported classes, recording@1 otherwise (every recording of functions, and of
    classes on their own, stays byte for byte what it was)."""
    if type(unit) is dict and unit.get("language") == "c":
        return SCHEMA_C
    if type(unit) is dict and type(unit.get("classes")) is dict and any(type(i) is dict and "nodes" in i for i in unit["classes"].values()):
        return SCHEMA_GRAPHS
    if type(unit) is dict and type(unit.get("classes")) is dict and any(type(i) is dict and "base" in i for i in unit["classes"].values()):
        return SCHEMA_HIERARCHIES
    return SCHEMA_CLASSES if type(unit) is dict and "classes" in unit else SCHEMA


def _header(unit, fingerprint, settings) -> bytes:
    """What the recorded lines' hash also covers, so loosening a setting is detected."""
    return (_canonical({"schema": _schema(unit), "unit": unit, "fingerprint": fingerprint, "settings": settings}) + "\n").encode("utf-8")


def _validate_header(unit, fingerprint, settings) -> None:
    if type(unit) is not dict:
        raise RecordingError(f"`unit` must be an object, got {_short(unit)}: {RECORD_AGAIN}")
    if type(fingerprint) is not dict or not fingerprint:
        raise RecordingError(f"`fingerprint` is missing or empty, so staleness cannot be checked: {RECORD_AGAIN}")
    if "classes" in unit:
        classes = unit["classes"]
        if type(classes) is not dict or not classes:
            raise RecordingError(f"`unit.classes` must be a non-empty object, got {_short(classes)}: {RECORD_AGAIN}")
        keys = {"qualname", "fields", "base", "nodes"} if _schema(unit) == SCHEMA_GRAPHS else \
            {"qualname", "fields", "base"} if _schema(unit) == SCHEMA_HIERARCHIES else {"qualname", "fields"}
        for name, info in classes.items():
            if type(name) is not str or not name.isidentifier() or type(info) is not dict or set(info) != keys \
                    or type(info["qualname"]) is not str or not info["qualname"].endswith("." + name) \
                    or not all(part.isidentifier() for part in info["qualname"].split(".")) \
                    or type(info["fields"]) is not list or not all(type(f) is str and f.isidentifier() for f in info["fields"]) \
                    or len(set(info["fields"])) != len(info["fields"]):
                raise RecordingError(f"`unit.classes.{name}` needs a `qualname` ending in .{name} and a list of distinct field names: {RECORD_AGAIN}")
        qualnames = [info["qualname"] for info in classes.values()]
        if len(set(qualnames)) != len(qualnames):
            raise RecordingError(f"`unit.classes` names a class twice: {RECORD_AGAIN}")
        if "nodes" in keys:
            for name, info in classes.items():
                nodes = info["nodes"]
                if type(nodes) is not list or not all(type(f) is str and f in info["fields"] for f in nodes) \
                        or nodes != [f for f in info["fields"] if f in nodes]:
                    raise RecordingError(f"`unit.classes.{name}.nodes` must list distinct fields of the class (those holding instances), "
                                         f"in the fields' order: {RECORD_AGAIN}")
        if "base" in keys:
            for name, info in classes.items():
                seen, up = {name}, info["base"]
                while up is not None:
                    if type(up) is not str or up not in classes or up in seen:
                        raise RecordingError(f"`unit.classes.{name}.base` must be null or another class of `unit.classes`, with no cycle: {RECORD_AGAIN}")
                    seen.add(up)
                    up = classes[up]["base"]
    if type(settings) is not dict or set(settings) != set(SETTINGS_KEYS):
        raise RecordingError(f"`settings` must hold exactly {list(SETTINGS_KEYS)}, got {_short(settings)}: {RECORD_AGAIN}")
    if type(settings["compare_messages"]) is not bool:
        raise RecordingError("`settings.compare_messages` must be true or false")
    tol = settings["float_tolerance"]
    if tol is not None and (type(tol) is not float or not math.isfinite(tol) or tol <= 0):
        raise RecordingError(f"`settings.float_tolerance` must be null or a positive float, got {_short(tol)}")


def _lines_bytes(cases: list[Case], unit=None) -> bytes:
    numbered = _schema(unit) == SCHEMA_GRAPHS
    return "".join(case_line(c, numbered) + "\n" for c in cases).encode("utf-8")


def _sidecar(unit, fingerprint, settings, recorded_body: bytes, appended_body: bytes) -> dict[str, Any]:
    return {
        "schema": _schema(unit),
        "unit": unit,
        "fingerprint": fingerprint,
        "settings": settings,
        "cases": {
            "count": len(recorded_body.splitlines()),
            "sha256": _sha256(_header(unit, fingerprint, settings) + recorded_body),
        },
        "appended": {"count": len(appended_body.splitlines()), "sha256": _sha256(appended_body)},
    }


def _sidecar_bytes(sidecar: dict[str, Any]) -> bytes:
    return (json.dumps(sidecar, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def write_recording(directory: Path, recording: Recording) -> None:
    """Write `cases.jsonl`, then `recording.json`, each atomically.

    Everything is verified in memory before anything is written. The sidecar goes last, so a
    crash between the two leaves a sidecar that does not match the cases, which `read_recording`
    refuses.
    """
    directory = Path(directory)
    _validate_header(recording.unit, recording.fingerprint, recording.settings)
    if not recording.cases:
        raise RecordingError("refusing to write a recording with no cases")
    body = _lines_bytes(recording.cases, recording.unit)
    sidecar = _sidecar(recording.unit, recording.fingerprint, recording.settings, body, b"")
    _verify(sidecar, body, directory)
    _atomic_write(directory / CASES_FILE, body)
    _atomic_write(directory / SIDECAR_FILE, _sidecar_bytes(sidecar))


BACKUP_SUFFIX = ".bak"


def append_fuzz_cases(directory: Path, cases: list[Case]) -> None:
    """Append cases found by `fuzz` and account for them in the sidecar.

    The current recording and the result are both verified before anything is written, so a
    conflicting case (the same call with another outcome) leaves the recording untouched. The
    previous pair is kept as `cases.jsonl.bak` and `recording.json.bak` while the two files are
    replaced, and removed once both are written: if the process dies in between, copying the
    `.bak` files back restores the last good recording.
    """
    directory = Path(directory)
    if not cases:
        return
    if any(c.src != "fuzz" for c in cases):
        raise RecordingError("only cases from fuzz can be appended")
    rec, recorded_body, appended_body = _read(directory)
    new_appended = appended_body + _lines_bytes(cases, rec.unit)
    sidecar = _sidecar(rec.unit, rec.fingerprint, rec.settings, recorded_body, new_appended)
    _verify(sidecar, recorded_body + new_appended, directory)

    cases_path, sidecar_path = directory / CASES_FILE, directory / SIDECAR_FILE
    backups = [(p, p.with_name(p.name + BACKUP_SUFFIX)) for p in (cases_path, sidecar_path)]
    for path, backup in backups:
        _atomic_write(backup, path.read_bytes())
    _atomic_write(cases_path, recorded_body + new_appended)
    _atomic_write(sidecar_path, _sidecar_bytes(sidecar))
    for _, backup in backups:
        backup.unlink()


def finish_interrupted_append(directory: Path) -> str | None:
    """Undo or complete an `append_fuzz_cases` that was interrupted, from its `.bak` files.
    When the current pair verifies, the append finished and the backups are removed; otherwise
    the backups are put back. Returns what was done, or None when there was nothing to do."""
    directory = Path(directory)
    backups = [(p, p.with_name(p.name + BACKUP_SUFFIX)) for p in (directory / CASES_FILE, directory / SIDECAR_FILE)]
    if not any(b.exists() for _, b in backups):
        return None
    try:
        read_recording(directory)
    except RecordingError:
        if not all(b.exists() for _, b in backups):
            raise RecordingError(f"{directory}: an interrupted append left only some of its backups: {RECORD_AGAIN}") from None
        for path, backup in backups:
            _atomic_write(path, backup.read_bytes())
        for _, backup in backups:
            backup.unlink()
        read_recording(directory)
        return "an interrupted append was undone: the recording is as before it"
    for _, backup in backups:
        backup.unlink(missing_ok=True)
    return "an interrupted append had finished: its backups were removed"


def read_recording(directory: Path) -> Recording:
    """Read and verify a recording. Every check that cannot run is an error, never a pass."""
    return _read(Path(directory))[0]


def _read(directory: Path) -> tuple[Recording, bytes, bytes]:
    sidecar_path, cases_path = directory / SIDECAR_FILE, directory / CASES_FILE
    if not sidecar_path.is_file():
        raise RecordingError(f"{sidecar_path} is missing: {RECORD_AGAIN}")
    if not cases_path.is_file():
        raise RecordingError(f"{cases_path} is missing: {RECORD_AGAIN}")
    try:
        sidecar = json.loads(sidecar_path.read_text("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise RecordingError(f"{sidecar_path} is not valid JSON: {e}: {RECORD_AGAIN}") from None
    return _verify(sidecar, cases_path.read_bytes(), directory)


def _check_classes(case: Case, classes: dict) -> None:
    """A call on an instance names a class of `unit.classes`, and every state it holds (`self`,
    `self_after`, instances in its values) has exactly that class's fields, in order. Only a field a
    class lists in `nodes` (recording@4) holds instances; `$self` is the whole result of a method,
    or in recording@4 also inside it (a node built on `self`)."""
    if "." in case.fn:
        name = case.fn.partition(".")[0]
        if name not in classes:
            raise RecordingError(f"{case.fn} names a class the recording does not port")
        for state in (case.self_, case.self_after):
            if state is not None and list(state) != classes[name]["fields"]:
                raise RecordingError(f"{case.fn}: fields {list(state)}, the class has {classes[name]['fields']}")
    by_qualname = {info["qualname"]: info for info in classes.values()}
    graphs = any("nodes" in info for info in classes.values())
    method = case.fn.partition(".")[2]

    on_instance = bool(method) and method != "__init__"

    def walk(value, holds: bool, self_ok: bool = True):
        """`holds`: an instance may be here (an argument, a result, a field listed in `nodes`; never
        a set member or a dict key). In recording@4, `$self` may be wherever an instance may, in a
        method's arguments and result: `self` is never numbered."""
        if value is SELF:
            if not (graphs and holds and on_instance and self_ok):
                raise RecordingError(f"{case.fn}: `$self` is only the whole result of a method that returns the instance itself"
                                     + (", or where an instance may be in a method's arguments or result" if graphs else ""))
            return
        if value is NotImplemented and not classes:
            raise RecordingError(f"{case.fn}: `$NotImplemented` belongs to recordings with classes (recording@2 and @3)")
        if isinstance(value, Obj):
            if not holds:
                raise RecordingError(f"{case.fn}: a field holds an instance of {value.qualname}; "
                                     + ("only a field the class lists in `nodes` can" if graphs else "fields cannot (docs/classes.md)"))
            info = by_qualname.get(value.qualname)
            if info is None or [k for k, _ in value.fields] != info["fields"]:
                raise RecordingError(f"an instance of {value.qualname} that is not a ported class with those fields")
            for k, v in value.fields:
                walk(v, k in info.get("nodes", ()), self_ok)
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v, holds, self_ok)
        elif isinstance(value, (set, frozenset)):
            for v in value:  # unordered: no instance in recording@4 (encode refuses it too), as before in @2 and @3
                walk(v, holds and not graphs, self_ok and not graphs)
        elif isinstance(value, dict):
            for k, v in value.items():
                walk(k, holds and not graphs, self_ok and not graphs)
                walk(v, holds, self_ok)

    def walk_state(state: dict | None):
        nodes = set(classes[case.fn.partition(".")[0]].get("nodes", ())) if "." in case.fn else set()
        for k, v in (state or {}).items():
            walk(v, k in nodes, self_ok=False)  # `self` inside its own fields: a cycle

    if case.ok is SELF:
        if not method or method == "__init__":
            raise RecordingError(f"{case.fn}: `$self` is the result of a method, never of a function or a constructor")
    else:
        walk(case.ok, True)
    if method == "__init__" and case.has_ok and case.ok is not None:
        raise RecordingError(f"{case.fn}: a constructor returns None")
    for value in [*case.args, *case.kwargs.values(), *case.args_after, *case.kwargs_after.values()]:
        walk(value, True)
    walk_state(case.self_)
    walk_state(case.self_after)


def _verify(sidecar: Any, raw: bytes, directory: Path) -> tuple[Recording, bytes, bytes]:
    """Check a sidecar against the bytes of `cases.jsonl`, without touching the disk."""
    sidecar_path, cases_path = directory / SIDECAR_FILE, directory / CASES_FILE
    if type(sidecar) is not dict:
        raise RecordingError(f"{sidecar_path} is not a JSON object: {RECORD_AGAIN}")
    unit, fingerprint, settings = sidecar.get("unit"), sidecar.get("fingerprint"), sidecar.get("settings")
    if sidecar.get("schema") not in SCHEMAS or sidecar.get("schema") != _schema(unit):
        raise RecordingError(f"{sidecar_path} has schema {_short(sidecar.get('schema'))}, expected {_schema(unit)!r}: {RECORD_AGAIN}")
    _validate_header(unit, fingerprint, settings)

    def counts(name):
        entry = sidecar.get(name)
        if type(entry) is not dict or type(entry.get("count")) is not int or type(entry.get("sha256")) is not str:
            raise RecordingError(f"{sidecar_path} does not say how many cases are in `{name}`: {RECORD_AGAIN}")
        return entry["count"], entry["sha256"]

    count, digest = counts("cases")
    appended, appended_digest = counts("appended")
    if count < 1:
        raise RecordingError(f"the recording holds no cases: {RECORD_AGAIN}")
    if appended < 0:
        raise RecordingError(f"{sidecar_path} has a negative appended count: {RECORD_AGAIN}")

    lines = raw.splitlines(keepends=True)
    if lines and not lines[-1].endswith(b"\n"):
        raise RecordingError(f"{cases_path} does not end with a newline: it was cut or edited: {RECORD_AGAIN}")
    if len(lines) != count + appended:
        raise RecordingError(f"{cases_path} holds {len(lines)} cases, the sidecar accounts for {count + appended}: {RECORD_AGAIN}")
    recorded_body, appended_body = b"".join(lines[:count]), b"".join(lines[count:])
    if _sha256(_header(unit, fingerprint, settings) + recorded_body) != digest:
        raise RecordingError(f"{cases_path} or the settings in {sidecar_path} changed after recording: {RECORD_AGAIN}; never edit either by hand")
    if _sha256(appended_body) != appended_digest:
        raise RecordingError(f"the cases appended by fuzz to {cases_path} were edited: {RECORD_AGAIN}")

    cases: list[Case] = []
    seen: dict[str, tuple[str, int]] = {}
    for number, line in enumerate(lines, start=1):
        try:
            data = json.loads(line)
            case = Case.from_json(data, numbered=_schema(unit) == SCHEMA_GRAPHS)
        except (json.JSONDecodeError, UnicodeDecodeError, RecordingError, RecursionError) as e:
            raise RecordingError(f"{cases_path}:{number}: {e}: {RECORD_AGAIN}") from None
        if number > count and case.src != "fuzz":
            raise RecordingError(f"{cases_path}:{number}: appended case is not from fuzz: {RECORD_AGAIN}")
        try:
            _check_classes(case, unit.get("classes", {}))
            if (case.errno is not None) != (unit.get("language") == "c" and case.has_ok):
                raise RecordingError("a C unit's call that returned records `errno`, and nothing else does")
        except RecordingError as e:
            raise RecordingError(f"{cases_path}:{number}: {e}: {RECORD_AGAIN}") from None
        key, outcome = _call_key(case), _outcome_key(data, settings["compare_messages"])
        if key in seen and seen[key][0] != outcome:
            raise RecordingError(
                f"{cases_path}:{number}: the same call as line {seen[key][1]} has a different outcome; "
                "the original is nondeterministic (pin the clock and random) or a case was altered"
            )
        seen.setdefault(key, (outcome, number))
        cases.append(case)
    rec = Recording(cases=cases, fingerprint=fingerprint, settings=settings, unit=unit)
    return rec, recorded_body, appended_body
