"""The Mojo types `bridge` converts at the boundary, and the code that converts them.

A type is written as in Mojo: `Int`, `Float64`, `Bool`, `String`, `PythonObject`, `NoneType`
(returns only), `List[UInt8]` for a `bytes` (copied in one go, both ways) and `mut List[UInt8]` for a
`bytearray` (copied in, and written back into the caller's in one go), `mut List[E]` for an
`array.array` parameter (E its typecode's element type; copied in and written back the same way), `List[T]` and
`Optional[T]` with `T` one of the first four, `List[List[T]]` and `List[List[List[T]]]` of those,
and `Tuple[T, ...]` with `T` one of the first four or `PythonObject` (a result that is sometimes the
caller's own value, an int or a float, comes back as it was).
Anything else is refused with the list of what is supported.

Conversion is strict: a value is converted only when its Python type is exactly the one the
Mojo type stands for (`int` for `Int`, and only within 64 bits). A port that should take more
than that declares `PythonObject` and deals with the value itself.
"""

from __future__ import annotations

from typing import Any

# The types and `fits` live in the port's runtime, which every port carries a copy of.
from mojo_anything.port_runtime import (  # noqa: E402,F401 - re-exported
    INT_MAX,
    INT_MIN,
    SCALARS,
    SUPPORTED,
    ARRAY_ELEMENTS,
    MojoType,
    UnsupportedType,
    fits,
    parse,
    split_top_level,
)

# ---------------------------------------------------------------------------------------------
# From the original's type hints (shapes from `generate.shape_of`) to the stub's Mojo types
# ---------------------------------------------------------------------------------------------

_SCALAR_OF_SHAPE = {"int": "Int", "float": "Float64", "bool": "Bool", "str": "String"}


def from_shape(shape: Any, *, is_return: bool = False) -> str:
    """The Mojo type a stub starts with. Untyped or unconvertible values stay `PythonObject`."""
    if shape in _SCALAR_OF_SHAPE:
        return _SCALAR_OF_SHAPE[shape]
    if shape == "none" and is_return:
        return "NoneType"
    if shape == "bytes":  # a bytearray parameter is a `mut List[UInt8]` too: describe makes it one
        return "List[UInt8]"
    if isinstance(shape, tuple):
        if shape[0] == "list" and shape[1] in _SCALAR_OF_SHAPE:
            return f"List[{_SCALAR_OF_SHAPE[shape[1]]}]"
        if shape[0] == "list" and isinstance(shape[1], tuple) and shape[1][0] == "list":
            inner = from_shape(shape[1])
            return f"List[{inner}]" if inner != "PythonObject" and inner.count("List[") < 3 else "PythonObject"
        if shape[0] == "tuple" and shape[1] and all(s in _SCALAR_OF_SHAPE for s in shape[1]):
            return "Tuple[" + ", ".join(_SCALAR_OF_SHAPE[s] for s in shape[1]) + "]"
        if shape[0] == "union":
            rest = [s for s in shape[1] if s != "none"]
            if len(rest) == 1 and len(shape[1]) == 2 and rest[0] in _SCALAR_OF_SHAPE:
                return f"Optional[{_SCALAR_OF_SHAPE[rest[0]]}]"
    return "PythonObject"


# ---------------------------------------------------------------------------------------------
# Mojo side: conversion code
# ---------------------------------------------------------------------------------------------


def to_mojo(t: MojoType, expr: str) -> str:
    """A Mojo expression converting the PythonObject `expr` to `t`."""
    if t.name == "PythonObject":
        return expr
    if t.name in SCALARS:
        return f"{t.name}(py={expr})"
    if t.name == "ByteArray":
        return f"_to_Bytes({expr})"
    if t.name in ("View", "NDArray"):  # the bindings hold the buffers first (`_HeldView`), then make each span
        raise ValueError("a memoryview is a span over a held buffer: the bindings make it")
    if t.name == "Array":  # the bindings name their runtime module in `_MOJO_ANYTHING_RUNTIME`
        return f'_to_Array[DType.{t.args[0].name.lower()}]({expr}, "{t.args[0].name}", _MOJO_ANYTHING_RUNTIME)'
    return f"_to_{t.ident}({expr})"


def to_python(t: MojoType, expr: str) -> str:
    """A Mojo expression converting the Mojo value `expr` of type `t` to a PythonObject."""
    if t.name == "PythonObject":
        return expr
    if t.name == "NoneType":
        return "Python.none()"
    if t.name in SCALARS:
        return f"PythonObject({expr})"
    if t.name == "Tuple":
        return "Python.tuple(" + ", ".join(to_python(a, f"{expr}[{i}]") for i, a in enumerate(t.args)) + ")"
    if t.name == "ByteArray":  # a new bytes (the bindings write back with `write_back`)
        return f"_from_Bytes({expr})"
    if t.name in ("View", "NDArray"):
        raise ValueError("a memoryview or NumPy array is a parameter only")
    if t.name == "Array":  # never a result: an array.array parameter only, written back with `write_back`
        raise ValueError("an array.array is written back, never converted to a new Python value")
    return f"_from_{t.ident}({expr})"


def write_back(t: MojoType, py: str, expr: str, runtime: str) -> str:
    """A Mojo statement writing the port's `expr` of type `t` (a `mut` List or bytearray) into
    the caller's object `py`, in place. `runtime`: the port's runtime module (`python_call`)."""
    if t.name == "ByteArray":
        return f'_into_ByteArray({py}, {expr}, "{runtime}")'
    if t.name == "Array":
        return f'_into_Array[DType.{t.args[0].name.lower()}]({py}, {expr}, "{t.args[0].name}", "{runtime}")'
    # A built-in slice: Python.evaluate would compile and run Python code on every call.
    return f'{py}.__setitem__(Python.import_module("builtins").slice(Python.none()), value={to_python(t, expr)})'


# A bytes crosses in one copy each way, not an item at a time (a list's ~200 ns per item): in, from
# the address of its buffer, which Python owns and the caller keeps alive for the call (a bytearray's
# address comes from a ctypes char over its first byte, since `c_char_p` takes only a bytes, and
# it is written back in place when its length is unchanged); out, through
# `ctypes.string_at`, which copies the list's buffer into a new bytes. Its size is a C int, so
# beyond 2 GiB the copy is the `.raw` of a ctypes char array (a new array type per length: slower).
# Each way costs a few ctypes calls, about 2 µs in and 1 µs out, plus about 0.1 ms per megabyte.
BYTES_HELPERS = """def _to_Bytes(obj: PythonObject) raises -> List[UInt8]:
    var n = Int(py=obj.__len__())
    var out = List[UInt8](length=n, fill=0)
    if n == 0:
        return out^
    var ctypes = Python.import_module("ctypes")
    var address: PythonObject
    if obj.__class__ is Python.import_module("builtins").bytearray:
        address = _bytearray_address(obj)
    else:
        address = ctypes.cast(ctypes.c_char_p(obj), ctypes.c_void_p).value
    var source = address.unsafe_get_as_pointer[DType.uint8]()
    # SAFETY: `source` is the object's own buffer of `n` bytes; `obj` is borrowed, so it outlives the copy.
    unsafe_memcpy(dest=out.unsafe_ptr(), src=source, count=n)
    return out^


def _bytearray_address(obj: PythonObject) raises -> PythonObject:
    # Its first byte as a ctypes char (one type for every length): the export lasts this line
    # only, and no Python code runs before the caller's copy, so nothing can resize the
    # bytearray and move its buffer meanwhile. `obj` is not empty.
    var ctypes = Python.import_module("ctypes")
    return ctypes.addressof(ctypes.c_char.from_buffer(obj))


def _into_ByteArray(obj: PythonObject, values: List[UInt8], runtime: StaticString) raises:
    # The port's bytes, into the caller's bytearray: in place when the length is the same (a new
    # bytes of that size would cost a fresh allocation each call), else by Python, which resizes,
    # through the port's runtime's `python_call`: a BufferError (the caller holds a memoryview of
    # it) reaches the caller as itself, as the original's would.
    var n = len(values)
    if Int(py=obj.__len__()) != n:
        var slice = Python.import_module("builtins").slice(Python.none())
        _ = Python.import_module(runtime).python_call(Python.import_module("operator").setitem, obj, slice, _from_Bytes(values))
        return
    if n == 0:
        return
    var dest = _bytearray_address(obj).unsafe_get_as_pointer[DType.uint8]()
    # SAFETY: `dest` is the bytearray's own buffer of `n` bytes, borrowed for the copy.
    unsafe_memcpy(dest=dest, src=values.unsafe_ptr(), count=n)


def _from_Bytes(values: List[UInt8]) raises -> PythonObject:
    if len(values) == 0:
        return Python.import_module("builtins").bytes()
    var ctypes = Python.import_module("ctypes")
    # `values` is borrowed: its buffer outlives the copy.
    var address = PythonObject(Int(values.unsafe_ptr()))
    if len(values) < 2**31:
        return ctypes.string_at(address, len(values))
    return (ctypes.c_char * len(values)).from_address(address).raw
"""


# An array.array crosses as a bytes does, in one copy each way: in, from the address its
# `buffer_info()` gives (no Python code runs between that call and the copy, so nothing can resize
# the array and move its buffer meanwhile); back, in place when its length is unchanged, else by
# Python (`frombytes` into a new array of its typecode, then a slice assignment, through the port's
# runtime's `python_call`: a BufferError the caller's memoryview causes reaches the caller as itself).
ARRAY_HELPERS = """def _check_Array(obj: PythonObject, element: StaticString, runtime: StaticString) raises:
    # Here as well as in the shim's `check`: the copies below rely on it, and the extension can be
    # called without the shim. An exact array.array whose items are `element`.
    if not (obj.__class__ is Python.import_module("array").array) or String(Python.import_module(runtime).array_element(obj.typecode)) != element:
        raise Error(String("TypeError: an array.array of ", element, " items expected"))


def _to_Array[dt: DType](obj: PythonObject, element: StaticString, runtime: StaticString) raises -> List[Scalar[dt]]:
    _check_Array(obj, element, runtime)
    var n = Int(py=obj.__len__())
    var out = List[Scalar[dt]](length=n, fill=0)
    if n == 0:
        return out^
    var source = obj.buffer_info()[0].unsafe_get_as_pointer[dt]()
    # SAFETY: `source` is the array's own buffer of `n` items of `dt` (`_check_Array`); `obj` is
    # borrowed, so it outlives the copy.
    unsafe_memcpy(dest=out.unsafe_ptr(), src=source, count=n)
    return out^


def _into_Array[dt: DType](obj: PythonObject, values: List[Scalar[dt]], element: StaticString, runtime: StaticString) raises:
    _check_Array(obj, element, runtime)
    var n = len(values)
    if Int(py=obj.__len__()) != n:
        var fresh = Python.import_module("array").array(obj.typecode)
        if n > 0:
            # `values` is borrowed: its buffer outlives the copy. A ctypes array over it, not
            # `string_at`, whose size is a C int (beyond 2 GiB it fails or wraps).
            var ctypes = Python.import_module("ctypes")
            var address = PythonObject(Int(values.unsafe_ptr()))
            fresh.frombytes((ctypes.c_char * (n * size_of[Scalar[dt]]())).from_address(address))
        var slice = Python.import_module("builtins").slice(Python.none())
        _ = Python.import_module(runtime).python_call(Python.import_module("operator").setitem, obj, slice, fresh)
        return
    if n == 0:
        return
    var dest = obj.buffer_info()[0].unsafe_get_as_pointer[dt]()
    # SAFETY: `dest` is the array's own buffer of `n` items of `dt`, borrowed for the copy.
    unsafe_memcpy(dest=dest, src=values.unsafe_ptr(), count=n)
"""


# A memoryview reaches the port as a `Span[E, _]` over its own memory, no copy, read only (an
# immutable origin: a port that writes into it does not compile). The bindings hold an export of
# its buffer for the call (`PyObject_GetBuffer`, called directly: the C API, not ctypes, which diff
# refuses), so neither the caller nor the view's object can resize or free it meanwhile (a
# bytearray resize raises BufferError), and release it after, also when the port raises.
VIEW_HELPERS = """struct _HeldView:
    # Py_buffer, field for field (CPython's layout on a 64-bit platform).
    var buf: Int
    var obj: Int
    var len: Int
    var itemsize: Int
    var readonly: Int32
    var ndim: Int32
    var format: Int
    var shape: Int
    var strides: Int
    var suboffsets: Int
    var internal: Int

    def __init__(out self):
        self.buf = 0
        self.obj = 0
        self.len = 0
        self.itemsize = 0
        self.readonly = 0
        self.ndim = 0
        self.format = 0
        self.shape = 0
        self.strides = 0
        self.suboffsets = 0
        self.internal = 0

    def hold[dt: DType](mut self, view: PythonObject) raises:
        # PyBUF_C_CONTIGUOUS | PyBUF_FORMAT, read only: the runtime's `check_views` checked the view.
        if external_call["PyObject_GetBuffer", c_int](view._obj_ptr, Pointer(to=self), c_int(0x3C)) != 0:
            external_call["PyErr_Clear", NoneType]()
            raise Error("BufferError: could not hold the buffer")
        if self.itemsize != size_of[Scalar[dt]]() or self.len % size_of[Scalar[dt]]() != 0:
            self.release()
            raise Error("TypeError: a buffer whose items are not its format's")
        if self.len > 0 and self.buf % align_of[Scalar[dt]]() != 0:  # a span reads aligned items (an empty one, none)
            self.release()
            raise Error("TypeError: a buffer whose items are not aligned")

    def release(mut self):
        if self.obj != 0:
            external_call["PyBuffer_Release", NoneType](Pointer(to=self))
            self.obj = 0

    def span[dt: DType](self) -> Span[Scalar[dt], ImmUntrackedOrigin]:
        var n = self.len // size_of[Scalar[dt]]()
        if n == 0:
            return Span[Scalar[dt], ImmUntrackedOrigin]()
        # SAFETY: the held buffer's `n` items of `dt`, valid until `release`, which the bindings
        # call after the port returns or raises.
        return Span[Scalar[dt], ImmUntrackedOrigin](unsafe_ptr=Pointer[Scalar[dt], ImmUntrackedOrigin](unsafe_from_address=self.buf), length=n)
"""


def needs_helper(t: MojoType) -> bool:
    """Whether converting `t` takes a helper function (`helpers`)."""
    return bool(t.args) or t.name in ("Bytes", "ByteArray")


def every_type(types: set[MojoType]) -> set[MojoType]:
    """`types` and the types inside them that take a helper too (a List[List[Int]]'s List[Int])."""
    every, todo = set(), list(types)
    while todo:
        t = todo.pop()
        if t not in every:
            every.add(t)
            todo += [a for a in t.args if needs_helper(a)]
    return every


def helpers(types: set[MojoType]) -> str:
    """Mojo helper functions the conversions of `types` need."""
    out = []
    every = every_type(types)
    if any(t.name in ("Bytes", "ByteArray") for t in every):
        out.append(BYTES_HELPERS)  # once: a bytes and a bytearray share them
    if any(t.name == "Array" for t in every):
        out.append(ARRAY_HELPERS)  # once: generic over the element type
    if any(t.name in ("View", "NDArray") for t in every):
        out.append(VIEW_HELPERS)
    for t in sorted(every, key=str):
        if t.name in ("Bytes", "ByteArray", "Array", "View", "NDArray"):
            continue
        if t.name == "List":
            item = t.args[0]
            out.append(
                f"def _to_{t.ident}(obj: PythonObject) raises -> {t}:\n"
                f"    var out = {t}()\n"
                f"    for item in obj:\n"
                f"        out.append({to_mojo(item, 'item')})\n"
                f"    return out^\n\n\n"
                f"def _from_{t.ident}(values: {t}) raises -> PythonObject:\n"
                f"    var items = List[PythonObject](capacity=len(values))\n"
                f"    for value in values:\n"
                f"        items.append({to_python(item, 'value')})\n"
                f"    return Python.list(items)  # one list of the right size, not an append per item\n"
            )
        elif t.name == "Optional":
            item = t.args[0]
            out.append(
                f"def _to_{t.ident}(obj: PythonObject) raises -> {t}:\n"
                f"    if obj is None:\n"
                f"        return None\n"
                f"    return {to_mojo(item, 'obj')}\n\n\n"
                f"def _from_{t.ident}(value: {t}) raises -> PythonObject:\n"
                f"    if value:\n"
                f"        return {to_python(item, 'value.value()')}\n"
                f"    return Python.none()\n"
            )
        elif t.name == "Tuple":
            parts = ", ".join(to_mojo(a, f"obj[{i}]") for i, a in enumerate(t.args))
            out.append(f"def _to_{t.ident}(obj: PythonObject) raises -> {t}:\n    return ({parts},)\n")
    return "\n\n".join(out)
