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

NOT_BUILT = ("record, bridge, diff, fuzz and gate do not port fields holding instances yet: analyze judges them "
             "(docs/hierarchies.md, part 2, #85)")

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


def held(cls: ast.ClassDef, classes: dict[str, ast.ClassDef]) -> set[str]:
    """The classes of the unit whose instances a field of `cls` holds, from its own `__init__`: a
    field given a parameter hinted with them, or one built by calling them."""
    init = next((s for s in cls.body if isinstance(s, ast.FunctionDef) and s.name == "__init__"), None)
    if init is None:
        return set()
    selfname, params, out = _selfname(init), _params(init), set()
    for node in ast.walk(init):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not any(isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == selfname for t in targets):
                continue
            value = node.value
            if value is None:
                continue
            for n in ast.walk(value):
                if isinstance(n, ast.Name) and n.id in params:
                    out |= _names(params[n.id]) & set(classes)
                elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in classes:
                    out.add(n.func.id)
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
    """For each node (by id), the top-level class and the innermost function it is in."""
    out: dict[int, tuple[str | None, ast.FunctionDef | None]] = {}

    def visit(node: ast.AST, cls: str | None, fn: ast.FunctionDef | None) -> None:
        out[id(node)] = (cls, fn)
        for child in ast.iter_child_nodes(node):
            visit(child, cls, child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn)

    for top in tree.body:
        visit(top, top.name if isinstance(top, ast.ClassDef) else None, top if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) else None)
    return out


def _own_eq_and_hash(name: str, classes: dict[str, ast.ClassDef]) -> bool:
    defined = {s.name for m in hierarchies.chain(name, classes) or [name] if m in classes for s in classes[m].body
               if isinstance(s, ast.FunctionDef)}
    return {"__eq__", "__hash__"} <= defined


def rules(graph: set[str], classes: dict[str, ast.ClassDef], tree: ast.Module) -> dict[str, Blocks]:
    """Each graph class's reasons to be refused: changed after `__init__`, or identity used."""
    out: dict[str, Blocks] = {n: [] for n in graph}
    where = _owners(tree)

    def _owner_of(node, _tree):
        return where.get(id(node), (None, None))

    fields = {n: _fields(n, classes) for n in graph}
    by_field: dict[str, set[str]] = {}
    for n, fs in fields.items():
        for f in fs:
            by_field.setdefault(f, set()).add(n)

    def refuse(names, line, what, why):
        for n in sorted(names):
            out[n].append((line, what, why))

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
            cls, fn = _owner_of(node, tree)
            in_own_init = fn is not None and fn.name == "__init__" and cls in graph and isinstance(t.value, ast.Name) and t.value.id == _selfname(fn)
            if not in_own_init:
                refuse(owners, node.lineno, f"field {t.attr} changed",
                       f"`{ast.unparse(t)}` is assigned or deleted outside __init__: a node of the arena never changes once built "
                       "(docs/hierarchies.md, part 2)")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
            refuse(graph, node.lineno, f"{node.func.id}()", "changes an attribute by name: a node of the arena never changes once built")
        # A container field changed in place (`self.xs.append(...)`, `self.xs[i] = v`).
        changed = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in MUTATING:
            changed = node.func.value
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
            for t in (node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]):
                if isinstance(t, ast.Subscript):
                    changed = t.value
        if isinstance(changed, ast.Attribute) and changed.attr in by_field:
            cls, fn = _owner_of(node, tree)
            if not (fn is not None and fn.name == "__init__" and cls in graph):
                refuse(by_field[changed.attr], node.lineno, f"field {changed.attr} changed",
                       f"`{ast.unparse(changed)}` is changed in place outside __init__: a node of the arena never changes once built")

    # Identity: no `is` between instances, no id(), no module-level instance, no instance as a
    # dict key or set member of a class without its own __eq__ and __hash__.
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for op, a, b in zip(node.ops, operands, operands[1:]):
                if isinstance(op, (ast.Is, ast.IsNot)) and not any(isinstance(x, ast.Constant) and x.value is None for x in (a, b)):
                    refuse(graph, node.lineno, "identity", f"`{ast.unparse(node)}` compares by identity: the port's nodes keep it only "
                                                           "partly (docs/hierarchies.md, part 2); compare with `is None` or `==`")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "id":
            refuse(graph, node.lineno, "identity", "id() reads an object's identity, which the port's nodes keep only partly")
    for stmt in tree.body:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
            built = sorted({n.func.id for n in ast.walk(stmt.value) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in graph})
            if built:
                refuse(graph, stmt.lineno, "module-level instance",
                       f"`{ast.unparse(stmt)[:60]}` builds an instance of {', '.join(built)} at module level: a shared node "
                       "callers may compare by identity")
    hashed_by_identity = {n for n in graph if not _own_eq_and_hash(n, classes)}
    if hashed_by_identity:
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            params = _params(fn)
            cls, _ = _owner_of(fn, tree)
            selfname = _selfname(fn) if cls in graph else None
            typed = {p: _names(h) & hashed_by_identity for p, h in params.items()}
            if selfname:
                typed[selfname] = {cls} & hashed_by_identity
            typed = {p: t for p, t in typed.items() if t}

            def keyed(e):
                return isinstance(e, ast.Name) and e.id in typed

            for node in ast.walk(fn):
                keys = []
                if isinstance(node, ast.Set):
                    keys = node.elts
                elif isinstance(node, ast.Dict):
                    keys = [k for k in node.keys if k is not None]
                elif isinstance(node, ast.Subscript):
                    keys = [node.slice]
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("add", "discard", "get", "setdefault", "pop") and node.args:
                    keys = [node.args[0]]
                elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                    keys = [node.left]
                for k in keys:
                    if keyed(k):
                        refuse(typed[k.id], node.lineno, "identity",
                               f"`{ast.unparse(node)[:60]}` uses an instance as a key or member: without its own __eq__ and __hash__ "
                               "that is its identity, which the port's nodes keep only partly")
    return out
