"""Part 2 of docs/hierarchies.md: classes whose fields hold instances of the unit's classes.

A graph class is a class of the unit with a field holding an instance (`self.a = a`, `a: Expr`),
a class whose instances such a field holds, and the rest of their hierarchies. Their instances
are ported as nodes of an arena, which needs them immutable and the unit not to use their
identity; this module judges both from the unit's source. Cycles are record's to refuse: no
reading of the code tells whether a graph reaches itself.
"""

from __future__ import annotations

import ast

from mojo_anything import hierarchies

Blocks = list[tuple[int, str, str]]

# A class that is not a graph class but takes or returns their instances: bridge does not convert
# the ids its methods would take, so analyze blocks it and bridge refuses it.
NO_ARENA_METHODS = ("a method of a class whose fields hold no instance takes ids, which the bindings do not convert yet "
                    "(docs/hierarchies.md, part 2)")

# Methods of list, dict and set that change it in place.
MUTATING = {"append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse", "update", "setdefault",
            "popitem", "add", "discard", "difference_update", "intersection_update", "symmetric_difference_update",
            "__setitem__", "__delitem__", "__iadd__", "__ior__"}


def _names(hint: ast.expr | None) -> set[str]:
    """The bare names a hint mentions (`Expr | None`, `tuple[Expr, ...]`, `"Expr"`)."""
    if hint is None:
        return set()
    if isinstance(hint, ast.Constant) and isinstance(hint.value, str):
        try:
            hint = ast.parse(hint.value, mode="eval").body
        except SyntaxError:
            return set()
    return {n.id for n in ast.walk(hint) if isinstance(n, ast.Name)} | {
        n for c in ast.walk(hint) if isinstance(c, ast.Constant) and isinstance(c.value, str) for n in _names(c)}


def _params(fn: ast.FunctionDef) -> dict[str, ast.expr | None]:
    a = fn.args
    return {p.arg: p.annotation for p in [*a.posonlyargs, *a.args, *a.kwonlyargs]}


def _selfname(fn: ast.FunctionDef) -> str | None:
    args = [*fn.args.posonlyargs, *fn.args.args]
    return args[0].arg if args else None


def instance_value(value: ast.expr | None, params: dict[str, ast.expr | None], classes) -> set[str]:
    """The classes of the unit whose instance `value` is, when a field given it holds one: a
    parameter hinted with them (`a: Expr`, `Expr | None`, `tuple[Expr, ...]`), or a direct call of
    one (`Lit(v)`). The one test analyze's field kinds and graph classes share; anything else a
    field is given is judged by classes.md's rules."""
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in classes:
        return {value.func.id}
    if isinstance(value, ast.Name) and value.id in params:
        return _names(params[value.id]) & set(classes)
    return set()


def held(cls: ast.ClassDef, classes: dict[str, ast.ClassDef]) -> set[str]:
    """The classes of the unit whose instances a field of `cls` holds: a `self.x = ...` in any of
    its methods given an instance (`instance_value`). Outside `__init__` that is a change `rules`
    refuses, but the class is a graph class all the same."""
    out = set()
    for fn in [s for s in cls.body if isinstance(s, ast.FunctionDef)]:
        selfname, params = _selfname(fn), _params(fn)
        for node in ast.walk(fn):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == selfname for t in targets):
                    out |= instance_value(node.value, params, classes)
    return out


def instance_fields(graph: set[str], classes: dict[str, ast.ClassDef]) -> set[str]:
    """The names of the graph classes' fields that hold instances."""
    out = set()
    for n in graph:
        for fn in [s for s in classes[n].body if isinstance(s, ast.FunctionDef)] if n in classes else []:
            selfname, params = _selfname(fn), _params(fn)
            for node in ast.walk(fn):
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and instance_value(node.value, params, classes):
                    out |= {t.attr for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
                            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == selfname}
    return out


def graph_classes(classes: dict[str, ast.ClassDef]) -> set[str]:
    """Every graph class of the unit: those holding instances, those held, and their hierarchies."""
    holding = {n for n, c in classes.items() for m in hierarchies.chain(n, classes) or [n] if m in classes and held(classes[m], classes)}
    graph = set(holding) | {h for n in holding for m in hierarchies.chain(n, classes) or [n] if m in classes for h in held(classes[m], classes)}
    while True:
        grown = graph | {m for n in graph for m in hierarchies.members(n, classes)}
        if grown == graph:
            return graph
        graph = grown


def builders(graph: set[str], tree: ast.Module) -> set[tuple[str | None, str]]:
    """The functions and methods (class or None, name) that may build a node, conservatively: their
    body calls a graph class's constructor, reads a graph class's name other than in a hint or an
    `isinstance` (`map(Lit, xs)`, `Mk = Lit`), calls a class it gets from a value (`type(e)(...)`,
    `e.__class__(...)`), or calls (by name: any method or function so named) one that does. Their
    port takes `mut arena` (docs/hierarchies.md, part 2); a module-level alias of a graph class
    (`Mk = Lit`) makes its name a constructor too."""
    defs: dict[tuple[str | None, str], ast.FunctionDef] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            defs[(None, node.name)] = node
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    defs[(node.name, item.name)] = item
    makers = set(graph)
    for node in tree.body:  # `Mk = Lit` at the top level: Mk builds too
        if isinstance(node, ast.Assign) and _names_read(node.value) & makers:
            makers |= {t.id for t in node.targets if isinstance(t, ast.Name)}

    def hints(fn: ast.FunctionDef) -> set[int]:
        """The nodes inside hints and `isinstance`/`issubclass` class arguments: reading a class there builds nothing."""
        out = set()
        a = fn.args
        for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]:
            if arg is not None and arg.annotation is not None:
                out |= {id(n) for n in ast.walk(arg.annotation)}
        if fn.returns is not None:
            out |= {id(n) for n in ast.walk(fn.returns)}
        for n in ast.walk(fn):
            if isinstance(n, ast.AnnAssign):
                out |= {id(x) for x in ast.walk(n.annotation)}
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("isinstance", "issubclass") and len(n.args) == 2:
                out |= {id(x) for x in ast.walk(n.args[1])}
        return out

    calls: dict[tuple[str | None, str], set[str]] = {}
    out: set[tuple[str | None, str]] = set()
    for key, fn in defs.items():
        names, skip, builds = set(), hints(fn), False
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                if isinstance(n.func, ast.Name):
                    names.add(n.func.id)
                elif isinstance(n.func, ast.Attribute):
                    names.add(n.func.attr)
                    builds |= n.func.attr == "__class__"
                elif isinstance(n.func, ast.Call) and isinstance(n.func.func, ast.Name) and n.func.func.id == "type":
                    builds = True  # type(e)(...)
            elif isinstance(n, ast.Attribute) and n.attr == "__class__" and id(n) not in skip:
                builds = True  # a class taken from a value, called later
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in makers and id(n) not in skip:
                builds = True  # a constructor call, or the class handed on (`map(Lit, xs)`)
        calls[key] = names
        if builds:
            out.add(key)
    while True:
        built = {name for _, name in out}
        more = {key for key, names in calls.items() if key not in out and names & built}
        if not more:
            return out
        out |= more


def _names_read(value: ast.expr) -> set[str]:
    return {n.id for n in ast.walk(value) if isinstance(n, ast.Name)}


def _fields(name: str, classes: dict[str, ast.ClassDef]) -> set[str]:
    """The fields the `__init__`s of a class's chain assign on `self`."""
    out = set()
    for m in hierarchies.chain(name, classes) or [name]:
        init = next((s for s in classes[m].body if isinstance(s, ast.FunctionDef) and s.name == "__init__"), None) if m in classes else None
        if init is None:
            continue
        selfname = _selfname(init)
        out |= {t.attr for n in ast.walk(init) if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign))
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == selfname}
    return out


def _owners(tree: ast.Module) -> dict[int, tuple[str | None, ast.FunctionDef | None]]:
    """For each node (by id), the innermost class and function it is in."""
    out: dict[int, tuple[str | None, ast.FunctionDef | None]] = {}

    def visit(node: ast.AST, cls: str | None, fn: ast.FunctionDef | None) -> None:
        out[id(node)] = (cls, fn)
        for child in ast.iter_child_nodes(node):
            visit(child, child.name if isinstance(child, ast.ClassDef) else cls,
                  child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn)

    visit(tree, None, None)
    return out


def _module_level(tree: ast.Module) -> list[ast.AST]:
    """Every node that runs when the module loads: not inside a def, a lambda or a class body's
    methods (a class body itself runs, so it is walked)."""
    out = []

    def at_definition(fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> list[ast.AST]:
        """What runs when a def or lambda is defined: its defaults and decorators, not its body."""
        return [*fn.args.defaults, *[d for d in fn.args.kw_defaults if d is not None], *getattr(fn, "decorator_list", [])]

    def visit(node: ast.AST) -> None:
        out.append(node)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                for d in at_definition(child):
                    visit(d)
            else:
                visit(child)

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in at_definition(stmt):
                visit(d)
        else:
            visit(stmt)
    return out


def _own_eq_and_hash(name: str, classes: dict[str, ast.ClassDef]) -> bool:
    defined = {s.name for m in hierarchies.chain(name, classes) or [name] if m in classes for s in classes[m].body
               if isinstance(s, ast.FunctionDef)}
    return {"__eq__", "__hash__"} <= defined


IDENTITY_CONSTANTS = (None, True, False, Ellipsis)
# Calls that hash their argument, or key a set or dict by it.
# Built-ins whose result is never one of their arguments.
SCALAR_CALLS = {"len", "isinstance", "issubclass", "bool", "int", "float", "str", "repr", "print", "abs", "round", "sum",
                "any", "all", "ord", "chr", "format", "type", "callable", "hasattr", "divmod", "pow"}
HASHING_CALLS = {"set", "frozenset", "hash"}
HASHING_METHODS = {"add", "discard", "get", "setdefault", "pop", "fromkeys", "remove", "index", "count"}


def rules(graph: set[str], classes: dict[str, ast.ClassDef], tree: ast.Module) -> dict[str, Blocks]:
    """Each graph class's reasons to be refused: changed after `__init__`, or identity used."""
    out: dict[str, Blocks] = {n: [] for n in graph}
    where = _owners(tree)

    def owner_of(node):
        return where.get(id(node), (None, None))

    fields = {n: _fields(n, classes) for n in graph}
    by_field: dict[str, set[str]] = {}
    for n, fs in fields.items():
        for f in fs:
            by_field.setdefault(f, set()).add(n)

    def refuse(names, line, what, why):
        for n in sorted(names):
            if (line, what, why) not in out[n]:
                out[n].append((line, what, why))

    def own_self(t: ast.Attribute, node) -> tuple[bool, bool]:
        """(in an __init__ of a graph class on its own self, on self of a class outside the graph)."""
        cls, fn = owner_of(node)
        on_self = (fn is not None and isinstance(t.value, ast.Name) and t.value.id == _selfname(fn) and cls in classes
                   and not any(ast.unparse(d).split(".")[-1] in ("staticmethod", "classmethod") for d in fn.decorator_list)
                   and not any(isinstance(n, ast.Name) and n.id == t.value.id and isinstance(n.ctx, ast.Store) for n in ast.walk(fn)))
        return (on_self and fn.name == "__init__" and cls in graph, on_self and cls not in graph)

    # A special method other than __init__, the class's own or inherited: its port would take the
    # node's id and the arena after `self`, which Mojo's operators (`__eq__` takes two operands)
    # cannot. A structural `__eq__` on these classes is later work.
    for n in sorted(graph):
        todo, seen = [n], set()
        while todo:
            c = todo.pop()
            if c in seen or c not in classes:
                continue
            seen.add(c)
            todo += [b.id for b in classes[c].bases if isinstance(b, ast.Name)]
            for item in classes[c].body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("__") \
                        and item.name.endswith("__") and item.name != "__init__":
                    refuse({n}, item.lineno, f"special method {item.name}",
                           f"{c}.{item.name}{'' if c == n else f' (inherited by {n})'}: a class whose fields hold instances "
                           "takes no special method but __init__ in its port "
                           "(its methods take the node's id and the arena, which Mojo's operators cannot)")

    # Immutability: no field assigned or deleted outside an __init__ of a graph class, on any
    # instance, and no container field changed in place by a method.
    for node in ast.walk(tree):
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        elif isinstance(node, ast.Delete):
            targets = node.targets
        for t in [x for tg in targets for x in ast.walk(tg) if isinstance(x, ast.Attribute) and isinstance(x.ctx, (ast.Store, ast.Del))]:
            owners = by_field.get(t.attr)
            if not owners:
                continue
            in_own_init, other_class = own_self(t, node)
            if not (in_own_init or other_class):  # another class's own field of the same name is not a node's
                refuse(owners, node.lineno, f"field {t.attr} changed",
                       f"`{ast.unparse(t)}` is assigned or deleted outside __init__: a node of the arena never changes once built "
                       "(docs/hierarchies.md, part 2)")
        if isinstance(node, ast.Call):
            f = node.func
            by_name = (isinstance(f, ast.Name) and f.id in ("setattr", "delattr")
                       or isinstance(f, ast.Attribute) and f.attr in ("setattr", "delattr", "__setattr__", "__delattr__"))
            if by_name:
                refuse(graph, node.lineno, f"{ast.unparse(f)}()", "changes an attribute by name: a node of the arena never changes once built")
        # A container field changed in place (`self.xs.append(...)`, `self.xs[i] = v`).
        changed = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in MUTATING:
            changed = node.func.value
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
            for t in (node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]):
                if isinstance(t, ast.Subscript):
                    changed = t.value
        if isinstance(changed, ast.Attribute) and changed.attr in by_field:
            in_own_init, other_class = own_self(changed, node)
            if not (in_own_init or other_class):
                refuse(by_field[changed.attr], node.lineno, f"field {changed.attr} changed",
                       f"`{ast.unparse(changed)}` is changed in place outside __init__: a node of the arena never changes once built")

    def binds_id(scope: ast.AST, deep: bool) -> bool:
        nodes = ast.walk(scope) if deep else [n for stmt in getattr(scope, "body", []) for n in ast.walk(stmt)
                                                if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        return any(isinstance(n, ast.Name) and n.id == "id" and isinstance(n.ctx, ast.Store) or isinstance(n, ast.arg) and n.arg == "id"
                   or isinstance(n, (ast.FunctionDef, ast.alias)) and (getattr(n, "asname", None) or getattr(n, "name", None)) == "id"
                   for n in nodes)

    def rebinds_id(node) -> bool:
        """`id` is the unit's own name here: bound in the module, or in the function it is read in."""
        _, fn = owner_of(node)
        return binds_id(tree, False) or fn is not None and binds_id(fn, True)

    # Identity: no `is` between instances, no id(), no module-level instance, no weakref.
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for op, a, b in zip(node.ops, operands, operands[1:]):
                if isinstance(op, (ast.Is, ast.IsNot)) and not any(isinstance(x, ast.Constant) and x.value in IDENTITY_CONSTANTS
                                                                    and type(x.value) in (type(None), bool, type(Ellipsis)) for x in (a, b)):
                    refuse(graph, node.lineno, "identity", f"`{ast.unparse(node)}` compares by identity: the port's nodes keep it only "
                                                           "partly (docs/hierarchies.md, part 2); compare with `is None` or `==`")
        elif isinstance(node, ast.Name) and node.id == "id" and isinstance(node.ctx, ast.Load) and not rebinds_id(node):
            refuse(graph, node.lineno, "identity", "id reads an object's identity, which the port's nodes keep only partly")
        elif isinstance(node, ast.Attribute) and node.attr in ("is_", "is_not") or isinstance(node, ast.alias) and node.name in ("is_", "is_not"):
            refuse(graph, getattr(node, "lineno", 1), "identity", "operator.is_ compares by identity, which the port's nodes keep only partly")
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                (a.name.split(".")[0] if isinstance(node, ast.Import) else (node.module or "").split(".")[0]) == "weakref" for a in node.names):
            refuse(graph, node.lineno, "identity", "weakref refers to objects by identity, which the port's nodes keep only partly")
    for node in _module_level(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in graph:
            refuse(graph, node.lineno, "module-level instance",
                   f"`{ast.unparse(node)[:60]}` builds an instance of {node.func.id} at module level: a shared node "
                   "callers may compare by identity")

    # An instance as a set member, a dict key, a cache's argument or hashed, for a class without
    # its own __eq__ and __hash__ (then that is its identity). What may hold one, by what the code
    # shows: a parameter, a local or a loop variable whose hint or value names such a class, a
    # field holding one, a call building one or hinted to return one, `self`.
    hashed_by_identity = {n for n in graph if not _own_eq_and_hash(n, classes)}
    if not hashed_by_identity:
        return out
    returns = {f.name: _names(f.returns) & hashed_by_identity for f in ast.walk(tree)
               if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and _names(f.returns) & hashed_by_identity}
    # Functions and methods of the unit hinted to return something else than a node.
    scalar_returns = {f.name for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and f.returns is not None and not _names(f.returns) & set(classes)} - set(returns)
    node_fields = instance_fields(graph, classes)  # read through any receiver: such a field may hold one
    for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        cls, _ = owner_of(fn)
        env: dict[str, set[str]] = {p: _names(h) & hashed_by_identity for p, h in _params(fn).items()}
        if cls in hashed_by_identity and _selfname(fn):
            env[_selfname(fn)] = {cls}
        env = {k: v for k, v in env.items() if v}

        def holds(e: ast.expr | None) -> set[str]:
            if e is None:
                return set()
            if isinstance(e, ast.Name):
                return env.get(e.id, set())
            if isinstance(e, ast.Attribute) and e.attr in node_fields:
                return set(hashed_by_identity)
            if isinstance(e, ast.Call):
                callee = e.func.id if isinstance(e.func, ast.Name) else e.func.attr if isinstance(e.func, ast.Attribute) else None
                if callee in hashed_by_identity:
                    return {callee}
                if callee in returns:
                    return returns[callee]
                if callee in SCALAR_CALLS or callee in scalar_returns:
                    return set()
                # Anything else may hand back what it was given or called on: `enumerate(ns)`,
                # `ns.pop()`, `d.items()`, `max(ns, key=f)`, `n.kid()`.
                inputs = [*e.args, *([e.func.value] if isinstance(e.func, ast.Attribute) else [])]
                return {c for x in inputs for c in holds(x)}
            if isinstance(e, (ast.Tuple, ast.List, ast.Set, ast.Starred, ast.IfExp, ast.BoolOp, ast.Subscript, ast.GeneratorExp,
                              ast.ListComp, ast.SetComp)):
                return {c for child in ast.iter_child_nodes(e) if isinstance(child, ast.expr) for c in holds(child)}
            return set()

        # Locals and loop variables, settled by passes (a name assigned from another).
        for _ in range(3):
            for node in ast.walk(fn):
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and node.value is not None:
                    got = holds(node.value) | (_names(node.annotation) & hashed_by_identity if isinstance(node, ast.AnnAssign) else set())
                    for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                        for n in ast.walk(t):
                            if isinstance(n, ast.Name) and got:
                                env[n.id] = env.get(n.id, set()) | got
                elif isinstance(node, (ast.For, ast.comprehension)):
                    got = holds(node.iter)
                    for n in ast.walk(node.target):
                        if isinstance(n, ast.Name) and got:
                            env[n.id] = env.get(n.id, set()) | got
                elif isinstance(node, ast.NamedExpr) and holds(node.value):
                    env[node.target.id] = env.get(node.target.id, set()) | holds(node.value)

        why = ("uses an instance as a set member, dict key or cache argument, or hashes it: without its own __eq__ and "
               "__hash__ that is its identity, which the port's nodes keep only partly (docs/hierarchies.md, part 2)")
        for deco in fn.decorator_list:
            name = ast.unparse(deco.func if isinstance(deco, ast.Call) else deco)
            if name.split(".")[-1] in ("cache", "lru_cache", "cached_property") and env:
                refuse(set().union(*env.values()), deco.lineno, "identity", f"@{name} on {fn.name}: {why}")
        for node in ast.walk(fn):
            keys = []
            if isinstance(node, ast.Set):
                keys = node.elts
            elif isinstance(node, ast.Dict):
                keys = [k for k in node.keys if k is not None]
            elif isinstance(node, (ast.SetComp,)):
                keys = [node.elt]
            elif isinstance(node, ast.DictComp):
                keys = [node.key]
            elif isinstance(node, ast.Subscript):
                keys = [node.slice]
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in HASHING_CALLS:
                keys = node.args[:1]
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in HASHING_METHODS:
                keys = node.args[:1]
            elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                keys = [node.left]
            for k in keys:
                found = holds(k)
                if found:
                    refuse(found, node.lineno, "identity", f"`{ast.unparse(node)[:60]}` {why}")
    return out
