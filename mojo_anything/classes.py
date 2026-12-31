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

from mojo_anything import graphs, hierarchies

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
    base: str | None = None  # the class of the unit it derives from (docs/hierarchies.md)
    hierarchy: list[str] = field(default_factory=list)  # its hierarchy, root first; [] for a class on its own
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
               module_values: dict[str, list[ast.expr]] | None = None, module_functions: dict[str, ast.FunctionDef] | None = None,
               *, whole: bool = True, siblings: dict | None = None) -> ClassPlan:
    """`unit_classes`: every class the unit defines, by name (for subclasses and instance fields);
    `tree`, the unit's module (for changes to the class from elsewhere); `module_values` and
    `module_functions`, its module-level names (for module state a method reaches). `whole`:
    refuse a class of a hierarchy for its other classes' reasons too (off when judging those);
    `siblings` keeps those classes' own plans across calls, so a hierarchy is judged once per class."""
    plan = ClassPlan(cls.name, cls.lineno)
    group = hierarchies.members(cls.name, unit_classes) if cls.name in unit_classes else []
    original = cls
    if group:
        # A class of a hierarchy (docs/hierarchies.md): judged with what it inherits, and refused
        # whole, so one class's reason refuses every class of it.
        plan.base = hierarchies.parent(cls, unit_classes)
        plan.hierarchy = group
        plan.blocks += hierarchies.structure(group, unit_classes, tree)[cls.name]
        for other in group if whole else []:
            if other == cls.name:
                continue
            theirs = siblings.get(other) if siblings is not None else None
            if theirs is None:
                theirs = plan_class(unit_classes[other], unit_classes, tree, module_values, module_functions, whole=False)
                if siblings is not None:
                    siblings[other] = theirs
            first = next(((line, what) for line, what, _ in theirs.blocks if what not in ("hierarchy", "fields holding instances")), None)
            if first is not None:
                plan.block(cls, "hierarchy", f"refused with its hierarchy: {other} is refused at line {first[0]} ({first[1]})")
        cls, flat_blocks = hierarchies.flatten(cls.name, unit_classes)
        plan.blocks += flat_blocks
    else:
        bases = [b for b in cls.bases if not (isinstance(b, ast.Name) and b.id == "object")]
        if bases:
            plan.block(cls, "inheritance", f"class {cls.name}({', '.join(ast.unparse(b) for b in bases)}): a base from outside the unit, "
                                           "which a struct cannot have (docs/hierarchies.md covers bases of the unit)")
    for deco in cls.decorator_list:
        plan.block(deco, "class decorator", f"@{ast.unparse(deco)}: not in this version (docs/classes.md)")
    for kw in cls.keywords:
        if not (group and hierarchies.is_abcmeta(kw, unit_classes)):  # an abstract root (docs/hierarchies.md)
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
    copies = getattr(cls, "copies", set())  # `super()` targets bridge names and generates
    plan.methods = [m for m in methods if m not in copies]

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
    if group:
        plan.blocks += hierarchies.unassigned_reads(cls, plan.fields)
    graph = graphs.graph_classes(unit_classes) if original.name in unit_classes else set()
    if original.name in graph:  # fields holding instances (docs/hierarchies.md, part 2)
        if tree is not None:
            # Once per tree and graph: every class of the unit asks.
            memo = tree.__dict__.setdefault("_mojo_anything_graph_rules", {})
            cached = memo.get(frozenset(graph))
            if cached is None:
                cached = memo[frozenset(graph)] = graphs.rules(graph, unit_classes, tree)
            plan.blocks += cached.get(original.name, [])
    selfnames = {name: (fn.args.posonlyargs + fn.args.args)[0].arg for name, fn in methods.items() if fn.args.posonlyargs or fn.args.args}
    for name, fn in methods.items():
        if name in selfnames:
            _method_rules(plan, cls, name, fn, selfnames[name], methods)
    _field_kinds(plan, methods, selfnames, set(unit_classes), graph)
    module_names = set(module_values or {}) | set(module_functions or {}) | set(unit_classes)
    if tree is not None:
        module_names |= {(a.asname or a.name).split(".")[0] for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    unit_methods = {m.name for c in unit_classes.values() for m in c.body if isinstance(m, ast.FunctionDef)}
    _positions(plan, methods, selfnames, module_names, unit_methods, graph_node=original.name in graph)
    _elements(plan, methods, selfnames, _module_mutables(tree, module_values), _module_nested(tree))
    # A port's type stops at List[List[List[T]]]: deeper, a field (annotated in a method or the
    # class body) or a method's parameter (the value it brings may become a field) cannot be one.
    deep = "a port's type stops at three (List[List[List[T]]])"
    for stmt in cls.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and _list_depth(stmt.annotation) > 3:
            plan.block(stmt, f"field {stmt.target.id}", f"annotated with {_list_depth(stmt.annotation)} levels of lists: {deep}")
    shallow = _shallow_fields(cls, methods, selfnames)
    for name, fn in methods.items():
        a = fn.args
        stored = _stored_names(fn, selfnames.get(name), plan.kinds, shallow)
        for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
            if arg.annotation is not None and _list_depth(arg.annotation) > 3 and arg.arg in stored:
                plan.block(arg, f"parameter {arg.arg}", f"{name} keeps {_list_depth(arg.annotation)} levels of lists in a field: {deep}")
        for node in ast.walk(fn):
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Attribute) and _list_depth(node.annotation) > 3:
                plan.block(node, f"field {node.target.attr}", f"annotated with {_list_depth(node.annotation)} levels of lists: {deep}")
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


def _none_only(assignments: list, attr: str, methods: dict, unit_classes: set[str]) -> bool:
    """Every value of the field is an instance of a class of the unit (built here or a parameter
    hinted with one) or the constant None."""
    def instance_or_none(name, v):
        if isinstance(v, ast.Constant):
            return v.value is None
        return bool(graphs.instance_value(v, _params(methods[name]), unit_classes))
    return all(instance_or_none(name, v) for name, _, a, v in assignments if a == attr)


def _field_kinds(plan: ClassPlan, methods: dict, selfnames: dict, unit_classes: set[str], graph: set[str] = frozenset()) -> None:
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
            elif graphs.instance_value(value, params, unit_classes):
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
        if "instance" in kinds and kinds - {"instance"} and not (kinds == {"instance", "scalar"} and _none_only(assignments, attr, methods, unit_classes)):
            plan.block(stmt, what, "holds an instance of a class and, elsewhere, another value than None: a field has one kind")
        elif "instance" in kinds and plan.name not in graph:
            plan.block(stmt, what, "holds an instance of a class: a field cannot (docs/classes.md)")  # graphs found no such field
        elif "instance" in kinds:
            pass  # a node of the arena (docs/hierarchies.md, part 2): graphs.rules judges the class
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
        plan.kinds[f] = "instance" if "instance" in kinds else "container" if "container" in kinds else "untyped" if "untyped" in kinds else "scalar"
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


def _mutable_element(value: ast.expr, params: dict, shared: frozenset = frozenset()) -> bool:
    """A value stored into a container field that is known to be mutable: a display, a fresh
    container (`list(...)`), or a shared one (`_shared_value`); an `if` expression either of
    whose branches is one, or a tuple holding one."""
    if isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
        return True
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in FRESH_CALLS:
        return True
    if isinstance(value, ast.IfExp):  # either branch may be what is stored
        return _mutable_element(value.body, params, shared) or _mutable_element(value.orelse, params, shared)
    if isinstance(value, ast.Tuple):  # a tuple holding a mutable value is not immutable
        return any(_mutable_element(e, params, shared) for e in value.elts)
    return _shared_value(value, params, shared)


def _shared_value(value: ast.expr, params: dict, shared: frozenset = frozenset()) -> bool:
    """A mutable value someone else holds too: a parameter hinted with a mutable type (an untyped
    one is checked by record), a name in `shared` (a module-level mutable value, or a local bound
    to one), a row of a parameter hinted as a list of lists, or a row of a module-level display
    (`shared` names `TABLE[]` when every element of it is a container, `TABLE[?]` when some are,
    and `TABLE[0]`, `CONFIG['rows']` for each that is); an `if` expression or a tuple holding one."""
    if isinstance(value, ast.Name):
        if value.id in params:
            return bool(_hint_names(params[value.id]) & MUTABLE_HINTS)
        return value.id in shared
    if isinstance(value, ast.IfExp):
        return _shared_value(value.body, params, shared) or _shared_value(value.orelse, params, shared)
    if isinstance(value, ast.Tuple):
        return any(_shared_value(e, params, shared) for e in value.elts)
    if isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name) and not isinstance(value.slice, ast.Slice):
        name = value.value.id
        if name in params:
            return params[name] is not None and _list_depth(_unquote(params[name]) or params[name]) >= 2
        if f"{name}[]" in shared:
            return True
        key = value.slice
        if isinstance(key, ast.UnaryOp) and isinstance(key.op, ast.USub) and isinstance(key.operand, ast.Constant):
            key = ast.Constant(-key.operand.value)  # `LIST[-1]`
        if isinstance(key, ast.Constant):
            if isinstance(key.value, int) and key.value < 0:  # a negative index names the row from the end
                return f"{name}[?]" in shared
            return f"{name}[{key.value!r}]" in shared
        return f"{name}[?]" in shared
    return False


def _module_mutables(tree: ast.Module | None, module_values: dict | None) -> set[str]:
    """Module-level names that hold a mutable value: given a display, a comprehension or
    `list(...)` (each name of `A, B = [1], [2]` its own), or annotated with a mutable type
    (`M: list[int] = make()`). A name given one anywhere counts, even if rebound later."""
    if tree is None:
        return {name for name, values in (module_values or {}).items() if any(_fresh_container(v, "", set()) for v in values)}
    out: set[str] = set()

    def bind(target, value) -> None:
        if isinstance(target, ast.Name):
            if value is not None and _fresh_container(value, "", set()):
                out.add(target.id)
        elif isinstance(target, ast.Starred) and isinstance(target.value, ast.Name):
            out.add(target.value.id)  # `A, *R = ...`: R is always a new list
        elif isinstance(target, (ast.Tuple, ast.List)):
            pairs = isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts)
            for i, t in enumerate(target.elts):
                bind(t, value.elts[i] if pairs else None)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if node not in _module_statements(tree):
            continue
        if isinstance(node, ast.Assign):
            for t in node.targets:
                bind(t, node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if _hint_names(node.annotation) & MUTABLE_HINTS:
                out.add(node.target.id)
            bind(node.target, node.value)
    return out


SCALAR_CALLS = {"len", "range", "sum", "abs", "int", "float", "bool", "str", "hash", "ord", "chr", "round"}


def _value_names(e: ast.AST) -> set[str]:
    """Names whose value may be part of `e`: not those only measured or counted (`len(cube)`)."""
    if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in SCALAR_CALLS:
        return set()
    if isinstance(e, ast.Name):
        return {e.id}
    if isinstance(e, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):  # what it keeps is its element;
        return _value_names(e.elt)  # the loop variables reach their iterables as flows
    if isinstance(e, ast.DictComp):
        return _value_names(e.key) | _value_names(e.value)
    return {n for child in ast.iter_child_nodes(e) for n in _value_names(child)}


def _shallow_fields(cls: ast.ClassDef, methods: dict, selfnames: dict) -> set[str]:
    """Fields annotated with a subscripted list type three levels deep or less: what they hold is
    typed, so a deep parameter they are filled from is not kept whole (diff checks the rest)."""
    out: set[str] = set()

    def note(name: str, annotation: ast.expr) -> None:
        a = _unquote(annotation) if isinstance(annotation, ast.Constant) else annotation
        if isinstance(a, ast.Subscript) and 0 < _list_depth(a) <= 3:
            out.add(name)

    for stmt in cls.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            note(stmt.target.id, stmt.annotation)
    for name, fn in methods.items():
        for node in ast.walk(fn):
            if isinstance(node, ast.AnnAssign) and name in selfnames:
                attr = _self_attr(node.target, selfnames[name])
                if attr is not None:
                    note(attr, node.annotation)
    return out


def _stored_names(fn: ast.FunctionDef, selfname: str | None, kinds: dict | None = None, shallow: set[str] = frozenset()) -> set[str]:
    """Names whose value `fn` may keep in a container field: read in a field's value
    (`self.c = list(c)`), in what a field's `append`/`insert`/`extend`/`add` takes, or in an
    element assigned into a field; a scalar field (`self.n = len(c)`) keeps none. A name counts
    too when its value flows into one of those: a loop or comprehension variable over it, or a
    local assigned from it (`for plane in cube: self.c.append(plane)` keeps `cube`)."""
    if selfname is None:
        return set()
    kinds = kinds or {}
    deep = lambda attr: attr is not None and kinds.get(attr) != "scalar" and attr not in shallow  # noqa: E731
    values = [value for _, attr, value in _field_values(fn, selfname) if isinstance(value, ast.expr) and deep(attr)]
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and deep(_self_attr(node.func.value, selfname)) \
                and node.func.attr in {"append", "insert", "extend", "add", "update", "setdefault"}:
            values.extend(node.args)
        for t in _targets(node) if isinstance(node, ast.stmt) else []:
            if isinstance(t, ast.Subscript) and deep(_self_attr(t.value, selfname)) and getattr(node, "value", None) is not None:
                values.append(node.value)
    names = _value_names
    stored = {n for v in values for n in names(v)}
    # Where a name's value goes: target <- source, for loops, comprehensions and plain assignments.
    flows: list[tuple[set[str], set[str]]] = []
    for node in ast.walk(fn):
        if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            flows.append((names(node.target), names(node.iter)))
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and getattr(node, "value", None) is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            flows.append(({n.id for t in targets if not isinstance(t, (ast.Attribute, ast.Subscript)) for n in ast.walk(t) if isinstance(n, ast.Name)}, names(node.value)))
    changed = True
    while changed:  # a source counts once any target it flows into does
        changed = False
        for targets, sources in flows:
            if targets & stored and not sources <= stored:
                stored |= sources
                changed = True
    return stored


def _module_nested(tree: ast.Module | None) -> set[str]:
    """Rows a module-level display keeps, as `_shared_value` names them: `TABLE[]` when every
    element is a container (a list of lists), `TABLE[?]` when some are, and the key of each that
    is (`TABLE[0]`, `CONFIG['rows']`), so `CONFIG['name']` is not taken for a row."""
    if tree is None:
        return set()
    containers = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)
    out: set[str] = set()
    for node in _module_statements(tree):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        value = getattr(node, "value", None)
        if value is None or not names:
            continue
        if isinstance(value, (ast.List, ast.Tuple)):
            keyed = list(enumerate(value.elts))
        elif isinstance(value, ast.Dict):
            keyed = [(k.value if isinstance(k, ast.Constant) else None, v) for k, v in zip(value.keys, value.values)]
        elif isinstance(value, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            keyed = [(None, value.value if isinstance(value, ast.DictComp) else value.elt)] * 2
        else:
            continue
        rows = [k for k, e in keyed if isinstance(e, containers)]
        if not rows:
            continue
        for name in names:
            out.add(f"{name}[]" if len(rows) == len(keyed) else f"{name}[?]")
            out |= {f"{name}[{k!r}]" for k in rows if k is not None}
            if any(k is None for k in rows):  # a key analyze cannot read: any constant one may be a row
                out.add(f"{name}[?]")
    return out


def _module_statements(tree: ast.Module) -> set:
    """The statements at module level (inside `if` and `try` blocks too, not in functions or classes)."""
    cached = getattr(tree, "_mojo_anything_top", None)
    if cached is None:
        cached, todo = set(), list(tree.body)
        while todo:
            n = todo.pop()
            cached.add(n)
            if isinstance(n, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                todo.extend(c for field in ("body", "orelse", "finalbody") for c in getattr(n, field, []))
                todo.extend(c for h in getattr(n, "handlers", []) for c in h.body)
        tree._mojo_anything_top = cached
    return cached


def _list_depth(annotation: ast.expr) -> int:
    """How many `list[...]` (`List[...]`) an annotation nests, at its deepest."""
    if isinstance(annotation, ast.Subscript) and isinstance(annotation.value, (ast.Name, ast.Attribute)) \
            and (annotation.value.id if isinstance(annotation.value, ast.Name) else annotation.value.attr) in ("list", "List"):
        return 1 + _list_depth(annotation.slice)
    if isinstance(annotation, ast.Subscript):
        return _list_depth(annotation.slice)
    if isinstance(annotation, ast.Tuple):
        return max((_list_depth(e) for e in annotation.elts), default=0)
    if isinstance(annotation, ast.BinOp):  # `list[int] | None`
        return max(_list_depth(annotation.left), _list_depth(annotation.right))
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            return _list_depth(ast.parse(annotation.value, mode="eval").body)
        except SyntaxError:
            return 0
    return 0


def _list_fields(methods: dict, selfnames: dict, containers: set[str]) -> set[str]:
    """The container fields that are lists: every value the class gives them is a list display, a
    list comprehension or a `list(...)` (`sorted(...)`) call."""
    values: dict[str, list] = {}
    for name, fn in methods.items():
        if name in selfnames:
            for stmt, attr, value in _field_values(fn, selfnames[name]):
                if attr in containers:  # `self.cells += [...]` keeps a list a list
                    values.setdefault(attr, []).append(stmt.value if isinstance(stmt, ast.AugAssign) and isinstance(stmt.op, ast.Add) else value)
    return {attr for attr, vs in values.items() if all(
        isinstance(v, (ast.List, ast.ListComp)) or (isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in ("list", "sorted"))
        for v in vs)}


def _fresh_row(value: ast.expr, params: dict, level: int = 2, shared: frozenset = frozenset()) -> bool:
    """A row the class builds itself for a list-of-lists field: a list display or comprehension
    whose elements are not plainly mutable (or are such rows themselves, down to the third level
    of lists, counting the field: where a port's `List[List[List[T]]]` stops), or `list(...)`.
    Whether a row ends up twice, or shared with another field, an argument or a result, record
    checks in every state (#94), as it does for `[0] * n`."""
    def part(e: ast.expr) -> bool:
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Mult) and any(isinstance(side, (ast.List, ast.ListComp)) for side in (e.left, e.right)):
            # `[x] * n`: a list at the next level
            return level < 3 and all(_fresh_row(side, params, level + 1, shared) for side in (e.left, e.right) if isinstance(side, (ast.List, ast.ListComp)))
        return not _mutable_element(e, params, shared) or (level < 3 and _fresh_row(e, params, level + 1, shared))

    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Mult):
        return all(_fresh_row(side, params, level, shared) for side in (value.left, value.right) if isinstance(side, (ast.List, ast.ListComp)))
    if isinstance(value, ast.List):
        return all(part(e) for e in value.elts)
    if isinstance(value, ast.ListComp):  # its own variables are not the module's names
        own = shared - {n.id for g in value.generators for n in ast.walk(g.target) if isinstance(n, ast.Name)}
        return part(value.elt) if own == shared else _fresh_row(value, params, level, frozenset(own))
    if isinstance(value, ast.IfExp):  # `[x] if c else []`: a row either way
        return _fresh_row(value.body, params, level, shared) and _fresh_row(value.orelse, params, level, shared)
    # `list(...)`: a copy, flat at the last level (record checks what it holds, at most three levels).
    return isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in ("list", "sorted")


def _elements(plan: ClassPlan, methods: dict, selfnames: dict, module_mutables: set[str] = frozenset(),
              module_nested: set[str] = frozenset()) -> None:
    """A container field holds immutable elements (record checks every recorded state); what is
    plainly a mutable element is refused here, except a row the class builds itself in a list
    field (a list of lists, which record checks row by row). `module_nested`: module-level names
    holding rows (`TABLE = [[1], [2]]`), whose subscripts are rows the module keeps."""
    containers = {f for f, k in plan.kinds.items() if k == "container"}
    lists = _list_fields(methods, selfnames, containers)
    for name, fn in methods.items():
        if name not in selfnames:
            continue
        selfname, params = selfnames[name], _params(fn)
        declared = {n for node in ast.walk(fn) if isinstance(node, ast.Global) for n in node.names}
        hiding = _local_names(fn, comprehensions=False) - set(params) - declared  # a local of the same name is not it
        shared = set(module_mutables - hiding) | {n for n in module_nested if n.split("[")[0] not in hiding}
        # A local every binding of which is such a value (`r = ROW`, `r = TABLE[0]`, `r = row`) is
        # that value; one bound otherwise too (`r = [k]`, a loop's variable) is not judged here.
        bindings: dict[str, list] = {}
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                bindings.setdefault(node.id, []).append(node)
        simple = {id(node.targets[0] if isinstance(node, ast.Assign) else node.target): node.value for node in ast.walk(fn)
                  if (isinstance(node, ast.Assign) and len(node.targets) == 1 or isinstance(node, ast.AnnAssign)) and node.value is not None}
        changed = True
        while changed:
            changed = False
            for local, nodes in bindings.items():
                if local not in shared and local not in params \
                        and all(id(n) in simple and _shared_value(simple[id(n)], params, frozenset(shared)) for n in nodes):
                    shared.add(local)
                    changed = True
        # A local every binding of which is a new container: `[row] * n` repeats one such row.
        fresh_locals = {local for local, nodes in bindings.items()
                        if all(id(n) in simple and _new_container(simple[id(n)]) for n in nodes)}
        shared = frozenset(shared)

        def elements(value: ast.expr) -> list[tuple[ast.expr, frozenset]]:
            """What `value` puts in a container, each with the names shared there (a comprehension's
            own variables are not the module's)."""
            own = shared
            if isinstance(value, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                own = shared - {n.id for g in value.generators for n in ast.walk(g.target) if isinstance(n, ast.Name)}
            return [(e, frozenset(own)) for e in _elements_of(value)]

        def field_of(target: ast.expr) -> str | None:
            """The container field a subscript target writes into, however deep (`self.cells[i][j]`)."""
            while isinstance(target, ast.Subscript):
                target = target.value
            attr = _self_attr(target, selfname)
            return attr if attr in containers else None

        def refused_in(e: ast.expr, own: frozenset, attr: str, row_ok: bool = True) -> bool:
            return _mutable_element(e, params, own) and not (row_ok and attr in lists and _fresh_row(e, params, shared=own))

        def block_store(node: ast.AST, attr: str, value: ast.expr) -> None:
            plan.block(node, f"field {attr}", f"{name} stores a mutable element (`{ast.unparse(value)}`) in it: a caller could share it; elements must be immutable")

        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and _self_attr(node.func.value, selfname) in containers \
                    and node.func.attr in {"append", "insert", "add", "setdefault", "extend", "update"}:
                attr = node.func.value.attr
                stored = node.args[1:] if node.func.attr in ("insert", "setdefault") else node.args
                if node.func.attr in ("extend", "update"):
                    pairs = [pair for a in stored for pair in elements(a)]
                else:
                    pairs = [(v, shared) for v in stored]
                for value, own in pairs:
                    if refused_in(value, own, attr):
                        block_store(node, attr, value)
            if isinstance(node, ast.AugAssign) and _self_attr(node.target, selfname) in containers:  # `self.cells += [ROW]`
                for value, own in elements(node.value):
                    if refused_in(value, own, node.target.attr):
                        block_store(node, node.target.attr, value)
            for t in _targets(node) if isinstance(node, ast.stmt) else []:
                attr = field_of(t) if isinstance(t, ast.Subscript) else None
                if attr is None or getattr(node, "value", None) is None:
                    continue
                if isinstance(t.slice, ast.Slice):  # `self.cells[i][:] = row` copies what row holds
                    pairs = elements(node.value)
                    row = ast.Subscript(value=node.value, slice=ast.Name(id="_", ctx=ast.Load()), ctx=ast.Load())
                    if not pairs and _shared_value(row, params, shared):  # `self.cells[:] = TABLE`: its rows, shared
                        block_store(node, attr, node.value)
                else:
                    pairs = [(node.value, shared)]
                for value, own in pairs:
                    if refused_in(value, own, attr):
                        block_store(node, attr, value)
        for stmt, attr, value in _field_values(fn, selfname):
            if attr not in containers or not isinstance(value, ast.expr):
                continue
            if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Mult):  # `[row] * n`: one row n times
                for e in (e for side in (value.left, value.right) if isinstance(side, ast.List) for e in side.elts):
                    if _mutable_element(e, params, shared) or _new_container(e) or (isinstance(e, ast.Name) and e.id in fresh_locals):
                        plan.block(stmt, f"field {attr}", f"built as `{ast.unparse(value)}`: the same `{ast.unparse(e)}` in every place; elements must be immutable")
                continue
            if isinstance(value, (ast.List, ast.Set, ast.Tuple, ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp)):
                row_ok = isinstance(value, (ast.List, ast.ListComp))
                for e, own in elements(value):
                    if refused_in(e, own, attr, row_ok):
                        plan.block(stmt, f"field {attr}", f"built with a mutable element (`{ast.unparse(e)}`): elements must be immutable")


def _new_container(value: ast.expr) -> bool:
    """A container made right there: a display, a comprehension, `list(...)`, `[0] * n`."""
    if isinstance(value, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
        return True
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in FRESH_CALLS:
        return True
    return isinstance(value, ast.BinOp) and isinstance(value.op, (ast.Mult, ast.Add)) and any(isinstance(side, (ast.List, ast.ListComp)) for side in (value.left, value.right))


def _elements_of(value: ast.expr) -> list[ast.expr]:
    """What a display, a comprehension or `[x] * n` puts in a container: its elements (a dict's
    values, a comprehension's element)."""
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        return list(value.elts)
    if isinstance(value, ast.Dict):
        return [v for v in value.values if v is not None]
    if isinstance(value, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return [value.elt]
    if isinstance(value, ast.DictComp):
        return [value.value]
    if isinstance(value, ast.BinOp) and isinstance(value.op, (ast.Mult, ast.Add)):
        return [e for side in (value.left, value.right) if isinstance(side, (ast.List, ast.Tuple)) for e in side.elts]
    return []


def _local_names(fn: ast.FunctionDef, comprehensions: bool = True) -> set[str]:
    """Parameters and names the function binds; without `comprehensions`, not a comprehension's
    own variables (they live inside it only)."""
    inside = {id(n) for c in ast.walk(fn) if isinstance(c, ast.comprehension) for n in ast.walk(c.target)} if not comprehensions else set()
    return set(_params(fn)) | {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and id(n) not in inside}


def _positions(plan: ClassPlan, methods: dict, selfnames: dict, module_names: set[str], unit_methods: set[str], *,
               graph_node: bool = False) -> None:
    """A container field may appear only where it cannot be shared, and `self` only as an
    attribute's receiver, a method's whole result (`return self`) or `isinstance`'s argument.
    A graph class's `self` (`graph_node`) is a node like any other: its port passes it on as `me`, its
    id (docs/hierarchies.md, part 2)."""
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
                if not ok and name != "__init__" and not graph_node:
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
