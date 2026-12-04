"""The Mojo types `bridge` converts at the boundary, and the code that converts them.

A type is written as in Mojo: `Int`, `Float64`, `Bool`, `String`, `PythonObject`, `NoneType`
(returns only), `List[T]` and `Optional[T]` with `T` one of the first four, and `Tuple[T, ...]`
with `T` one of the first four or `PythonObject` (a result that is sometimes the caller's own
value, an int or a float, comes back as it was).
Anything else is refused with the list of what is supported.

Conversion is strict: a value is converted only when its Python type is exactly the one the
Mojo type stands for (`int` for `Int`, and only within 64 bits). A port that should take more
than that declares `PythonObject` and deals with the value itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SCALARS = {"Int": int, "Float64": float, "Bool": bool, "String": str}
SUPPORTED = "Int, Float64, Bool, String, PythonObject, NoneType (returns only), List[T] and Optional[T] of Int, Float64, Bool or String, and Tuple[T, ...] of those or PythonObject"
INT_MIN, INT_MAX = -(2**63), 2**63 - 1


class UnsupportedType(ValueError):
    pass


@dataclass(frozen=True)
class MojoType:
    name: str  # Int, Float64, Bool, String, PythonObject, NoneType, List, Optional, Tuple
    args: tuple[MojoType, ...] = ()

    def __str__(self) -> str:
        return self.name if not self.args else f"{self.name}[{', '.join(map(str, self.args))}]"

    @property
    def ident(self) -> str:
        """A name usable in a Mojo identifier."""
        return self.name if not self.args else self.name + "_" + "_".join(a.ident for a in self.args)


def parse(text: str) -> MojoType:
    """Parse a Mojo type as written in a signature; raise `UnsupportedType` for others."""
    text = text.strip()
    if "[" not in text:
        if text in SCALARS or text in ("PythonObject", "NoneType"):
            return MojoType(text)
        raise UnsupportedType(f"bridge cannot convert {text!r}; it converts {SUPPORTED}")
    if not text.endswith("]"):
        raise UnsupportedType(f"cannot read the type {text!r}")
    name, inner = text[: text.index("[")].strip(), text[text.index("[") + 1 : -1]
    args = tuple(parse(part) for part in split_top_level(inner))
    if name in ("List", "Optional") and len(args) == 1 and args[0].name in SCALARS:
        return MojoType(name, args)
    if name == "Tuple" and args and all(a.name in SCALARS or a.name == "PythonObject" for a in args):
        return MojoType(name, args)
    raise UnsupportedType(f"bridge cannot convert {text!r}; it converts {SUPPORTED}")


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
    if isinstance(shape, tuple):
        if shape[0] == "list" and shape[1] in _SCALAR_OF_SHAPE:
            return f"List[{_SCALAR_OF_SHAPE[shape[1]]}]"
        if shape[0] == "tuple" and shape[1] and all(s in _SCALAR_OF_SHAPE for s in shape[1]):
            return "Tuple[" + ", ".join(_SCALAR_OF_SHAPE[s] for s in shape[1]) + "]"
        if shape[0] == "union":
            rest = [s for s in shape[1] if s != "none"]
            if len(rest) == 1 and len(shape[1]) == 2 and rest[0] in _SCALAR_OF_SHAPE:
                return f"Optional[{_SCALAR_OF_SHAPE[rest[0]]}]"
    return "PythonObject"


# ---------------------------------------------------------------------------------------------
# Python side: does a value fit the Mojo type exactly?
# ---------------------------------------------------------------------------------------------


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
# Mojo side: conversion code
# ---------------------------------------------------------------------------------------------


def to_mojo(t: MojoType, expr: str) -> str:
    """A Mojo expression converting the PythonObject `expr` to `t`."""
    if t.name == "PythonObject":
        return expr
    if t.name in SCALARS:
        return f"{t.name}(py={expr})"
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
    return f"_from_{t.ident}({expr})"


def helpers(types: set[MojoType]) -> str:
    """Mojo helper functions the conversions of `types` need."""
    out = []
    for t in sorted(types, key=str):
        if t.name == "List":
            item = t.args[0]
            out.append(
                f"def _to_{t.ident}(obj: PythonObject) raises -> {t}:\n"
                f"    var out = {t}()\n"
                f"    for item in obj:\n"
                f"        out.append({to_mojo(item, 'item')})\n"
                f"    return out^\n\n\n"
                f"def _from_{t.ident}(values: {t}) raises -> PythonObject:\n"
                f"    var out = Python.list()\n"
                f"    for value in values:\n"
                f"        out.append({to_python(item, 'value')})\n"
                f"    return out\n"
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
