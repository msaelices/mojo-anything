"""Whether a class can be ported as a struct, by the rules of docs/classes.md (#64).

`plan_class` reads a class's source and returns its fields (the attributes `__init__` assigns on
`self`, in order), its methods, and every reason it cannot be ported (`blocks`) or must be ported
with care (`risks`), each at a line. It judges structure only: what the methods' bodies do is
scanned by analyze like any function's. The rules keep out what gate cannot check: a field a
caller could hold a reference into (aliasing), state the fields do not capture, and behavior
Python derives from the class itself (identity, the default `repr` and `hash`).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

# Special methods a port may define, with the rules docs/classes.md gives each (the shim defines
# exactly those the original defines, so Python's own fallbacks stay).
OPERATORS = {"add", "sub", "mul", "truediv", "floordiv", "mod", "pow", "matmul", "lshift", "rshift", "and", "or", "xor"}
SPECIAL = {"__init__", "__eq__", "__ne__", "__hash__", "__lt__", "__le__", "__gt__", "__ge__", "__str__", "__repr__",
           "__len__", "__bool__", "__getitem__", "__contains__", "__neg__", "__pos__", "__abs__",
           *(f"__{op}__" for op in OPERATORS), *(f"__r{op}__" for op in OPERATORS), *(f"__i{op}__" for op in OPERATORS)}
# Type hints whose values cannot be changed in place: a field holding one cannot be aliased.
IMMUTABLE_HINTS = {"int", "float", "str", "bool", "bytes", "complex", "None", "tuple", "frozenset", "Optional", "Literal"}
# Built-ins that read a container without keeping a reference to it.
KEEPS_NOTHING = {"len", "sum", "min", "max", "sorted", "list", "tuple", "set", "frozenset", "dict", "str", "repr", "any", "all",
                 "enumerate", "zip", "reversed", "bool", "int", "float", "abs", "round", "print", "map", "filter", "isinstance"}
# Calls whose result is immutable whatever their arguments.
IMMUTABLE_CALLS = {"int", "float", "str", "bool", "bytes", "tuple", "frozenset", "len", "abs", "round", "repr", "hash", "ord", "chr",
                   "any", "all", "isinstance", "complex"}
# Names that reach the class machinery, which a struct does not have.
MAGIC_ATTRS = {"__dict__", "__class__", "__slots__", "__weakref__", "__module__", "__qualname__"}
MAGIC_CALLS = {"vars", "setattr", "getattr", "delattr", "id", "type", "super", "object"}


@dataclass
class ClassPlan:
    name: str
    line: int
    fields: list[str] = field(default_factory=list)
    methods: list[str] = field(default_factory=list)
    blocks: list[tuple[int, str, str]] = field(default_factory=list)  # (line, what, why)
    risks: list[tuple[int, str, str]] = field(default_factory=list)

    def block(self, node: ast.AST | int, what: str, why: str) -> None:
        self.blocks.append((node if isinstance(node, int) else node.lineno, what, why))

    def risk(self, node: ast.AST, what: str, why: str) -> None:
        self.risks.append((node.lineno, what, why))


def _hint_is_immutable(hint: ast.expr | None) -> bool:
    if hint is None:
        return False
    if isinstance(hint, ast.Constant) and hint.value is None:
        return True
    if isinstance(hint, ast.Name):
        return hint.id in IMMUTABLE_HINTS
    if isinstance(hint, ast.Attribute):
        return hint.attr in IMMUTABLE_HINTS
    if isinstance(hint, ast.Subscript):  # tuple[int, ...], Optional[str], Literal[...]
        base = hint.value.id if isinstance(hint.value, ast.Name) else getattr(hint.value, "attr", "")
        inner = hint.slice.elts if isinstance(hint.slice, ast.Tuple) else [hint.slice]
        return base in {"tuple", "frozenset", "Optional", "Literal"} and (base == "Literal" or all(
            _hint_is_immutable(e) or (isinstance(e, ast.Constant) and e.value is Ellipsis) for e in inner))
    if isinstance(hint, ast.BinOp) and isinstance(hint.op, ast.BitOr):  # int | None
        return _hint_is_immutable(hint.left) and _hint_is_immutable(hint.right)
    return False


def _self_attr(node: ast.AST, selfname: str) -> str | None:
    """`attr` when node is `self.attr`."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == selfname:
        return node.attr
    return None


def _targets(stmt: ast.stmt) -> list[ast.expr]:
    if isinstance(stmt, ast.Assign):
        out = []
        for t in stmt.targets:
            out += t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]
        return out
    if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        return [stmt.target]
    return []


def _params(fn: ast.FunctionDef) -> dict[str, ast.expr | None]:
    a = fn.args
    return {p.arg: p.annotation for p in [*a.posonlyargs, *a.args, *a.kwonlyargs]}


def plan_class(cls: ast.ClassDef, unit_classes: dict[str, ast.ClassDef]) -> ClassPlan:
    """`unit_classes`: every class the unit defines, by name (for subclasses and instance fields)."""
    plan = ClassPlan(cls.name, cls.lineno)
    bases = [b for b in cls.bases if not (isinstance(b, ast.Name) and b.id == "object")]
    if bases:
        plan.block(cls, "inheritance", f"class {cls.name}({', '.join(ast.unparse(b) for b in bases)}): Mojo has traits, not subclassing")
    subclasses = [n for n, c in unit_classes.items() if any(isinstance(b, ast.Name) and b.id == cls.name for b in c.bases)]
    if subclasses:
        plan.block(cls, "inheritance", f"class {cls.name} is subclassed by {', '.join(subclasses)}: Mojo has traits, not subclassing")
    for deco in cls.decorator_list:
        plan.block(deco, "class decorator", f"@{ast.unparse(deco)}: not in this version (docs/classes.md)")
    for kw in cls.keywords:
        plan.block(cls, "metaclass", f"class keyword {kw.arg}=: a struct has no metaclass")

    methods: dict[str, ast.FunctionDef] = {}
    for stmt in cls.body:
        if isinstance(stmt, ast.FunctionDef):
            methods[stmt.name] = stmt
        elif isinstance(stmt, ast.AsyncFunctionDef):
            plan.block(stmt, "async method", f"{stmt.name}: Mojo has no async methods to port it to")
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            for t in _targets(stmt):
                name = t.id if isinstance(t, ast.Name) else ast.unparse(t)
                if name == "__slots__":
                    plan.block(stmt, "__slots__", "a struct has no __slots__")
                elif stmt.value is not None and not _literal_immutable(stmt.value):
                    plan.block(stmt, f"class attribute {name}", "a class attribute must be an immutable constant (a struct's `comptime`)")
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            pass  # the docstring
        elif not isinstance(stmt, ast.Pass):
            plan.block(stmt, "class body", f"a `{type(stmt).__name__}` statement in the class body: only methods and constants are ported")
    plan.methods = list(methods)

    for name, fn in methods.items():
        for deco in fn.decorator_list:
            plan.block(deco, "decorated method", f"{name}: @{ast.unparse(deco)} is not in this version (docs/classes.md)")
        if name.startswith("__") and name.endswith("__") and name not in SPECIAL:
            plan.block(fn, f"special method {name}", "not one this version ports (docs/classes.md)")
        if not (fn.args.posonlyargs or fn.args.args):
            plan.block(fn, "method without self", f"{name} takes no `self`")

    init = methods.get("__init__")
    if init is not None:
        _fields_of_init(plan, init)
    selfnames = {name: (fn.args.posonlyargs + fn.args.args)[0].arg for name, fn in methods.items() if fn.args.posonlyargs or fn.args.args}
    for name, fn in methods.items():
        if name in selfnames:
            _method_rules(plan, cls, name, fn, selfnames[name], methods)
    _aliasing(plan, methods, selfnames, set(unit_classes))
    return plan


def _literal_immutable(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return True
    if isinstance(value, ast.Tuple):
        return all(_literal_immutable(e) for e in value.elts)
    if isinstance(value, (ast.UnaryOp, ast.BinOp)):
        return all(_literal_immutable(e) for e in ast.iter_child_nodes(value) if isinstance(e, ast.expr))
    return False


def _fields_of_init(plan: ClassPlan, init: ast.FunctionDef) -> None:
    """The fields: assigned on `self` by `__init__`'s own top-level statements, on every path."""
    if not (init.args.posonlyargs or init.args.args):
        return
    selfname = (init.args.posonlyargs + init.args.args)[0].arg
    for stmt in init.body:
        for t in _targets(stmt):
            attr = _self_attr(t, selfname)
            if attr is not None and attr not in plan.fields:
                if isinstance(stmt, ast.AugAssign):
                    plan.block(stmt, f"field {attr}", f"`{ast.unparse(stmt)}` before {attr} is assigned")
                plan.fields.append(attr)
    for node in ast.walk(init):
        if isinstance(node, ast.stmt) and node not in init.body:
            for t in _targets(node):
                attr = _self_attr(t, selfname)
                if attr is not None and attr not in plan.fields:
                    plan.block(node, f"field {attr}", "assigned only on some paths of __init__: every field must exist after it")
    # `self` must not escape __init__, nor run methods before every field exists.
    for node in ast.walk(init):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and _self_attr(node.func, selfname) is not None:
            plan.block(node, "__init__ calls a method", f"`{ast.unparse(node.func)}()` in __init__: not in this version")
    receivers = {id(n.value) for n in ast.walk(init) if isinstance(n, ast.Attribute)}
    for node in ast.walk(init):
        if isinstance(node, ast.Name) and node.id == selfname and isinstance(node.ctx, ast.Load) and id(node) not in receivers:
            plan.block(node, "self escapes __init__", f"`{selfname}` is passed on or stored in __init__: an instance must not exist elsewhere before it is built")
            break


def _method_rules(plan: ClassPlan, cls: ast.ClassDef, name: str, fn: ast.FunctionDef, selfname: str, methods: dict) -> None:
    defines = set(methods)
    for node in ast.walk(fn):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)) and _self_attr(node, selfname) is not None:
            if isinstance(node.ctx, ast.Del):
                plan.block(node, f"del {selfname}.{node.attr}", "a field cannot be deleted from a struct")
            elif node.attr not in plan.fields:
                plan.block(node, f"attribute {node.attr}", f"assigned on `{selfname}` in {name} but not by __init__: a struct's fields are fixed when it is built")
        if isinstance(node, ast.Attribute) and node.attr in MAGIC_ATTRS:
            plan.block(node, node.attr, f"{name} reaches the class machinery, which a struct does not have")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            call, args = node.func.id, node.args
            on_self = bool(args) and isinstance(args[0], ast.Name) and args[0].id == selfname
            if call in MAGIC_CALLS and (on_self or call in {"setattr", "delattr", "super", "type"}):
                plan.block(node, f"{call}()", f"{name} reaches the class machinery, which a struct does not have")
            if call in ("repr", "str", "format") and on_self and not ({"__repr__", "__str__"} & defines):
                plan.block(node, f"{call}({selfname})", "relies on Python's default __repr__, which holds a memory address")
            if call == "hash" and on_self and "__hash__" not in defines:
                plan.block(node, f"hash({selfname})", "relies on Python's default, id-based hash")
            if call == "hash" and name == "__hash__":
                plan.block(node, "__hash__ calls hash()", "Python's hash of a value is not Mojo's: port the arithmetic, or keep the class in Python (docs/classes.md)")
        if isinstance(node, ast.FormattedValue) and isinstance(node.value, ast.Name) and node.value.id == selfname \
                and not ({"__repr__", "__str__"} & defines):
            plan.block(node, f"f-string of {selfname}", "relies on Python's default __repr__, which holds a memory address")
        if isinstance(node, ast.Compare) and any(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops) \
                and any(isinstance(x, ast.Name) and x.id == selfname for x in [node.left, *node.comparators]):
            plan.block(node, f"{selfname} is ...", "compares identity, which a port's instance does not keep")


def _aliasing(plan: ClassPlan, methods: dict, selfnames: dict, unit_classes: set[str]) -> None:
    """A field a caller could hold a reference into is refused (docs/classes.md, Aliasing)."""
    mutable: set[str] = set()
    for name, fn in methods.items():
        if name not in selfnames:
            continue
        selfname, params = selfnames[name], _params(fn)
        for stmt in ast.walk(fn):
            for t in _targets(stmt):
                attr = _self_attr(t, selfname)
                if attr is None or isinstance(stmt, ast.AugAssign) or stmt.value is None:
                    continue
                value = stmt.value
                if isinstance(value, ast.Tuple) and isinstance(t.ctx, ast.Store) and len(_targets(stmt)) > 1:
                    plan.risk(stmt, f"field {attr}", "assigned by unpacking: its value's type is not checked")
                    continue
                if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in unit_classes \
                        or isinstance(value, ast.Name) and value.id in params and _hint_names(params[value.id]) & unit_classes:
                    plan.block(stmt, f"field {attr}", "holds an instance of a class: a field cannot (docs/classes.md)")
                    continue
                if not _immutable_value(value, params):
                    mutable.add(attr)
                    if isinstance(value, ast.Name) and value.id in params:
                        plan.block(stmt, f"field {attr}", f"keeps the caller's `{value.id}` itself: the caller could change it later; store a copy (`list({value.id})`)")
    for name, fn in methods.items():
        if name not in selfnames:
            continue
        selfname = selfnames[name]
        aliases = {}
        for stmt in ast.walk(fn):
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                attr = _self_attr(stmt.value, selfname)
                if attr in mutable:
                    aliases[stmt.targets[0].id] = attr

        def field_of(node):
            attr = _self_attr(node, selfname)
            if attr in mutable:
                return attr
            if isinstance(node, ast.Name) and node.id in aliases:
                return aliases[node.id]
            return None

        for node in ast.walk(fn):
            if isinstance(node, ast.Return) and node.value is not None:
                for part in node.value.elts if isinstance(node.value, (ast.Tuple, ast.List)) else [node.value]:
                    if field_of(part):
                        plan.block(node, f"field {field_of(part)}", f"{name} returns it itself: the caller would share it with the instance in Python, hold a copy from a port")
                    elif isinstance(part, ast.Subscript) and field_of(part.value):
                        plan.risk(node, f"field {field_of(part.value)}", f"{name} returns an element of it: if its elements are mutable, a caller shares them in Python, not with a port")
            if isinstance(node, ast.Call):
                receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
                keeps_nothing = isinstance(node.func, ast.Name) and node.func.id in KEEPS_NOTHING
                for arg in [*node.args, *(k.value for k in node.keywords)]:
                    if field_of(arg) and not keeps_nothing and arg is not receiver:
                        plan.block(node, f"field {field_of(arg)}", f"{name} passes it to `{ast.unparse(node.func)}`, which may keep it")
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                for t in _targets(node):
                    if not isinstance(t, ast.Name) and _self_attr(t, selfname) is None and node.value is not None and field_of(node.value):
                        plan.block(node, f"field {field_of(node.value)}", f"{name} stores it in `{ast.unparse(t)}`: it would then be shared")


def _hint_names(hint: ast.expr | None) -> set[str]:
    return {n.id for n in ast.walk(hint) if isinstance(n, ast.Name)} if hint is not None else set()


MUTABLE_HINTS = {"list", "dict", "set", "List", "Dict", "Set", "bytearray", "deque", "defaultdict", "Counter"}


def _immutable_value(value: ast.expr, params: dict, operand: bool = False) -> bool:
    """Whether a value assigned to a field cannot be changed in place. Unknown means mutable,
    except a parameter used inside arithmetic (`a + b`), taken as a number or a string unless
    its hint says otherwise."""
    if isinstance(value, (ast.Constant, ast.JoinedStr, ast.Compare)):
        return True
    if isinstance(value, ast.Tuple):
        return all(_immutable_value(e, params) for e in value.elts)
    if isinstance(value, ast.BinOp):  # `self.items + [x]` is a new list: as mutable as any
        return _immutable_value(value.left, params, True) and _immutable_value(value.right, params, True)
    if isinstance(value, ast.UnaryOp):
        return _immutable_value(value.operand, params, True)
    if isinstance(value, ast.BoolOp):
        return all(_immutable_value(v, params, operand) for v in value.values)
    if isinstance(value, ast.IfExp):
        return _immutable_value(value.body, params, operand) and _immutable_value(value.orelse, params, operand)
    if isinstance(value, ast.Name):
        if value.id in params and params[value.id] is not None:
            return _hint_is_immutable(params[value.id]) or (operand and not (_hint_names(params[value.id]) & MUTABLE_HINTS))
        return operand
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
        return value.func.id in IMMUTABLE_CALLS
    return False
