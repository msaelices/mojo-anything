"""Edge-case arguments for a Python function, from its type hints or, failing that, its body.

Deterministic: the same function, seed and count give the same calls.
"""

from __future__ import annotations

import ast
import copy
import inspect
import os
import random
import textwrap
import types
import typing
from dataclasses import dataclass
from typing import Any

EDGE_INTS = [0, 1, -1, 2, -2, 7, 10, 255, 256, -129, 2**31 - 1, -(2**31), 2**53, 2**63 - 1, -(2**63), 2**63, 2**64, -(2**70)]
EDGE_FLOATS = [
    0.0, -0.0, 0.5, -0.5, 1.0, -1.0, 2.5, -2.5, 1 / 3, 2 / 3, 0.1, 0.2, 0.25, 0.75, 1e-300, 5e-324,
    1e300, 1.7976931348623157e308, float("nan"), float("inf"), float("-inf"), 123.456,
]
EDGE_STRS = [
    "", "a", " ", "Hello World", "hello-world", "  padded  ", "a,b,c", "a.b.c", "a..b", "x/y/z",
    "0", "-1.5", "1e3", "\t\n", "héllo", "ünïcödé", "é", "İstanbul", "ß", "ǅ", "日本語のテキスト",
    "😀👍🏽", "a‍b", " nbsp", "١٢٣", "KK", "{name}", "%s", "\\", '"quoted"', "a" * 300,
]
EDGE_BYTES = [b"", b"a", b"\x00", b"\xff\xfe", b"hello", bytes(range(16))]

# Types used when a parameter's type is unknown: a mix, so no single assumption is baked in.
MIXED = ("int", "float", "str", "bool", "none", "list")


@dataclass
class Param:
    name: str
    kind: str  # "positional", "keyword"
    shape: Any  # a type shape, see `shape_of`
    has_default: bool
    default: Any = None


class Unrecordable(Exception):
    """A function `record` must leave out, with the reason."""


# ---------------------------------------------------------------------------------------------
# Shapes: what to generate for a parameter
# ---------------------------------------------------------------------------------------------


def shape_of(hint: Any) -> Any:
    """Turn a type hint into a shape: a string for scalars, a tuple for containers."""
    if hint is inspect.Parameter.empty:
        return "unknown"
    if hint is None or hint is type(None):
        return "none"
    if hint in (int, float, str, bool, bytes):
        return hint.__name__
    if hint is typing.Any:
        return "unknown"
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin in (typing.Union, types.UnionType):
        return ("union", tuple(shape_of(a) for a in args))
    if origin in (list, typing.List) or hint is list:
        return ("list", shape_of(args[0]) if args else "unknown")
    if origin in (set, frozenset) or hint in (set, frozenset):
        return ("set", shape_of(args[0]) if args else "unknown")
    if origin is tuple or hint is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return ("list-as-tuple", shape_of(args[0]))
        return ("tuple", tuple(shape_of(a) for a in args)) if args else ("list-as-tuple", "unknown")
    if origin is dict or hint is dict:
        return ("dict", shape_of(args[0]) if args else "str", shape_of(args[1]) if args else "unknown")
    if origin is typing.Literal:
        return ("literal", args)
    import collections.abc as cabc

    if origin in (cabc.Callable,) or hint is cabc.Callable:
        raise Unrecordable("takes a callback")
    raise Unrecordable(f"has a parameter of type {hint!r}, which record cannot generate")


def infer_shape(fn, param: inspect.Parameter) -> Any:
    """Shape for an unhinted parameter: its default's type, else `number` when the body only does
    arithmetic with it, else unknown (mixed types)."""
    if param.default is not inspect.Parameter.empty and param.default is not None:
        if type(param.default) in (int, float, str, bool, bytes):
            return "number" if type(param.default) in (int, float) else type(param.default).__name__
    uses = _uses(fn, param.name)
    if uses and uses <= {"arith", "compare"} and "arith" in uses:
        return "number"
    return "unknown"


# Calls that say the argument is not (only) a number: `int(s)` and `float(s)` take strings too.
TYPE_REVEALING_CALLS = {"int", "float", "str", "len", "ord", "chr", "list", "dict", "set", "tuple", "bytes", "sorted", "iter", "next", "repr", "format", "isinstance", "enumerate", "zip", "reversed"}


def _uses(fn, name: str) -> set[str]:
    """How the body uses a name: arithmetic, comparisons, or anything else."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return {"other"}
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    uses = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load):
            parent = parents.get(node)
            if isinstance(parent, ast.BinOp) and isinstance(parent.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)):
                # `s * n` and `s + t` are also string operations: only count it as arithmetic
                # when the other operand is a number literal or a name used the same way.
                other = parent.right if parent.left is node else parent.left
                if isinstance(other, ast.Constant) and isinstance(other.value, str):
                    uses.add("other")
                else:
                    uses.add("arith")
            elif isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.USub):
                uses.add("arith")
            elif isinstance(parent, ast.Compare):
                uses.add("compare")
            elif isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id in ("max", "min", "abs", "round"):
                uses.add("arith")
            elif isinstance(parent, (ast.Return, ast.Tuple, ast.List, ast.keyword)):
                pass  # passed through: says nothing about the type
            elif isinstance(parent, ast.Call) and node in parent.args and isinstance(parent.func, ast.Name) and parent.func.id not in TYPE_REVEALING_CALLS:
                pass  # handed to another function, e.g. a helper of the module
            else:
                uses.add("other")
    return uses


# ---------------------------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------------------------


class Generator:
    def __init__(self, seed: int):
        self.rng = random.Random(seed)

    def value(self, shape: Any, i: int, slot: int, depth: int = 0) -> Any:
        """The value for case `i` of parameter number `slot`. The first cases walk the edge lists;
        later ones draw from them and from random values."""
        edge = i < 64
        # Each parameter walks every edge value, offset from the others so they combine differently.
        pick = (lambda xs: xs[(i + 3 * slot) % len(xs)]) if edge else self.rng.choice
        if shape == "int":
            return pick(EDGE_INTS) if edge or self.rng.random() < 0.5 else self.rng.randint(-1000, 1000)
        if shape == "float":
            return pick(EDGE_FLOATS) if edge or self.rng.random() < 0.5 else self.rng.uniform(-10, 10)
        if shape == "number":
            # Every fourth case passes a real int: float-only ports and int results show up.
            if i % 4 == 3:
                return self.value("int", i, slot, depth) if self.rng.random() < 0.3 else pick([0, 1, 2, -1, 3, 255])
            return self.value("float", i, slot, depth)
        if shape == "str":
            return pick(EDGE_STRS) if edge or self.rng.random() < 0.6 else "".join(self.rng.choice("abcXYZ -_.éß日😀0") for _ in range(self.rng.randint(0, 12)))
        if shape == "bool":
            return bool((i + slot) % 2) if edge else self.rng.random() < 0.5
        if shape == "bytes":
            return pick(EDGE_BYTES)
        if shape == "none":
            return None
        if shape == "unknown":
            # Walk the types, and within each type its edge values, so every edge value is reached.
            return self.value(MIXED[(i + slot) % len(MIXED)], i // len(MIXED) if edge else i, slot, depth)
        if shape == "list" or (isinstance(shape, tuple) and shape[0] in ("list", "set", "list-as-tuple")):
            inner = shape[1] if isinstance(shape, tuple) else "unknown"
            n = 0 if depth > 2 else (i + slot) % 5 if edge else self.rng.randint(0, 6)
            items = [self.value(inner, i + k * 7 + 1, slot + k + 1, depth + 1) for k in range(n)]
            if isinstance(shape, tuple) and shape[0] == "set":
                try:
                    return set(items)
                except TypeError:
                    return set()
            if isinstance(shape, tuple) and shape[0] == "list-as-tuple":
                return tuple(items)
            return items
        kind = shape[0]
        if kind == "union":
            options = shape[1]
            return self.value(options[(i + slot) % len(options)], i // len(options), slot, depth)
        if kind == "tuple":
            return tuple(self.value(s, i, slot + k, depth + 1) for k, s in enumerate(shape[1]))
        if kind == "dict":
            n = 0 if depth > 2 else (i + slot) % 4 if edge else self.rng.randint(0, 5)
            out = {}
            for k in range(n):
                key = self.value(shape[1], i + k * 3, slot + k, depth + 1)
                try:
                    out[key] = self.value(shape[2], i + k * 5 + 2, slot + k, depth + 1)
                except TypeError:
                    pass
            return out
        if kind == "literal":
            return shape[1][(i + slot) % len(shape[1])]
        raise AssertionError(shape)


# ---------------------------------------------------------------------------------------------
# Functions
# ---------------------------------------------------------------------------------------------

CLOCK_AND_RANDOM = {"time", "random", "datetime", "uuid", "secrets"}


ENV_READERS = {"getenv", "getenvb", "environ", "environb"}


def check_recordable(fn, module) -> None:
    """Raise `Unrecordable` for a function whose behavior a recording cannot capture.

    The body is checked statically, together with the module's own functions it calls. This
    catches what a recording cannot see at all (the environment); state and the clock are also
    caught by `record` running every call twice in opposite orders.
    """
    if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
        raise Unrecordable("is a generator")
    if inspect.iscoroutinefunction(fn):
        raise Unrecordable("is async")
    sig = inspect.signature(fn)
    for p in sig.parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            raise Unrecordable(f"takes *{p.name}" if p.kind == p.VAR_POSITIONAL else f"takes **{p.name}")
    _check_body(fn, module, mutated_module_names(module), set(), top=True)


def _check_body(fn, module, mutable_globals: set[str], seen: set, top: bool) -> None:
    if fn in seen:
        return
    seen.add(fn)
    where = "" if top else f" (through {fn.__name__})"
    sig = inspect.signature(fn)
    for p in sig.parameters.values():
        if p.default is not inspect.Parameter.empty and isinstance(p.default, (list, dict, set, bytearray)):
            raise Unrecordable(f"has a mutable default for {p.name}: results depend on earlier calls{where}")
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        raise Unrecordable(f"has no readable source{where}") from None
    params = set(sig.parameters)
    names = vars(module)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            raise Unrecordable(f"assigns module state ({', '.join(node.names)}){where}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in params:
            raise Unrecordable(f"calls its parameter {node.func.id} (a callback){where}")
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            base = node.value.id
            value = names.get(base)
            if value is os and node.attr in ENV_READERS:
                raise Unrecordable(f"reads the environment{where}")
            if base in CLOCK_AND_RANDOM and inspect.ismodule(value):
                raise Unrecordable(f"reads the clock or random ({base}.{node.attr}); --pin-clock is not available yet{where}")
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in params:
            value = names.get(node.id)
            if value is os.environ or value is getattr(os, "environb", None) or value is os.getenv:
                raise Unrecordable(f"reads the environment ({node.id}){where}")
            if node.id in mutable_globals:
                raise Unrecordable(f"reads mutable module state ({node.id}){where}")
            # Follow calls into the module's own functions.
            if inspect.isfunction(value) and value.__module__ == module.__name__ and value is not fn:
                _check_body(value, module, mutable_globals, seen, top=False)


MUTATING_METHODS = {"append", "extend", "insert", "remove", "pop", "clear", "update", "setdefault", "add", "discard", "popitem", "sort", "reverse"}


def mutated_module_names(module) -> set[str]:
    """Module-level names whose value some code in the module changes after import.

    A module-level table that is only read is fine; one that a function appends to, assigns into
    or rebinds through `global` makes every reader depend on earlier calls.
    """
    try:
        tree = ast.parse(inspect.getsource(module))
    except (OSError, TypeError, SyntaxError):
        return set()
    top = {t.id for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
           for t in (node.targets if isinstance(node, ast.Assign) else [node.target]) if isinstance(t, ast.Name)}
    mutated = set()
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.Global):
                mutated.update(node.names)
            elif isinstance(node, (ast.Subscript, ast.Attribute)) and isinstance(node.ctx, (ast.Store, ast.Del)) and isinstance(node.value, ast.Name):
                mutated.add(node.value.id)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Subscript) and isinstance(node.target.value, ast.Name):
                mutated.add(node.target.value.id)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.attr in MUTATING_METHODS:
                mutated.add(node.func.value.id)
    return mutated & top


def params_of(fn) -> list[Param]:
    sig = inspect.signature(fn)
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    out = []
    for p in sig.parameters.values():
        hint = hints.get(p.name, inspect.Parameter.empty)
        shape = shape_of(hint) if hint is not inspect.Parameter.empty else infer_shape(fn, p)
        kind = "keyword" if p.kind == p.KEYWORD_ONLY else "positional"
        has_default = p.default is not inspect.Parameter.empty
        out.append(Param(p.name, kind, shape, has_default, p.default if has_default else None))
    return out


def calls_for(fn, count: int, seed: int) -> list[tuple[list[Any], dict[str, Any]]]:
    """`count` deterministic calls: (args, kwargs). Parameters with defaults are sometimes left
    out, so the defaults are exercised too."""
    params = params_of(fn)
    gen = Generator(seed)
    calls = []
    optional = [k for k, p in enumerate(params) if p.has_default]
    for i in range(count):
        args, kwargs = [], {}
        # Every third call leaves out the parameters with defaults from one point on, so the
        # defaults are exercised. Once a positional one is left out, every later positional one is
        # too, or the next value would land in its place.
        omit_from = optional[(i // 3) % len(optional)] if optional and i % 3 == 2 else len(params)
        chosen: dict[str, Any] = {}
        for slot, p in enumerate(params):
            if slot >= omit_from and p.has_default:
                continue
            value = gen.value(p.shape, i, slot)
            # One call in eight gives parameters of the same type equal values (equal sides,
            # grey colors, a == b branches), as a copy so they are not the same object.
            key = repr(p.shape)
            if i % 8 == 5 and key in chosen:
                value = copy.deepcopy(chosen[key])
            chosen.setdefault(key, value)
            if p.kind == "keyword":
                kwargs[p.name] = value
            else:
                args.append(value)
        calls.append((args, kwargs))
    return calls
