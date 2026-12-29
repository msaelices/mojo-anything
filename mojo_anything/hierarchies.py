"""Closed single-inheritance hierarchies, judged as docs/hierarchies.md part 1 says (#85).

A hierarchy is a base class of the unit and every class of the unit below it. Each class is
judged as a class of classes.md with what it inherits: `flatten` gives it as one class, its
`__init__` taking the base's in place of the `super().__init__(...)` call (so the fields come in
the order `vars(obj)` has), its methods the nearest definitions up the chain, each
`super().m(...)` a call to the ancestor's copy (`self.m__Base(...)`, the name the port gives it),
and its class attributes the values it sees. `structure` gives what makes a hierarchy one a port
cannot take: several bases, a base from outside the unit, `__init_subclass__`, an `isinstance`
mixing its classes with others.
"""

from __future__ import annotations

import ast
import copy

Blocks = list[tuple[int, str, str]]  # (line, what, why)


def _base(cls: ast.ClassDef) -> list[ast.expr]:
    return [b for b in cls.bases if not (isinstance(b, ast.Name) and b.id == "object")]


def parent(cls: ast.ClassDef, classes: dict[str, ast.ClassDef]) -> str | None:
    """The class of the unit `cls` derives from, when it has exactly that one base."""
    bases = _base(cls)
    if len(bases) == 1 and isinstance(bases[0], ast.Name) and bases[0].id in classes and bases[0].id != cls.name:
        return bases[0].id
    return None


def members(name: str, classes: dict[str, ast.ClassDef]) -> list[str]:
    """The hierarchy `name` belongs to: the classes of the unit linked to it through bases that
    are classes of the unit (several bases included, so a hierarchy a port cannot take is refused
    together), root first and each class before those below it; [] for a class with no base in
    the unit and no subclass (its base, if any, is from elsewhere)."""
    linked = {n: {b.id for b in _base(c) if isinstance(b, ast.Name) and b.id in classes and b.id != n} for n, c in classes.items()}
    group, todo = set(), [name]
    while todo:
        c = todo.pop()
        if c not in group:
            group.add(c)
            todo += [*linked[c], *(n for n, bs in linked.items() if c in bs)]
    if len(group) == 1:
        return []
    order = list(classes)
    return sorted(group, key=lambda n: (len(chain(n, classes)), order.index(n)))


def chain(name: str, classes: dict[str, ast.ClassDef]) -> list[str]:
    """The root first, `name` last."""
    out = [name]
    while (up := parent(classes[out[-1]], classes)) is not None and up not in out:
        out.append(up)
    return out[::-1]


def structure(names: list[str], classes: dict[str, ast.ClassDef], tree: ast.Module | None) -> dict[str, Blocks]:
    """What keeps each class of a hierarchy out of a union, by class."""
    out: dict[str, Blocks] = {n: [] for n in names}
    for n in names:
        cls = classes[n]
        bases = _base(cls)
        if len(bases) > 1:
            out[n].append((cls.lineno, "multiple inheritance", f"class {n}({', '.join(ast.unparse(b) for b in bases)}): a union case has one base"))
        elif bases and parent(cls, classes) is None:
            out[n].append((cls.lineno, "inheritance", f"class {n}({ast.unparse(bases[0])}): a base from outside the unit, which the port cannot carry"))
        for stmt in cls.body:
            if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init_subclass__":
                out[n].append((stmt.lineno, "__init_subclass__", "runs for every subclass, callers' included: a union is closed"))
    if tree is not None:
        mine = set(names)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("isinstance", "issubclass") and len(node.args) == 2:
                named = {e.id if isinstance(e, ast.Name) else ast.unparse(e) for e in (node.args[1].elts if isinstance(node.args[1], ast.Tuple) else [node.args[1]])}
                if named & mine and named - mine:
                    out[names[0]].append((node.lineno, f"{node.func.id}()", f"`{ast.unparse(node)}` mixes classes of the hierarchy with others: "
                                                                         "not in this version (docs/hierarchies.md)"))
    return out


def _super_call(node: ast.AST, selfname: str, defining: str, classes: dict[str, ast.ClassDef]) -> tuple[str, str] | None:
    """`super().m(...)`, or `Base.m(self, ...)` with Base an ancestor of `defining`:
    (m, the class Python starts looking from). None for any other call."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return None
    owner = node.func.value
    if isinstance(owner, ast.Call) and isinstance(owner.func, ast.Name) and owner.func.id == "super" and not owner.args and not owner.keywords:
        up = parent(classes[defining], classes)
        return (node.func.attr, up) if up else None
    if isinstance(owner, ast.Name) and owner.id in chain(defining, classes)[:-1] and node.args \
            and isinstance(node.args[0], ast.Name) and node.args[0].id == selfname:
        return node.func.attr, owner.id
    return None


def _defines(name: str, method: str, classes: dict[str, ast.ClassDef]) -> str | None:
    """The class, from `name` up, that defines `method`."""
    for c in chain(name, classes)[::-1]:
        if any(isinstance(s, ast.FunctionDef) and s.name == method for s in classes[c].body):
            return c
    return None


def _method(cls: str, name: str, classes: dict[str, ast.ClassDef]) -> ast.FunctionDef:
    return next(s for s in classes[cls].body if isinstance(s, ast.FunctionDef) and s.name == name)


def _selfname(fn: ast.FunctionDef) -> str | None:
    a = fn.args.posonlyargs + fn.args.args
    return a[0].arg if a else None


def _bind(fn: ast.FunctionDef, call: ast.Call, skip_self: bool) -> dict[str, ast.expr] | str:
    """Each parameter of fn (after `self`) bound to the call's argument, or why it cannot be."""
    a = fn.args
    params = (a.posonlyargs + a.args)[1:]
    args = call.args[1:] if skip_self else call.args
    if a.vararg or a.kwarg or a.kwonlyargs or any(isinstance(x, ast.Starred) for x in args) or any(k.arg is None for k in call.keywords):
        return "`*args`, `**kwargs` or keyword-only parameters"
    if len(args) > len(params):
        return "more arguments than parameters"
    bound = {p.arg: x for p, x in zip(params, args)}
    for k in call.keywords:
        if k.arg in bound or k.arg not in {p.arg for p in params} or k.arg in {p.arg for p in a.posonlyargs}:
            return f"the keyword `{k.arg}=` does not bind one parameter"
        bound[k.arg] = k.value
    defaults = dict(zip([p.arg for p in params][len(params) - len(a.defaults):], a.defaults))
    for p in params:
        if p.arg not in bound:
            if p.arg not in defaults:
                return f"no argument for `{p.arg}`"
            bound[p.arg] = defaults[p.arg]
    return bound


class _Rename(ast.NodeTransformer):
    def __init__(self, names: dict[str, ast.expr | str]):
        self.names = names

    def visit_Name(self, node: ast.Name):
        new = self.names.get(node.id)
        if new is None:
            return node
        if isinstance(new, str):
            return ast.copy_location(ast.Name(new, node.ctx), node)
        return ast.copy_location(copy.deepcopy(new), node)


def _init(name: str, classes: dict[str, ast.ClassDef], blocks: Blocks) -> ast.FunctionDef | None:
    """The `__init__` a `name` runs, with the base's inlined in place of its call; None when
    none up the chain defines one."""
    own = next((s for s in classes[name].body if isinstance(s, ast.FunctionDef) and s.name == "__init__"), None)
    up = parent(classes[name], classes)
    if own is None:
        return _init(up, classes, blocks) if up else None
    own = copy.deepcopy(own)
    selfname = _selfname(own)
    if selfname is None:
        return own
    calls = [n for n in ast.walk(own) if (s := _super_call(n, selfname, name, classes)) is not None and s[0] == "__init__"]
    if not calls:
        return own
    if len(calls) > 1:
        blocks.append((calls[1].lineno, "super().__init__", f"{name}.__init__ calls the base's more than once: the fields come from one call"))
        return own
    call = calls[0]
    where = next((i for i, s in enumerate(own.body) if isinstance(s, ast.Expr) and s.value is call), None)
    if where is None:
        blocks.append((call.lineno, "super().__init__", f"`{ast.unparse(call)}` is not a statement of {name}.__init__'s own body "
                                                         "(it is in a loop, a branch, a `try` or an expression): every path must run it once"))
        return own
    target = _super_call(call, selfname, name, classes)[1]
    if target != up:
        blocks.append((call.lineno, "super().__init__", f"`{ast.unparse(call)}` skips {up}: call the direct base's __init__"))
        return own
    base = _init(up, classes, blocks)
    if base is None:
        if call.args[int(not isinstance(call.func.value, ast.Call)):] or call.keywords:
            blocks.append((call.lineno, "super().__init__", f"`{ast.unparse(call)}` passes arguments to object.__init__, which raises"))
        own.body[where:where + 1] = []
        return own
    if any(isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) for n in ast.walk(base)):
        blocks.append((call.lineno, "super().__init__", f"{up}.__init__ returns early: its body cannot take the call's place"))
        return own
    bound = _bind(base, call, skip_self=not isinstance(call.func.value, ast.Call))
    if isinstance(bound, str):
        blocks.append((call.lineno, "super().__init__", f"`{ast.unparse(call)}`: {bound}"))
        return own
    base_self = _selfname(base)
    stored = {n.id for n in ast.walk(base) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    rebound = stored & set(bound)
    if rebound:
        blocks.append((call.lineno, "super().__init__", f"{up}.__init__ gives its parameter `{sorted(rebound)[0]}` another value: "
                                                         "assign the field from the parameter itself"))
        return own
    names: dict[str, ast.expr | str] = {**bound, base_self: selfname}
    names.update({n: f"_super_{up}_{n}" for n in stored if n != base_self})
    body = [_Rename(names).visit(copy.deepcopy(s)) for s in base.body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str))]
    own.body[where:where + 1] = body or [ast.copy_location(ast.Pass(), call)]
    return own


class _Super(ast.NodeTransformer):
    """`super().m(args)` and `Base.m(self, args)` as `self.m__Owner(args)`: the copy of the
    ancestor's method the port gives the class."""

    def __init__(self, selfname: str, defining: str, classes: dict[str, ast.ClassDef], wanted: dict, blocks: Blocks):
        self.selfname, self.defining, self.classes, self.wanted, self.blocks = selfname, defining, classes, wanted, blocks

    def visit_Call(self, node: ast.Call):
        self.generic_visit(node)
        found = _super_call(node, self.selfname, self.defining, self.classes)
        if found is None or found[0] == "__init__":
            return node
        method, start = found
        owner = _defines(start, method, self.classes)
        if owner is None:
            self.blocks.append((node.lineno, f"super().{method}", f"no class above {self.defining} defines {method}"))
            return node
        self.wanted[f"{method}__{owner}"] = (owner, method)
        args = node.args[1:] if not isinstance(node.func.value, ast.Call) else node.args
        call = ast.Call(ast.Attribute(ast.Name(self.selfname, ast.Load()), f"{method}__{owner}", ast.Load()), args, node.keywords)
        return ast.copy_location(call, node)


def flatten(name: str, classes: dict[str, ast.ClassDef]) -> tuple[ast.ClassDef, Blocks]:
    """`name` as one class: what it defines and what it inherits (see the module's docstring)."""
    blocks: Blocks = []
    line = classes[name].lineno
    attrs: dict[str, ast.stmt] = {}
    other: list[ast.stmt] = []
    methods: dict[str, tuple[str, ast.FunctionDef]] = {}
    for c in chain(name, classes):
        for stmt in classes[c].body:
            if isinstance(stmt, ast.FunctionDef):
                if stmt.name != "__init__":
                    methods[stmt.name] = (c, stmt)
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)) and all(isinstance(t, ast.Name) for t in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])):
                for t in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                    attrs[t.id] = stmt
            elif not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)) \
                    and not isinstance(stmt, ast.Pass):
                other.append(stmt)
    body: list[ast.stmt] = []
    for stmt in attrs.values():
        if stmt not in body:
            body.append(stmt)
    body += other
    init = _init(name, classes, blocks)
    if init is not None:
        body.append(init)
    wanted: dict[str, tuple[str, str]] = {}
    done: set[str] = set()

    def add(fn_name: str, owner: str, fn: ast.FunctionDef) -> None:
        fn = copy.deepcopy(fn)
        fn.name = fn_name
        selfname = _selfname(fn)
        if selfname is not None:
            fn = _Super(selfname, owner, classes, wanted, blocks).visit(fn)
        body.append(fn)
        done.add(fn_name)

    for m, (owner, fn) in methods.items():
        add(m, owner, fn)
    while set(wanted) - done:
        copy_name = sorted(set(wanted) - done)[0]
        owner, m = wanted[copy_name]
        if copy_name in methods:
            blocks.append((line, f"method {copy_name}", f"the name the port gives {owner}.{m} for `super()` is taken"))
            done.add(copy_name)
            continue
        add(copy_name, owner, _method(owner, m, classes))
    flat = ast.ClassDef(name=name, bases=[], keywords=[], body=body or [ast.Pass()], decorator_list=list(classes[name].decorator_list),
                        type_params=[])
    flat.lineno, flat.col_offset = line, classes[name].col_offset
    flat.keywords = list(classes[name].keywords)
    flat.copies = set(wanted)
    return flat, blocks


def unassigned_reads(flat: ast.ClassDef, fields: list[str]) -> Blocks:
    """Fields a method reads that the class's `__init__` never assigns: inherited from a base
    whose `__init__` it does not call, so reading them raises AttributeError."""
    known = set(fields) | {s.name for s in flat.body if isinstance(s, ast.FunctionDef)} \
        | {t.id for s in flat.body if isinstance(s, (ast.Assign, ast.AnnAssign)) for t in (s.targets if isinstance(s, ast.Assign) else [s.target])
           if isinstance(t, ast.Name)}
    out: Blocks = []
    for fn in flat.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name == "__init__" or (selfname := _selfname(fn)) is None:
            continue
        for n in ast.walk(fn):
            if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load) and isinstance(n.value, ast.Name) and n.value.id == selfname \
                    and n.attr not in known and not (n.attr.startswith("__") and n.attr.endswith("__")):
                out.append((n.lineno, f"field {n.attr}", f"{fn.name} reads `{selfname}.{n.attr}`, which {flat.name}'s __init__ never assigns "
                                                         "(it does not call its base's): Python raises AttributeError"))
    return out
