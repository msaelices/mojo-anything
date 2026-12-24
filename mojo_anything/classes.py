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
# Built-ins that read a container without keeping a reference to it (not map, filter, zip,
# enumerate, reversed or iter: they return iterators that hold it).
KEEPS_NOTHING = {"len", "sum", "min", "max", "sorted", "list", "tuple", "set", "frozenset", "dict", "str", "repr", "any", "all",
                 "bool", "isinstance", "print"}
# Methods a container field may be the receiver of: none returns the container or a live view.
SAFE_METHODS = {"append", "extend", "insert", "pop", "remove", "clear", "index", "count", "sort", "reverse", "get", "setdefault",
                "update", "add", "discard", "copy", "popitem", "union", "intersection", "difference", "symmetric_difference",
                "issubset", "issuperset", "isdisjoint"}
# Methods that change their receiver: on another instance's container, the port changes a copy.
MUTATING = {"append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse", "setdefault", "update", "add", "discard",
            "popitem"}
# Methods of another object that copy the elements of a container passed to them.
COPYING_METHODS = {"extend", "update", "union", "intersection", "difference", "symmetric_difference", "issubset", "issuperset",
                   "isdisjoint", "intersection_update", "difference_update"}
# Calls that build a new container (a field built by one owns it).
FRESH_CALLS = {"list", "dict", "set", "sorted"}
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
    # Each field's kind: "scalar" (immutable values), "container" (a list, dict or set the class
    # built itself, whose elements record checks are immutable), "untyped" (a parameter kept as
    # given, which record checks holds an immutable value in every state).
    kinds: dict[str, str] = field(default_factory=dict)
    methods: list[str] = field(default_factory=list)
    blocks: list[tuple[int, str, str]] = field(default_factory=list)  # (line, what, why)
    risks: list[tuple[int, str, str]] = field(default_factory=list)

    def block(self, node: ast.AST | int, what: str, why: str) -> None:
        self.blocks.append((node if isinstance(node, int) else node.lineno, what, why))

    def risk(self, node: ast.AST, what: str, why: str) -> None:
        self.risks.append((node.lineno, what, why))


def _unquote(hint: ast.expr | None) -> ast.expr | None:
    """A string annotation (`x: "list"`) as the expression it holds."""
    if isinstance(hint, ast.Constant) and isinstance(hint.value, str):
        try:
            return ast.parse(hint.value, mode="eval").body
        except SyntaxError:
            return None
    return hint


def _hint_is_immutable(hint: ast.expr | None) -> bool:
    hint = _unquote(hint)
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


def plan_class(cls: ast.ClassDef, unit_classes: dict[str, ast.ClassDef], tree: ast.Module | None = None,
               module_values: dict[str, list[ast.expr]] | None = None, module_functions: dict[str, ast.FunctionDef] | None = None) -> ClassPlan:
    """`unit_classes`: every class the unit defines, by name (for subclasses and instance fields);
    `tree`, the unit's module (for changes to the class from elsewhere); `module_values` and
    `module_functions`, its module-level names (for module state a method reaches)."""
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
                elif name.startswith("__") and name.endswith("__"):
                    plan.block(stmt, f"class attribute {name}", "a special name set as a class attribute: not in this version")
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
    _field_kinds(plan, methods, selfnames, set(unit_classes))
    module_names = set(module_values or {}) | set(module_functions or {}) | set(unit_classes)
    if tree is not None:
        module_names |= {(a.asname or a.name).split(".")[0] for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    unit_methods = {m.name for c in unit_classes.values() for m in c.body if isinstance(m, ast.FunctionDef)}
    _positions(plan, methods, selfnames, module_names, unit_methods)
    _elements(plan, methods, selfnames)
    if tree is not None:
        _changed_from_outside(plan, cls, tree, module_names, unit_methods)
    # Private names as Python stores them (`self.__n` is `_Box__n`): the state's keys.
    mangled = {f: _mangle(f, cls.name) for f in plan.fields}
    plan.fields = [mangled[f] for f in plan.fields]
    plan.kinds = {mangled[f]: k for f, k in plan.kinds.items()}
    return plan


def _mangle(name: str, cls: str) -> str:
    if name.startswith("__") and not name.endswith("__") and cls.strip("_"):
        return f"_{cls.lstrip('_')}{name}"
    return name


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
        if isinstance(stmt, ast.AnnAssign) and stmt.value is None:
            continue  # `self.n: int` alone creates nothing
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
    if fn.args.vararg or fn.args.kwarg:
        plan.block(fn, "*args", f"{name} takes `*args` or `**kwargs`, which record refuses")
    for default in [*fn.args.defaults, *(d for d in fn.args.kw_defaults if d is not None)]:
        if not _literal_immutable(default):
            plan.block(default, "mutable default", f"{name}'s default `{ast.unparse(default)}` is built once and kept across calls: state the fields do not capture")
    for node in ast.walk(fn):
        if node is not fn and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            plan.block(node, f"nested {node.name}", f"{name} defines a function or class inside it: not in this version")
    params = _params(fn)
    for node in ast.walk(fn):
        for t in _targets(node) if isinstance(node, ast.stmt) else []:
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id in params and t.value.id != selfname \
                    and (params[t.value.id] is None or cls.name in _hint_names(params[t.value.id])):
                plan.block(node, f"attribute {t.attr}", f"`{ast.unparse(t)}` changes another instance (or may): a port gets a copy of it, so the change would not reach the caller")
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
            if call in MAGIC_CALLS and (on_self or call in {"setattr", "delattr", "super", "type", "getattr", "vars", "id"}):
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


def _field_values(fn: ast.FunctionDef, selfname: str):
    """Each assignment to a field in fn: (statement, field, value or None for an augmented one)."""
    for stmt in ast.walk(fn):
        targets = _targets(stmt)
        for t in targets:
            attr = _self_attr(t, selfname)
            if attr is None:
                continue
            if isinstance(stmt, ast.AugAssign):
                yield stmt, attr, None
            elif len(targets) > 1 or (isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], (ast.Tuple, ast.List))):
                yield stmt, attr, "unpacked"
            else:
                yield stmt, attr, stmt.value
    for node in ast.walk(fn):
        if isinstance(node, ast.NamedExpr) and _self_attr(node.target, selfname):
            yield node, node.target.attr, "unpacked"
        if isinstance(node, (ast.For, ast.comprehension, ast.With)):  # `for self.cur in rows`, `with ... as self.f`
            targets = [node.target] if not isinstance(node, ast.With) else [i.optional_vars for i in node.items if i.optional_vars is not None]
            for target in targets:
                for t in ast.walk(target):
                    if _self_attr(t, selfname):
                        yield node if not isinstance(node, ast.comprehension) else fn, t.attr, "unpacked"


def _fresh_container(value: ast.expr, selfname: str, containers: set[str]) -> bool:
    if isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
        return True
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in FRESH_CALLS:
        return True
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "copy" and not value.args:
        return True
    if isinstance(value, ast.IfExp):
        return _fresh_container(value.body, selfname, containers) and _fresh_container(value.orelse, selfname, containers)
    if isinstance(value, ast.BinOp):  # `self.items + [x]`: a new container
        sides = [value.left, value.right]
        return any(_fresh_container(v, selfname, containers) or _self_attr(v, selfname) in containers for v in sides)
    return False


def _field_kinds(plan: ClassPlan, methods: dict, selfnames: dict, unit_classes: set[str]) -> None:
    """Each field is a scalar, a container the class owns, or an untyped parameter; anything else
    (a value analyze cannot classify) blocks, since a caller might hold a reference into it."""
    seen: dict[str, set[str]] = {}
    assignments = [(name, stmt, attr, value) for name, fn in methods.items() if name in selfnames
                   for stmt, attr, value in _field_values(fn, selfnames[name])]
    # A field annotated with an immutable type (`self.text: str = ...`) holds such a value
    # whatever expression gives it: record checks that in every state.
    annotated = {n.target.attr for name, fn in methods.items() if name in selfnames for n in ast.walk(fn)
                 if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Attribute) and isinstance(n.target.value, ast.Name)
                 and n.target.value.id == selfnames[name] and _hint_is_immutable(n.annotation)}
    # Settle by passes: a container field may be built from another, and a scalar field from
    # arithmetic on scalar fields (`self.rear = (self.rear + 1) % self.n`). Scalars start as every
    # field and only shrink, so the passes end.
    scalars = {attr for _, _, attr, _ in assignments}
    for _ in range(len(assignments) + 2):
        containers = {f for f, k in seen.items() if "container" in k}
        seen = {}
        for name, stmt, attr, value in assignments:
            selfname, params = selfnames[name], _params(methods[name])
            if value is None:
                continue
            rebound = {n.id for n in ast.walk(methods[name]) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            if value == "unpacked":
                kind = "unknown"
            elif isinstance(value, ast.Name) and value.id in params and value.id in rebound:
                kind = "unknown"  # a parameter given another value in the body: its hint no longer says what it holds
            elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in unit_classes \
                    or isinstance(value, ast.Name) and value.id in params and _hint_names(params[value.id]) & unit_classes:
                kind = "instance"
            elif _fresh_container(value, selfname, containers):
                kind = "container"
            elif _immutable_value(value, params, selfname=selfname, scalars=scalars):
                kind = "scalar"
            elif isinstance(value, ast.Name) and value.id in params and (params[value.id] is None or _hint_names(params[value.id]) <= {"Any"}):
                kind = "untyped"
            elif isinstance(value, ast.Name) and value.id in params and _hint_names(params[value.id]) & MUTABLE_HINTS:
                kind = "caller"
            elif attr in annotated:  # an expression analyze cannot judge, on a field annotated immutable
                kind = "scalar"
            else:
                kind = "unknown"
            seen.setdefault(attr, set()).add(kind)
        settled = {f for f, k in seen.items() if k == {"scalar"}}
        if settled == scalars and _ > 0:
            break
        scalars = settled
    for name, stmt, attr, value in assignments:
        kinds = seen.get(attr, set())
        if value is None or not kinds:
            continue
        what = f"field {attr}"
        if "instance" in kinds:
            plan.block(stmt, what, "holds an instance of a class: a field cannot (docs/classes.md)")
        elif "caller" in kinds and isinstance(value, ast.Name):
            plan.block(stmt, what, f"keeps the caller's `{value.id}` itself: the caller could change it later; store a copy (`list({value.id})`)")
        elif value == "unpacked":
            plan.block(stmt, what, "assigned by unpacking or `:=`: assign each field on its own, so its value can be judged")
        elif "unknown" in kinds and isinstance(value, ast.Name) and value.id in _params(methods[name]) and any(
                isinstance(n, ast.Name) and n.id == value.id and isinstance(n.ctx, ast.Store) for n in ast.walk(methods[name])):
            plan.block(stmt, what, f"`{value.id}` is given another value in {name} before it becomes the field, so its hint no longer says "
                                   f"what it holds: assign the field itself (`self.{attr} = []`)")
        elif "unknown" in kinds and isinstance(value, ast.expr) and not (_fresh_container(value, selfnames[name], set()) or _immutable_value(value, _params(methods[name]), selfname=selfnames[name], scalars=scalars)):
            plan.block(stmt, what, f"`{ast.unparse(value)}` may be shared with a caller or another object: build the field here (a literal, `list(...)`), or annotate an immutable type")
        elif "container" in kinds and kinds - {"container"}:
            plan.block(stmt, what, "holds a container the class builds and, elsewhere, another value: a field has one kind")
    for f in plan.fields:
        kinds = seen.get(f, {"scalar"})
        plan.kinds[f] = "container" if "container" in kinds else "untyped" if "untyped" in kinds else "scalar"
        if plan.kinds[f] == "untyped":
            plan.risks.append((plan.line, f"untyped field {f}", f"kept as the caller passed it: record checks that it holds an immutable value in every state (annotate it to say so)"))
    # A container field handed to a new instance of a class of the unit: the two would share it.
    for name, fn in methods.items():
        selfname = selfnames.get(name)
        for call in ast.walk(fn):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in unit_classes):
                continue
            for arg in [*call.args, *(k.value for k in call.keywords)]:
                for n in _handed(arg):
                    if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == selfname \
                            and plan.kinds.get(n.attr) == "container":
                        plan.block(call, f"field {n.attr}", f"`{ast.unparse(call)}` hands the field's container to a new instance: the two would share it, "
                                                            "and a port gives each its own copy")


def _handed(arg: ast.expr) -> list[ast.expr]:
    """What an argument hands over as is: itself, or the items of a literal holding it (not what a
    comprehension or a call only reads)."""
    if isinstance(arg, (ast.Tuple, ast.List, ast.Set)):
        return [n for e in arg.elts for n in _handed(e)]
    if isinstance(arg, ast.Dict):
        return [n for e in [*arg.keys, *arg.values] if e is not None for n in _handed(e)]
    if isinstance(arg, ast.Starred):
        return _handed(arg.value)
    return [arg]


def _parents(fn: ast.AST) -> dict[int, ast.AST]:
    return {id(child): parent for parent in ast.walk(fn) for child in ast.iter_child_nodes(parent)}


# Built-ins that consume a generator expression at once (so it cannot outlive the call).
CONSUMERS = {"sum", "any", "all", "min", "max", "sorted", "list", "tuple", "set", "frozenset", "dict"}
# Built-ins that wrap an iterable lazily: safe only where they are consumed at once.
LAZY_WRAPPERS = {"enumerate", "zip", "reversed"}


@dataclass
class _Context:
    parents: dict[int, ast.AST]
    shadowed: set[str]  # names that do not mean the built-in here (module names, params, locals)
    unit_methods: set[str]  # method names defined by classes of the unit


def _builtin(func: ast.expr, names: set[str], ctx: _Context) -> str | None:
    return func.id if isinstance(func, ast.Name) and func.id in names and func.id not in ctx.shadowed else None


def _consumed(node: ast.AST, ctx: _Context) -> bool:
    """Whether an iterable expression is used up where it stands: a loop's or an eager
    comprehension's iterable, or the first argument of a built-in that keeps nothing."""
    parent = ctx.parents.get(id(node))
    grand = ctx.parents.get(id(parent)) if parent is not None else None
    if isinstance(parent, ast.For) and parent.iter is node:
        return True
    if isinstance(parent, ast.comprehension) and parent.iter is node:
        return not isinstance(grand, ast.GeneratorExp) or _consumed(grand, ctx)
    if isinstance(parent, ast.Call) and parent.args[:1] == [node]:
        if _builtin(parent.func, CONSUMERS | KEEPS_NOTHING, ctx):
            return True
        if isinstance(parent.func, ast.Attribute) and parent.func.attr == "join" and isinstance(parent.func.value, ast.Constant):
            return True
    return False


def _truth_test(node: ast.AST, ctx: _Context) -> bool:
    parent = ctx.parents.get(id(node))
    if isinstance(parent, (ast.If, ast.While, ast.IfExp, ast.Assert)) and parent.test is node:
        return True
    if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not):
        return True
    if isinstance(parent, ast.BoolOp):  # `self.items or []` returns the field: only as a test
        return _truth_test(parent, ctx)
    return False


def _container_use_ok(node: ast.expr, ctx: _Context) -> bool:
    """Whether a container field (or an alias of it) is used where it cannot be shared."""
    parent = ctx.parents.get(id(node))
    grand = ctx.parents.get(id(parent)) if parent is not None else None
    if isinstance(parent, ast.Attribute) and parent.value is node:
        if not (isinstance(grand, ast.Call) and grand.func is parent):
            return False
        if parent.attr in SAFE_METHODS:
            return True
        return parent.attr in ("keys", "values", "items") and _consumed(grand, ctx)  # a live view, used up at once
    if isinstance(parent, ast.Subscript) and parent.value is node:
        return True  # an element: record checks the elements are immutable
    if isinstance(parent, ast.Call) and node in parent.args:
        name = _builtin(parent.func, KEEPS_NOTHING, ctx)
        if name and parent.args[0] is node and (name not in ("min", "max") or len(parent.args) == 1):
            return True  # `max(a, b)` or `sum([], start)` could return the container itself
        if _builtin(parent.func, LAZY_WRAPPERS, ctx):
            return _consumed(parent, ctx)
        func = parent.func
        if isinstance(func, ast.Attribute) and func.attr == "join" and isinstance(func.value, ast.Constant):
            return True
        return isinstance(func, ast.Attribute) and func.attr in COPYING_METHODS and func.attr not in ctx.unit_methods
    if isinstance(parent, (ast.For, ast.comprehension)) and parent.iter is node:
        return _consumed(node, ctx)
    if isinstance(parent, (ast.Compare, ast.FormattedValue)):
        return True
    return _truth_test(node, ctx)


def _mutable_element(value: ast.expr, params: dict) -> bool:
    """A value stored into a container field that is known to be mutable: a display, or a
    parameter hinted with a mutable type (an untyped one is checked by record)."""
    if isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
        return True
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in FRESH_CALLS:
        return True
    return isinstance(value, ast.Name) and value.id in params and bool(_hint_names(params[value.id]) & MUTABLE_HINTS)


def _list_fields(methods: dict, selfnames: dict, containers: set[str]) -> set[str]:
    """The container fields that are lists: every value the class gives them is a list display, a
    list comprehension or a `list(...)` (`sorted(...)`) call."""
    values: dict[str, list] = {}
    for name, fn in methods.items():
        if name in selfnames:
            for _, attr, value in _field_values(fn, selfnames[name]):
                if attr in containers:
                    values.setdefault(attr, []).append(value)
    return {attr for attr, vs in values.items() if all(
        isinstance(v, (ast.List, ast.ListComp)) or (isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in ("list", "sorted"))
        for v in vs)}


def _fresh_row(value: ast.expr, params: dict, level: int = 2) -> bool:
    """A row the class builds itself for a list-of-lists field: a list display or comprehension
    whose elements are not plainly mutable (or are such rows themselves, down to the third level
    of lists, counting the field: where a port's `List[List[List[T]]]` stops), or `list(...)`.
    Whether a row ends up twice, or shared with another field, an argument or a result, record
    checks in every state (#94), as it does for `[0] * n`."""
    def part(e: ast.expr) -> bool:
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Mult) and any(isinstance(side, (ast.List, ast.ListComp)) for side in (e.left, e.right)):
            # `[x] * n`: a list at the next level
            return level < 3 and all(_fresh_row(side, params, level + 1) for side in (e.left, e.right) if isinstance(side, (ast.List, ast.ListComp)))
        return not _mutable_element(e, params) or (level < 3 and _fresh_row(e, params, level + 1))

    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Mult):
        return all(_fresh_row(side, params, level) for side in (value.left, value.right) if isinstance(side, (ast.List, ast.ListComp)))
    if isinstance(value, ast.List):
        return all(part(e) for e in value.elts)
    if isinstance(value, ast.ListComp):
        return part(value.elt)
    # `list(...)`: a copy, flat at the last level (record checks what it holds, at most three levels).
    return isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in ("list", "sorted")


def _elements(plan: ClassPlan, methods: dict, selfnames: dict) -> None:
    """A container field holds immutable elements (record checks every recorded state); what is
    plainly a mutable element is refused here, except a row the class builds itself in a list
    field (a list of lists, which record checks row by row)."""
    containers = {f for f, k in plan.kinds.items() if k == "container"}
    lists = _list_fields(methods, selfnames, containers)
    for name, fn in methods.items():
        if name not in selfnames:
            continue
        selfname, params = selfnames[name], _params(fn)

        def refused(value: ast.expr, attr: str) -> bool:
            return _mutable_element(value, params) and not (attr in lists and _fresh_row(value, params))

        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and _self_attr(node.func.value, selfname) in containers \
                    and node.func.attr in {"append", "insert", "add", "setdefault", "extend", "update"}:
                stored = node.args[1:] if node.func.attr in ("insert", "setdefault") else node.args
                if node.func.attr in ("extend", "update"):
                    stored = [e for a in stored if isinstance(a, (ast.List, ast.Tuple, ast.Set)) for e in a.elts]
                for value in stored:
                    if refused(value, node.func.value.attr):
                        plan.block(node, f"field {node.func.value.attr}", f"{name} stores a mutable element (`{ast.unparse(value)}`) in it: a caller could share it; elements must be immutable")
            for t in _targets(node) if isinstance(node, ast.stmt) else []:
                if isinstance(t, ast.Subscript) and _self_attr(t.value, selfname) in containers and getattr(node, "value", None) is not None \
                        and refused(node.value, t.value.attr):
                    plan.block(node, f"field {t.value.attr}", f"{name} stores a mutable element (`{ast.unparse(node.value)}`) in it: elements must be immutable")
        for stmt, attr, value in _field_values(fn, selfname):
            if attr in containers and isinstance(value, (ast.List, ast.Set, ast.Tuple, ast.Dict)):
                for e in (value.values if isinstance(value, ast.Dict) else value.elts):
                    if e is not None and _mutable_element(e, params) and not (isinstance(value, ast.List) and attr in lists and _fresh_row(e, params)):
                        plan.block(stmt, f"field {attr}", f"built with a mutable element (`{ast.unparse(e)}`): elements must be immutable")


def _local_names(fn: ast.FunctionDef) -> set[str]:
    return set(_params(fn)) | {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def _positions(plan: ClassPlan, methods: dict, selfnames: dict, module_names: set[str], unit_methods: set[str]) -> None:
    """A container field may appear only where it cannot be shared, and `self` only as an
    attribute's receiver, a method's whole result (`return self`) or `isinstance`'s argument."""
    containers = {f for f, k in plan.kinds.items() if k == "container"}
    own_calls: list[tuple[str, int, str]] = []  # (callee, argument index, caller): a container passed to a method of self
    for name, fn in methods.items():
        if name not in selfnames:
            continue
        selfname, parents = selfnames[name], _parents(fn)
        ctx = _Context(parents, module_names | _local_names(fn), unit_methods)
        for node in ast.walk(fn):
            parent = parents.get(id(node))
            if isinstance(node, ast.Name) and node.id == selfname and isinstance(node.ctx, ast.Load):
                ok = isinstance(parent, ast.Attribute) and parent.value is node \
                    or isinstance(parent, ast.Return) and name != "__init__" \
                    or isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id == "isinstance" and parent.args[:1] == [node] \
                    or isinstance(parent, ast.Compare) and not any(isinstance(op, (ast.Is, ast.IsNot)) for op in parent.ops)
                if not ok and name != "__init__":
                    plan.block(node, f"{selfname} passed on", f"{name} uses `{selfname}` in `{ast.unparse(parent)}`: an instance is only a receiver or a whole result (docs/classes.md)")
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and node.attr in containers \
                    and not (isinstance(node.value, ast.Name) and node.value.id == selfname) \
                    and (isinstance(parent, ast.Attribute) and parent.attr in MUTATING
                         or isinstance(parent, ast.Subscript) and isinstance(parent.ctx, (ast.Store, ast.Del))):
                plan.block(node, f"field {node.attr}", f"{name} changes another instance's field in `{ast.unparse(parent)}`: a port gets a copy of that instance")
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and node.attr in containers:  # this or another instance's
                if isinstance(parent, ast.Call) and node in parent.args and isinstance(parent.func, ast.Attribute) \
                        and _self_attr(parent.func, selfname) is not None and parent.func.attr in methods:
                    own_calls.append((parent.func.attr, parent.args.index(node), name))
                elif not _container_use_ok(node, ctx):
                    plan.block(node, f"field {node.attr}", f"{name} uses it in `{ast.unparse(parent)}`, where it could be shared: only as the receiver of a method that keeps it, an index's base, an argument of a built-in that keeps nothing, a loop's iterable or in a comparison")
    checked = set()
    while own_calls:
        callee, index, caller = own_calls.pop()
        if (callee, index) in checked or callee not in selfnames:
            continue
        checked.add((callee, index))
        fn = methods[callee]
        args = (fn.args.posonlyargs + fn.args.args)[1:]
        if index >= len(args):
            plan.block(fn, f"{callee}", f"{caller} passes a container field to it where no parameter takes it")
            continue
        param, parents = args[index].arg, _parents(fn)
        ctx = _Context(parents, module_names | _local_names(fn), unit_methods)
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and node.id == param and isinstance(node.ctx, ast.Load):
                parent = parents.get(id(node))
                if isinstance(parent, ast.Call) and node in parent.args and isinstance(parent.func, ast.Attribute) \
                        and _self_attr(parent.func, selfnames[callee]) is not None and parent.func.attr in methods:
                    own_calls.append((parent.func.attr, parent.args.index(node), callee))
                elif not _container_use_ok(node, ctx):
                    plan.block(node, f"parameter {param}", f"{callee} gets a container field from {caller} and uses it in `{ast.unparse(parent)}`, where it could be shared")


def _changed_from_outside(plan: ClassPlan, cls: ast.ClassDef, tree: ast.Module, module_names: set[str], unit_methods: set[str]) -> None:
    """Class attributes are never assigned or deleted, by the class's name or any alias of it; the
    class machinery is not used anywhere in the unit; and code of the unit that may hold an
    instance (a parameter hinted with the class or not hinted, a name bound to `Box(...)`) neither
    adds an attribute nor uses a container field where it could be shared."""
    aliases = {cls.name} | {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Name)
                            and n.value.id == cls.name for t in n.targets if isinstance(t, ast.Name)}
    containers = {f for f, k in plan.kinds.items() if k == "container"}
    containers |= {_mangle(f, cls.name) for f in containers}
    fields = set(plan.fields) | {_mangle(f, cls.name) for f in plan.fields}
    for node in ast.walk(tree):
        for t in _targets(node) if isinstance(node, ast.stmt) else []:
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id in aliases:
                plan.block(node, f"class attribute {t.attr}", f"`{ast.unparse(t)}` is assigned: a class attribute is a constant")
        if isinstance(node, ast.Delete):
            for t in node.targets:
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id in aliases:
                    plan.block(node, f"class attribute {t.attr}", "deleted: a class attribute is a constant")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"setattr", "delattr", "vars"} \
                and node.func.id not in module_names:
            plan.block(node, f"{node.func.id}()", "the unit changes or reads attributes by name: a ported instance has fixed fields")
        if isinstance(node, ast.Attribute) and node.attr == "__dict__":
            plan.block(node, "__dict__", "the unit reaches an object's __dict__: a ported instance has none")
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.Lambda)) or fn in cls.body:
            continue
        params = _params(fn) if isinstance(fn, ast.FunctionDef) else {a.arg: None for a in fn.args.args}
        # Known to hold one (hinted with the class, or bound to `Box(...)`), or maybe (not hinted).
        known = {p for p, hint in params.items() if cls.name in _hint_names(hint)}
        known |= {t.id for n in ast.walk(fn) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
                  and isinstance(n.value.func, ast.Name) and n.value.func.id in aliases for t in n.targets if isinstance(t, ast.Name)}
        instances = known | {p for p, hint in params.items() if hint is None}
        parents = _parents(fn)
        ctx = _Context(parents, module_names | (_local_names(fn) if isinstance(fn, ast.FunctionDef) else set(params)), unit_methods)
        for node in ast.walk(fn):
            for t in _targets(node) if isinstance(node, ast.stmt) else []:
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id in known and t.attr not in fields:
                    plan.block(node, f"attribute {t.attr}", f"`{ast.unparse(t)}` is assigned outside the class: a struct's fields are fixed")
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and isinstance(node.value, ast.Name) \
                    and node.value.id in instances and node.attr in containers and not _container_use_ok(node, ctx):
                plan.block(node, f"field {node.attr}", f"{getattr(fn, 'name', 'a lambda')} uses an instance's field in `{ast.unparse(parents.get(id(node)))}`, where it could be shared")


def _hint_names(hint: ast.expr | None) -> set[str]:
    hint = _unquote(hint)
    return {n.id for n in ast.walk(hint) if isinstance(n, ast.Name)} if hint is not None else set()


MUTABLE_HINTS = {"list", "dict", "set", "List", "Dict", "Set", "bytearray", "deque", "defaultdict", "Counter"}


def _immutable_value(value: ast.expr, params: dict, operand: bool = False, selfname: str | None = None, scalars=frozenset()) -> bool:
    """Whether a value assigned to a field cannot be changed in place. Unknown means mutable,
    except a parameter used inside arithmetic (`a + b`), taken as a number or a string unless
    its hint says otherwise. `scalars`: the fields of `selfname` known to hold immutable values
    (`self.rear + 1`)."""
    rec = lambda v, op=operand: _immutable_value(v, params, op, selfname, scalars)  # noqa: E731
    if isinstance(value, (ast.Constant, ast.JoinedStr, ast.Compare)):
        return True
    if isinstance(value, ast.Tuple):
        return all(rec(e, False) for e in value.elts)
    if isinstance(value, ast.BinOp):  # `self.items + [x]` is a new list: as mutable as any
        return rec(value.left, True) and rec(value.right, True)
    if isinstance(value, ast.UnaryOp):
        return rec(value.operand, True)
    if isinstance(value, ast.BoolOp):
        return all(rec(v) for v in value.values)
    if isinstance(value, ast.IfExp):
        return rec(value.body) and rec(value.orelse)
    if isinstance(value, ast.Name):
        if value.id in params and params[value.id] is not None:
            return _hint_is_immutable(params[value.id]) or (operand and not (_hint_names(params[value.id]) & MUTABLE_HINTS))
        return operand
    if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name) and value.value.id == selfname:
        return value.attr in scalars
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
        return value.func.id in IMMUTABLE_CALLS
    return False
