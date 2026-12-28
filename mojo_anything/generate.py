"""Edge-case arguments for a Python function, from its type hints or, failing that, its body.

Deterministic: the same function, seed and count give the same calls.
"""

from __future__ import annotations

import array
import ast
import inspect
import math
import os
import random
import struct
import sys
import textwrap
import types
import typing
from dataclasses import dataclass
from typing import Any

from mojo_anything.cases import NUMPY_DTYPES, copy_value, is_ndarray, ndarray_dtype, view_typecode

EDGE_INTS = [0, 1, -1, 2, -2, 7, 10, 255, 256, -129, 2**31 - 1, -(2**31), 2**53, 2**63 - 1, -(2**63), 2**63, 2**64, -(2**70)]
EDGE_FLOATS = [
    0.0, -0.0, 0.5, -0.5, 1.0, -1.0, 2.5, -2.5, 1 / 3, 2 / 3, 0.1, 0.2, 0.25, 0.75, 1e-300, 5e-324,
    1e300, 1.7976931348623157e308, float("nan"), float("inf"), float("-inf"), 123.456,
]
EDGE_STRS = [
    "", "a", " ", "Hello World", "hello-world", "  padded  ", "a,b,c", "a.b.c", "a..b", "x/y/z",
    "0", "-1.5", "1e3", "\t\n", "héllo", "ünïcödé", "é", "İstanbul", "ß", "ǅ", "日本語のテキスト",
    "😀👍🏽", "a‍b", " nbsp", "١٢٣", "KK", "{name}", "%s", "\\", '"quoted"', "a" * 300,
    # Code points from every plane, and pairs that share their low 16 bits (a port keeping 16 bits
    # of each code point must differ on them): #54.
    "A\U00010041", "\uf600\U0001f600", "\u4e00\U00024e00", "\U00020000\U0002a6d6", "\U0010ffff",
    "\U000e0041", "e\u0301", "\ufffd\uffff", "\u0080\u07ff\u0800", "A", "\U00010041", "\uf600", "\U0001f600",
]
# Characters random strings are made of: every plane, the edges of the UTF-8 lengths, and pairs
# that share their low 16 bits. Surrogates are left out (a str holding one is another value).
STR_CHARS = (
    "abcAXYZ -_.0"  # ASCII
    "éß\u0080\u00ff\u07ff"  # two UTF-8 bytes
    "日\u0800\uffff\ufffd\u0301\uf600\u4e00"  # three
    "\U00010000\U00010041\U0001f600\U00020000\U00024e00\U000e0041\U0010ffff"  # four
)
# Characters that share their low 16 bits with another of them: strings of these alone make two
# arguments hold a colliding pair often enough for a held-out draw to catch a 16-bit port.
TWINS = "A\U00010041\U000e0041\uf600\U0001f600\uffff\U0010ffff"
# Ranges a random code point is also drawn from: the BMP (no surrogates), the supplementary
# multilingual and ideographic planes, and planes 14 to 16.
STR_RANGES = ((0x20, 0xD7FF), (0xE000, 0xFFFF), (0x10000, 0x1FFFF), (0x20000, 0x2FFFF), (0xE0000, 0x10FFFF))
EDGE_BYTES = [b"", b"a", b"\x00", b"\xff\xfe", b"hello", bytes(range(16)), bytes(range(256)), b"\x00" * 64]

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
    if hint in (int, float, str, bool, bytes, bytearray):
        return hint.__name__
    if hint is typing.Any:
        return "unknown"
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if hint is array.array or origin is array.array:  # its typecode comes from real calls (`array_typecodes`)
        return "array"
    if hint is memoryview:  # the same: its format from real calls
        return "memoryview"
    if _names_ndarray(hint) or _names_ndarray(origin):  # numpy.ndarray, numpy.typing.NDArray[...]: its dtype from real calls
        return "ndarray"
    if origin in (typing.Union, types.UnionType):
        return ("union", tuple(shape_of(a) for a in args))
    if origin in (list, typing.List) or hint is list:
        return ("list", shape_of(args[0]) if args else "unknown")
    if origin is set or hint is set:
        return ("set", shape_of(args[0]) if args else "unknown")
    if origin is frozenset or hint is frozenset:  # drawn as one: a caller's frozenset hashes, a set does not
        return ("frozenset", shape_of(args[0]) if args else "unknown")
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

    def _char(self) -> str:
        """A character for a random string: mostly from STR_CHARS, sometimes any code point of a plane."""
        draw = self.rng.random()
        if draw < 0.15:
            return self.rng.choice(TWINS)
        if draw < 0.8:
            return self.rng.choice(STR_CHARS)
        lo, hi = self.rng.choice(STR_RANGES)
        return chr(self.rng.randint(lo, hi))

    def array_item(self, typecode: str, i: int, slot: int) -> Any:
        """An item an array of `typecode` holds: its range's ends and small values, or a float
        (a float32 one for `f`)."""
        if typecode in "fd":
            value = self.value("float", i, slot)
            if typecode == "d":
                return value
            if math.isfinite(value) and abs(value) > 3.4e38:  # beyond a float32: what storing it gives
                value = math.copysign(math.inf, value)
            return struct.unpack("f", struct.pack("f", value))[0]
        bits = 8 * array.array(typecode).itemsize
        lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if typecode.islower() else (0, (1 << bits) - 1)
        edges = [v for v in (0, 1, -1, 2, 7, 100, lo, hi, lo + 1, hi - 1, 255, 256, 65535) if lo <= v <= hi]
        if i < 64 or self.rng.random() < 0.5:
            return edges[(i + 3 * slot) % len(edges)]
        return self.rng.randint(lo, hi)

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
            return pick(EDGE_STRS) if edge or self.rng.random() < 0.6 else "".join(self._char() for _ in range(self.rng.randint(0, 12)))
        if shape == "bool":
            return bool((i + slot) % 2) if edge else self.rng.random() < 0.5
        if shape == "bytes":
            if edge or self.rng.random() < 0.3:
                return pick(EDGE_BYTES)
            length = self.rng.randint(0, 16) if self.rng.random() < 0.5 else self.rng.randint(0, 300)
            return bytes(self.rng.randrange(256) for _ in range(length))
        if shape == "bytearray":  # a new one each call: the function may change it
            return bytearray(self.value("bytes", i, slot, depth))
        if shape in BUFFERS:
            raise Unrecordable(f"{BUFFERS[shape]} whose typecode no real call shows")
        if isinstance(shape, tuple) and shape[0] in BUFFERS:  # a new one each call, of the recorded typecode
            n = 0 if depth > 2 else (i + slot) % 6 if edge else self.rng.randint(0, 40)
            typecode = NUMPY_DTYPES[shape[1]] if shape[0] == "ndarray" else shape[1]
            items = array.array(typecode, [self.array_item(typecode, i + k * 7 + 1, slot + k + 1) for k in range(n)])
            if shape[0] == "ndarray":
                import numpy

                return numpy.frombuffer(items, dtype=shape[1]).copy() if n else numpy.zeros(0, dtype=shape[1])
            return items if shape[0] == "array" else memoryview(items)
        if shape == "none":
            return None
        if shape == "unknown":
            # Walk the types, and within each type its edge values, so every edge value is reached.
            return self.value(MIXED[(i + slot) % len(MIXED)], i // len(MIXED) if edge else i, slot, depth)
        if shape == "list" or (isinstance(shape, tuple) and shape[0] in ("list", "set", "frozenset", "list-as-tuple")):
            inner = shape[1] if isinstance(shape, tuple) else "unknown"
            n = 0 if depth > 2 else (i + slot) % 5 if edge else self.rng.randint(0, 6)
            items = [self.value(inner, i + k * 7 + 1, slot + k + 1, depth + 1) for k in range(n)]
            if isinstance(shape, tuple) and shape[0] in ("set", "frozenset"):
                kind = set if shape[0] == "set" else frozenset
                try:
                    return kind(items)
                except TypeError:
                    return kind()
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

CLOCK_AND_RANDOM = {"time", "random", "datetime", "uuid", "secrets", "_random", "_datetime"}
# Reading these is not reading the clock or random.
CLOCK_HARMLESS = {"sleep", "struct_time", "timedelta", "timezone", "tzinfo", "MINYEAR", "MAXYEAR"}
# Class methods of datetime's classes that read the clock.
CLOCK_METHODS = {"now", "today", "utcnow", "fromtimestamp", "utcfromtimestamp"}
ENV_READERS = {"getenv", "getenvb", "environ", "environb", "getcwd", "getcwdb", "getlogin", "getpid", "getppid",
               "uname", "getuid", "geteuid", "getgid", "getegid", "getgroups", "cpu_count", "times", "urandom"}
# Other modules whose functions describe the machine or the user rather than the arguments.
MACHINE_MODULES = {"getpass", "socket", "_socket", "pwd", "grp", "platform", "resource", "subprocess", "shutil", "posix", "nt"}
# ...except these, which only compute.
MACHINE_HARMLESS = {"platform": {"python_version", "python_implementation"}}


def check_recordable(fn, module) -> None:
    """Raise `Unrecordable` for a function whose behavior a recording cannot capture.

    The body is checked statically, together with the project's own functions it calls (in this
    module or a sibling one, cached ones included). This catches what a recording cannot see at
    all (the environment, a clock that does not change during the run); state and the clock are
    also caught by `record` running every call again in another order.
    """
    if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
        raise Unrecordable("is a generator")
    if inspect.iscoroutinefunction(fn):
        raise Unrecordable("is async")
    sig = inspect.signature(fn)
    for p in sig.parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            raise Unrecordable(f"takes *{p.name}" if p.kind == p.VAR_POSITIONAL else f"takes **{p.name}")
    _check_body(fn, module, set(), top=True)


def _is_project_code(module) -> bool:
    """A module of the project being recorded, as opposed to Python or an installed package."""
    file = getattr(module, "__file__", None)
    if not file:
        return False
    path = os.path.realpath(file)
    return not any(path.startswith(os.path.realpath(p) + os.sep) for p in {sys.base_prefix, sys.prefix})


def _clock_reason(name: str, value, attr: str | None) -> str | None:
    """Why `name` (or `name.attr`) reads the clock or random, or None."""
    if inspect.ismodule(value) and value.__name__ in CLOCK_AND_RANDOM:
        if attr in CLOCK_HARMLESS:
            return None
        return f"{name}.{attr}" if attr else name
    owner = getattr(value, "__module__", None)
    if owner in CLOCK_AND_RANDOM:
        if isinstance(value, type):  # datetime, date: only their clock-reading constructors
            return f"{name}.{attr}" if attr in CLOCK_METHODS else None
        if getattr(value, "__name__", name) in CLOCK_HARMLESS:
            return None
        return name
    if isinstance(value, random.Random):
        return name
    return None


def _check_body(fn, module, seen: set, top: bool) -> None:
    fn = inspect.unwrap(fn)
    if fn in seen:
        return
    seen.add(fn)
    where = "" if top else f" (through {fn.__qualname__})"
    sig = inspect.signature(fn)
    for p in sig.parameters.values():
        if p.default is not inspect.Parameter.empty and isinstance(p.default, (list, dict, set, bytearray)):
            raise Unrecordable(f"has a mutable default for {p.name}: results depend on earlier calls{where}")
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        raise Unrecordable(f"has no readable source{where}") from None
    params = set(sig.parameters)
    names = {**vars(module), **_local_imports(tree)}
    mutable_globals = mutated_module_names(module)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            raise Unrecordable(f"assigns module state ({', '.join(node.names)}){where}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in params:
            raise Unrecordable(f"calls its parameter {node.func.id} (a callback){where}")
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2
                and not (isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str))):
            raise Unrecordable(f"looks up an attribute by a computed name, which record cannot check{where}")
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id not in params:
            base = node.value.id
            value = names.get(base)
            if value is os and node.attr in ENV_READERS:
                raise Unrecordable(f"reads the environment (os.{node.attr}){where}")
            if inspect.ismodule(value) and value.__name__ in MACHINE_MODULES and node.attr not in MACHINE_HARMLESS.get(value.__name__, ()):
                raise Unrecordable(f"reads the machine or the user ({base}.{node.attr}){where}")
            # A method of a class of the project: `Config.user()`, or `_config.user()` on an instance.
            cls = value if isinstance(value, type) else type(value)
            if getattr(sys.modules.get(cls.__module__), "__file__", None) and _is_project_code(sys.modules[cls.__module__]):
                member = inspect.getattr_static(cls, node.attr, None)
                if isinstance(member, (staticmethod, classmethod)):
                    member = member.__func__
                if member is not None:
                    _follow(member, fn, seen)
            if value is os.path and node.attr in ("expanduser", "expandvars", "abspath", "realpath"):
                raise Unrecordable(f"reads the environment (os.path.{node.attr}){where}")
            reason = _clock_reason(base, value, node.attr)
            if reason:
                raise Unrecordable(f"reads the clock or random ({reason}); --pin-clock is not available yet{where}")
            # A function of a sibling module of the project: `helpers.clean(...)`.
            member = getattr(value, node.attr, None) if inspect.ismodule(value) and _is_project_code(value) else None
            if member is not None:
                _follow(member, fn, seen)
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute) and node.value.attr == "path"
                and isinstance(node.value.value, ast.Name) and names.get(node.value.value.id) is os
                and node.attr in ("expanduser", "expandvars", "abspath", "realpath")):
            raise Unrecordable(f"reads the environment (os.path.{node.attr}){where}")
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in params:
            value = names.get(node.id)
            if value is os.environ or value is getattr(os, "environb", None) or value in (os.getenv, os.getcwd, os.path.expanduser):
                raise Unrecordable(f"reads the environment ({node.id}){where}")
            if callable(value) and getattr(value, "__module__", None) in MACHINE_MODULES and getattr(value, "__name__", "") not in MACHINE_HARMLESS.get(value.__module__, ()):
                raise Unrecordable(f"reads the machine or the user ({node.id}){where}")
            if not isinstance(value, type) and not inspect.ismodule(value):
                reason = _clock_reason(node.id, value, None)
                if reason:
                    raise Unrecordable(f"reads the clock or random ({reason}); --pin-clock is not available yet{where}")
            if node.id in mutable_globals:
                raise Unrecordable(f"reads mutable module state ({node.id}){where}")
            _follow(value, fn, seen)


def _follow(value, fn, seen: set) -> None:
    """Check the body of a function of the project (this module or a sibling), unwrapping caches."""
    target = inspect.unwrap(value) if callable(value) and hasattr(value, "__wrapped__") else value
    if inspect.isfunction(target) and target is not fn:
        owner = sys.modules.get(target.__module__)
        if owner is not None and _is_project_code(owner):
            _check_body(target, owner, seen, top=False)


def _local_imports(tree: ast.AST) -> dict:
    """Names bound by `import` statements inside a function body, resolved."""
    import importlib

    names = {}
    for node in ast.walk(tree):
        try:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    module = importlib.import_module(alias.name)
                    names[alias.asname or alias.name.split(".")[0]] = module if alias.asname else importlib.import_module(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                module = importlib.import_module(node.module)
                for alias in node.names:
                    if hasattr(module, alias.name):
                        names[alias.asname or alias.name] = getattr(module, alias.name)
        except ImportError:
            continue
    return names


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
        # A local bound to a module-level name (`g = G`, `g: list = G`, `g, h = G, 0`, `(g := G)`)
        # is that name: changing it changes the module's. A parameter is the caller's, never it.
        a = func.args
        params = {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, *([a.vararg] if a.vararg else []), *([a.kwarg] if a.kwarg else [])]}
        alias: dict[str, set[str]] = {}

        def bind(target, value) -> None:
            if isinstance(target, ast.Name) and isinstance(value, ast.Name) and target.id not in params:
                alias.setdefault(target.id, set()).update(alias.get(value.id, set()) | ({value.id} - params))
            elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts):
                for t, v in zip(target.elts, value.elts):
                    bind(t, v)

        for _ in range(3):
            for node in ast.walk(func):
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        bind(t, node.value)
                elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                    bind(node.target, node.value)

        def changed(name: str) -> None:
            if name not in params:
                mutated.add(name)
            mutated.update(alias.get(name, ()))

        for node in ast.walk(func):
            if isinstance(node, ast.Global):
                mutated.update(node.names)
            elif isinstance(node, (ast.Subscript, ast.Attribute)) and isinstance(node.ctx, (ast.Store, ast.Del)) and isinstance(node.value, ast.Name):
                changed(node.value.id)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Subscript) and isinstance(node.target.value, ast.Name):
                changed(node.target.value.id)
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id in alias:
                # `g += [k]` changes a list (dict, set) in place; on an int or a str it rebinds g.
                for name in alias[node.target.id]:
                    if isinstance(getattr(module, name, None), (list, dict, set, bytearray)):
                        mutated.add(name)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.attr in MUTATING_METHODS:
                changed(node.func.value.id)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.NamedExpr) \
                    and isinstance(node.func.value.target, ast.Name) and node.func.attr in MUTATING_METHODS:
                changed(node.func.value.target.id)  # `(y := G).append(k)`
    return mutated & top


def params_of(fn, placeholders: frozenset[str] = frozenset()) -> list[Param]:
    """`placeholders`: parameters given `None` here, for the caller to fill (instances of a class
    being recorded, docs/classes.md)."""
    sig = inspect.signature(fn)
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    out = []
    for p in sig.parameters.values():
        hint = hints.get(p.name, inspect.Parameter.empty)
        if p.name in placeholders:
            shape = "none"
        else:
            shape = shape_of(hint) if hint is not inspect.Parameter.empty else infer_shape(fn, p)
        kind = "keyword" if p.kind == p.KEYWORD_ONLY else "positional"
        has_default = p.default is not inspect.Parameter.empty
        out.append(Param(p.name, kind, shape, has_default, p.default if has_default else None))
    return out


# The shapes whose element type comes from real calls (`array_typecodes`), and how to name them.
BUFFERS = {"array": "an array.array", "memoryview": "a memoryview", "ndarray": "a NumPy array"}


def _names_ndarray(hint: Any, seen: frozenset = frozenset()) -> bool:
    """numpy.ndarray, or numpy.typing's NDArray alias (a TypeAliasType whose value is one)."""
    if getattr(hint, "__name__", None) == "ndarray" and getattr(hint, "__module__", None) == "numpy":
        return True
    if type(hint).__name__ != "TypeAliasType" or id(hint) in seen:
        return False
    try:
        value = hint.__value__  # NDArray: `type NDArray[T] = ndarray[...]`; evaluated lazily, so it may fail
    except Exception:  # noqa: BLE001 - an alias naming something undefined is no NumPy array
        return False
    return _names_ndarray(typing.get_origin(value) or value, seen | {id(hint)})


def hinted_dtype(hint: Any) -> str | None:
    """The dtype a NumPy array hint names (`NDArray[np.int32]`, `np.ndarray[Any, np.dtype[np.int32]]`),
    when it is one a port takes; None for none or another."""
    args = typing.get_args(hint)
    if len(args) == 2:  # ndarray[shape, dtype[...]]: a shape of more than one dimension is no span
        dims = typing.get_args(args[0]) if typing.get_origin(args[0]) is tuple else None
        if dims is not None and Ellipsis not in dims and len(dims) != 1:  # `tuple[Any, ...]`: any shape, NumPy's own
            raise Unrecordable(f"hints an array of {len(dims)} dimensions (a port takes one)")
        args = typing.get_args(args[1])
    if len(args) != 1:
        return None
    try:
        import numpy

        name = numpy.dtype(args[0]).name
    except Exception:  # noqa: BLE001 - a TypeVar, Any, a generic
        return None
    return name if name in NUMPY_DTYPES else None


def _buffer_in(shape: Any) -> str | None:
    """The first array.array or memoryview shape anywhere in `shape` ("array", "memoryview"), or None."""
    if shape in BUFFERS:
        return shape
    if not isinstance(shape, tuple):
        return None
    kind = shape[0]
    if kind in BUFFERS:
        return kind
    if kind in ("union", "tuple"):
        inner = list(shape[1])
    elif kind == "dict":
        inner = [shape[1], shape[2]]
    elif kind in ("list", "set", "frozenset", "list-as-tuple"):
        inner = [shape[1]]
    else:
        return None
    return next((found for s in inner if (found := _buffer_in(s))), None)


def _holds_array(shape: Any) -> bool:
    """Whether an array.array or memoryview is anywhere in `shape`."""
    return _buffer_in(shape) is not None


def _buffer_named(shape: Any) -> str:
    return BUFFERS[_buffer_in(shape) or "array"]


def nested_array_reason(name: str, shape: Any = "array") -> str:
    return f"has {_buffer_named(shape)} inside the parameter {name}: only a parameter that is one is taken"


def method_array_reason(name: str, shape: Any = "array") -> str:
    return f"a method takes {_buffer_named(shape)} ({name}): not supported yet (a function's parameter is)"


def _no_typecode(name: str, shape: str) -> str:
    what = {"array": "typecode", "memoryview": "format", "ndarray": "dtype"}[shape]
    hint = " (or hint it: NDArray[np.int32])" if shape == "ndarray" else ""
    return f"takes {BUFFERS[shape]} ({name}) and no real call shows its {what}: give some with --inputs or --from-tests{hint}"


def array_typecodes(fn, calls: list[tuple[list[Any], dict[str, Any]]]) -> dict[str, str]:
    """The typecode of each array.array parameter, from real calls (`--inputs`, the tests'):
    one per parameter (the port takes one element type). Raises `Unrecordable` with the reason
    for a parameter no call gives an array, or two typecodes."""
    params = params_of(fn)
    wanted = {p.name: p.shape for p in params if p.shape in BUFFERS}
    for p in params:
        if p.shape not in BUFFERS and _holds_array(p.shape):
            raise Unrecordable(nested_array_reason(p.name, p.shape))
    if not wanted:
        return {}
    sig = inspect.signature(fn)
    seen: dict[str, set[str]] = {name: set() for name in wanted}
    hinted: dict[str, str] = {}
    if "ndarray" in wanted.values():  # an NDArray hint's own dtype counts as one more call's
        try:
            hints = typing.get_type_hints(fn)
        except Exception:  # noqa: BLE001 - params_of read them already; none here then
            hints = {}
        for name, shape in wanted.items():
            dtype = hinted_dtype(hints.get(name)) if shape == "ndarray" else None
            if dtype:
                hinted[name] = dtype
                seen[name].add(dtype)
    for args, kwargs in calls:
        try:
            bound = sig.bind(*args, **kwargs)
        except TypeError:
            continue
        for name, shape in wanted.items():
            value = bound.arguments.get(name)
            if shape == "array" and type(value) is array.array:
                seen[name].add(value.typecode)
            elif shape == "ndarray" and is_ndarray(value):
                dtype = ndarray_dtype(value)
                if isinstance(dtype, tuple):
                    raise Unrecordable(f"is given {dtype[1]} for {name}")
                seen[name].add(dtype)
            elif shape == "memoryview" and type(value) is memoryview:
                typecode = view_typecode(value)
                if isinstance(typecode, tuple):
                    raise Unrecordable(f"is given {typecode[1]} for {name}")
                seen[name].add(typecode)
    out = {}
    for name, shape in wanted.items():
        if not seen[name]:
            raise Unrecordable(_no_typecode(name, shape))
        if len(seen[name]) > 1:
            kinds = {"array": "arrays of typecodes", "memoryview": "memoryviews of formats", "ndarray": "NumPy arrays of dtypes"}[shape]
            named = ", ".join(f"{d} (its hint)" if d == hinted.get(name) else d for d in sorted(seen[name]))
            raise Unrecordable(f"takes {kinds} {named} for {name}: the port takes one element type")
        out[name] = seen[name].pop()
    return out


def calls_for(fn, count: int, seed: int, placeholders: frozenset[str] = frozenset(),
              typecodes: dict[str, str] | None = None) -> list[tuple[list[Any], dict[str, Any]]]:
    """`count` deterministic calls: (args, kwargs). Parameters with defaults are sometimes left
    out, so the defaults are exercised too. `typecodes`: each array.array parameter's
    (`array_typecodes`)."""
    params = params_of(fn, placeholders)
    for k, p in enumerate(params):
        if p.shape in BUFFERS:
            if not (typecodes or {}).get(p.name):
                raise Unrecordable(_no_typecode(p.name, p.shape))
            params[k] = Param(p.name, p.kind, (p.shape, typecodes[p.name]), p.has_default, p.default)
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
                value = copy_value(chosen[key])
            chosen.setdefault(key, value)
            if p.kind == "keyword":
                kwargs[p.name] = value
            else:
                args.append(value)
        calls.append((args, kwargs))
    return calls
