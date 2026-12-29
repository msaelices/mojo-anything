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


def _base(cls: ast.ClassDef, classes: dict[str, ast.ClassDef] | None = None) -> list[ast.expr]:
    return [b for b in cls.bases if not (isinstance(b, ast.Name) and b.id == "object") and not is_abc(b, classes)]


ABC_NAMES = ("ABC", "ABCMeta", "abstractmethod", "abc")


def _abc_name(e: ast.expr, name: str, classes: dict | None) -> bool:
    """`name` or `abc.name`, not shadowed by a class of the unit (`structure` refuses any other
    rebinding of these names)."""
    if isinstance(e, ast.Name):
        return e.id == name and name not in (classes or {})
    return isinstance(e, ast.Attribute) and e.attr == name and isinstance(e.value, ast.Name) and e.value.id == "abc" \
        and "abc" not in (classes or {})


def is_abc(e: ast.expr, classes: dict | None = None) -> bool:
    """`ABC` or `abc.ABC`: the base of an abstract root, which gives it nothing to port."""
    return _abc_name(e, "ABC", classes)


def is_abcmeta(kw: ast.keyword, classes: dict | None = None) -> bool:
    """`metaclass=ABCMeta` (or `abc.ABCMeta`): the same as deriving from `ABC`."""
    return kw.arg == "metaclass" and _abc_name(kw.value, "ABCMeta", classes)


def is_abstractmethod(d: ast.expr, classes: dict | None = None) -> bool:
    return _abc_name(d, "abstractmethod", classes)


def abstract_decorated(fn: ast.FunctionDef, classes: dict | None = None) -> bool:
    """Decorated with `@abstractmethod` alone: another decorator may drop the mark, so a method
    with more than that one is judged as any decorated method."""
    return len(fn.decorator_list) == 1 and is_abstractmethod(fn.decorator_list[0], classes)


def abstract_root(name: str, classes: dict[str, ast.ClassDef]) -> bool:
    """Whether `name`'s root derives from `ABC` (or has `metaclass=ABCMeta`): then Python
    enforces `@abstractmethod`."""
    root = classes[chain(name, classes)[0]]
    return any(is_abc(b, classes) for b in root.bases) or any(is_abcmeta(k, classes) for k in root.keywords)


def abstract_methods(name: str, classes: dict[str, ast.ClassDef]) -> set[str]:
    """The `@abstractmethod`s `name` leaves unimplemented (none unless its root is abstract):
    Python refuses to build such a class, and no instance calls them."""
    if not abstract_root(name, classes):
        return set()
    out: set[str] = set()
    for c in chain(name, classes):
        for s in classes[c].body:
            if isinstance(s, ast.FunctionDef):
                if abstract_decorated(s, classes):
                    out.add(s.name)
                else:
                    out.discard(s.name)
    return out


def parent(cls: ast.ClassDef, classes: dict[str, ast.ClassDef]) -> str | None:
    """The class of the unit `cls` derives from, when it has exactly that one base."""
    bases = _base(cls, classes)
    if len(bases) == 1 and isinstance(bases[0], ast.Name) and bases[0].id in classes and bases[0].id != cls.name:
        return bases[0].id
    return None


def members(name: str, classes: dict[str, ast.ClassDef]) -> list[str]:
    """The hierarchy `name` belongs to: the classes of the unit linked to it through bases that
    are classes of the unit (several bases included, so a hierarchy a port cannot take is refused
    together), root first and each class before those below it; [] for a class with no base in
    the unit and no subclass (its base, if any, is from elsewhere)."""
    linked = {n: {b.id for b in _base(c, classes) if isinstance(b, ast.Name) and b.id in classes and b.id != n} for n, c in classes.items()}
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
        bases = _base(cls, classes)
        if len(bases) > 1:
            out[n].append((cls.lineno, "multiple inheritance", f"class {n}({', '.join(ast.unparse(b) for b in bases)}): a union case has one base"))
        elif bases and parent(cls, classes) is None:
            out[n].append((cls.lineno, "inheritance", f"class {n}({ast.unparse(bases[0])}): a base from outside the unit, which the port cannot carry"))
        if any(is_abc(b, classes) for b in cls.bases) and parent(cls, classes) is not None or \
                any(is_abcmeta(k, classes) for k in cls.keywords) and parent(cls, classes) is not None:
            out[n].append((cls.lineno, "inheritance", f"class {n}: ABC is the root's base, not a subclass's"))
        for stmt in cls.body:
            if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init_subclass__":
                out[n].append((stmt.lineno, "__init_subclass__", "runs for every subclass, callers' included: a union is closed"))
        # Python mangles `__x` with the class that writes it (`_Base__x`, `_Sub__x`): one class
        # made of several would key them wrongly, so private names wait for that to be modelled.
        for node in ast.walk(cls):
            name = node.attr if isinstance(node, ast.Attribute) else node.name if isinstance(node, ast.FunctionDef) else None
            if name and _private(name):
                out[n].append((node.lineno, f"private name {name}", "Python mangles it per class (`_Base__x`), which a class of a hierarchy "
                                                                    "does not model yet: name it without the leading `__`"))
                break
    if tree is not None:
        imported = {(n.module, a.name, a.asname or a.name) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        plain = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        # A name the import gives, bound again (a def, a class, an assignment, another import).
        bound: dict[str, int] = {}
        for node in ast.walk(tree):
            names_ = [node.name] if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else \
                [t.id for t in ast.walk(node) if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)] if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.With, ast.NamedExpr)) else \
                [a.asname or a.name.split(".")[0] for a in node.names] if isinstance(node, (ast.Import, ast.ImportFrom)) else []
            for x in names_:
                bound[x] = bound.get(x, 0) + 1
        rebound = {x for x in ABC_NAMES if bound.get(x, 0) > 1}
        if any(isinstance(n, ast.ImportFrom) and n.module != "abc" and any(a.name == "*" for a in n.names) for n in ast.walk(tree)):
            rebound |= set(ABC_NAMES)  # `from x import *` may bind any of them
        for n in names:  # `ABC`, `ABCMeta` and `abstractmethod` must be abc's, under their own names
            cls = classes[n]
            used = [b.id for b in cls.bases if is_abc(b, classes) and isinstance(b, ast.Name)] + \
                [k.value.id for k in cls.keywords if is_abcmeta(k, classes) and isinstance(k.value, ast.Name)] + \
                [d.id for s in cls.body if isinstance(s, ast.FunctionDef) for d in s.decorator_list if is_abstractmethod(d, classes) and isinstance(d, ast.Name)]
            dotted = [b for b in cls.bases if is_abc(b, classes) and isinstance(b, ast.Attribute)] + \
                [k for k in cls.keywords if is_abcmeta(k, classes) and isinstance(k.value, ast.Attribute)] + \
                [d for s in cls.body if isinstance(s, ast.FunctionDef) for d in s.decorator_list if is_abstractmethod(d, classes) and isinstance(d, ast.Attribute)]
            for u in sorted(set(used)):
                if ("abc", u, u) not in imported:
                    out[n].append((cls.lineno, f"abstract base {u}", f"`{u}` is not abc's (`from abc import {u}`)"))
            if dotted and "abc" not in plain:
                out[n].append((cls.lineno, "abstract base abc", "`abc.` is not the abc module (`import abc`)"))
            for u in sorted(set(used) | ({"abc"} if dotted else set())):
                if u in rebound:
                    out[n].append((cls.lineno, f"abstract base {u}", f"`{u}` is given another value in the unit: it may not be abc's"))
        mine = set(names)
        # Every value a name is given, in any scope (a tuple in a local, `kinds = (Lit, int)`), and
        # every parameter, whose value cannot be known here.
        values: dict[str, list[ast.expr]] = {}
        for stmt in ast.walk(tree):
            if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and getattr(stmt, "value", None) is not None:
                for t in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                    if isinstance(t, ast.Name):
                        values.setdefault(t.id, []).append(stmt.value)
        params = {a.arg for a in ast.walk(tree) if isinstance(a, ast.arg)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("isinstance", "issubclass") and len(node.args) == 2:
                spec = node.args[1]
                reached, todo = set(), [spec]
                while todo:  # the names it reaches, through the values they are given (`KINDS = (Lit, Add)`)
                    for x in ast.walk(todo.pop()):
                        if isinstance(x, ast.Name) and x.id not in reached:
                            reached.add(x.id)
                            if x.id in values and x.id not in classes:
                                todo += values[x.id]
                plain = isinstance(spec, ast.Name) or isinstance(spec, ast.Tuple) and all(isinstance(e, ast.Name) for e in spec.elts)
                named = {e.id for e in (spec.elts if isinstance(spec, ast.Tuple) else [spec]) if isinstance(e, ast.Name)} if plain else set()
                unknown = (reached & params) - set(classes)
                if (reached & mine or unknown) and not (plain and named <= mine) or reached & mine and unknown:
                    out[names[0]].append((node.lineno, f"{node.func.id}()", f"`{ast.unparse(node)}` mixes classes of the hierarchy with others, "
                                                                         "or names them through a value or a parameter (whose value a caller "
                                                                         "picks): name only its classes, as a tuple (docs/hierarchies.md)"))
    return out


def _private(name: str) -> bool:
    return name.startswith("__") and not name.endswith("__")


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
    if a.vararg or a.kwarg or any(isinstance(x, ast.Starred) for x in args) or any(k.arg is None for k in call.keywords):
        return "`*args` or `**kwargs`"
    if len(args) > len(params):
        return "more arguments than parameters"
    bound = {p.arg: x for p, x in zip(params, args)}
    keywords = {p.arg for p in params if p not in a.posonlyargs} | {p.arg for p in a.kwonlyargs}
    for k in call.keywords:
        if k.arg in bound or k.arg not in keywords:
            return f"the keyword `{k.arg}=` does not bind one parameter"
        bound[k.arg] = k.value
    defaults = dict(zip([p.arg for p in params][len(params) - len(a.defaults):], a.defaults))
    defaults.update({p.arg: d for p, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None})
    for p in [*params, *a.kwonlyargs]:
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


def _pure(e: ast.expr) -> bool:
    """Evaluating it twice, or later, gives the same value and does nothing else."""
    return not any(isinstance(n, (ast.Call, ast.Await, ast.NamedExpr, ast.Yield, ast.YieldFrom, ast.Lambda, ast.ListComp, ast.SetComp,
                                  ast.DictComp, ast.GeneratorExp, ast.List, ast.Dict, ast.Set, ast.Subscript, ast.Attribute)) for n in ast.walk(e))


def _init(name: str, classes: dict[str, ast.ClassDef], blocks: Blocks, seen: frozenset = frozenset()) -> ast.FunctionDef | None:
    """The `__init__` a `name` runs, with the base's inlined in place of its call; None when
    none up the chain defines one."""
    if name in seen:  # bases in a cycle: Python cannot define them anyway
        return None
    seen = seen | {name}
    own = next((s for s in classes[name].body if isinstance(s, ast.FunctionDef) and s.name == "__init__"), None)
    up = parent(classes[name], classes)
    if own is None:
        return _init(up, classes, blocks, seen) if up else None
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
    base = _init(up, classes, blocks, seen)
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
    taken = {n.id for n in ast.walk(own) if isinstance(n, ast.Name)} | {a.arg for a in ast.walk(own) if isinstance(a, ast.arg)}

    def fresh(n: str) -> str:
        new = f"_super_{up}_{n}"
        while new in taken:
            new += "_"
        taken.add(new)
        return new

    # An argument is put in place of its parameter only when that cannot change what is judged:
    # a name or a constant, or an expression free of calls and new containers used once. Any other
    # becomes a parameter of the flattened __init__ with the base parameter's annotation: the value
    # the base receives, judged by its hint as the base on its own is (an untyped one is checked
    # by record); the argument stays as a statement at the call, in the order Python evaluates
    # it, so every rule on __init__'s body (a method called, `self` escaping) still sees it.
    uses = {p: sum(isinstance(n, ast.Name) and n.id == p for n in ast.walk(base)) for p in bound}
    names: dict[str, ast.expr | str] = {base_self: selfname}
    first: list[ast.stmt] = []
    hints = {a.arg: a.annotation for a in [*base.args.posonlyargs, *base.args.args, *base.args.kwonlyargs]}
    order = [*call.args, *(k.value for k in call.keywords)]
    for p, arg in sorted(bound.items(), key=lambda kv: next((i for i, x in enumerate(order) if x is kv[1]), len(order))):
        if isinstance(arg, (ast.Name, ast.Constant)) or (_pure(arg) and uses[p] <= 1):
            names[p] = arg
        else:
            first.append(ast.Expr(copy.deepcopy(arg), lineno=call.lineno, col_offset=call.col_offset))
            local = fresh(p)
            own.args.kwonlyargs.append(ast.arg(local, copy.deepcopy(hints.get(p)), lineno=call.lineno, col_offset=call.col_offset))
            own.args.kw_defaults.append(None)
            names[p] = local
    names.update({n: fresh(n) for n in stored if n != base_self})
    body = first + [_Rename(names).visit(copy.deepcopy(s)) for s in base.body
                    if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str))]
    for stmt in body:  # reported at the call, the line of the class being judged
        for n in ast.walk(stmt):
            if hasattr(n, "lineno"):
                n.lineno = n.end_lineno = call.lineno
    own.body[where:where + 1] = body or [ast.copy_location(ast.Pass(), call)]
    return own


class _Super(ast.NodeTransformer):
    """`super().m(args)` and `Base.m(self, args)` as `self.m__Owner(args)`: the copy of the
    ancestor's method the port gives the class."""

    def __init__(self, selfname: str, defining: str, classes: dict[str, ast.ClassDef], wanted: dict, blocks: Blocks, taken: set[str]):
        self.selfname, self.defining, self.classes, self.wanted, self.blocks, self.taken = selfname, defining, classes, wanted, blocks, taken

    def visit_Lambda(self, node):  # `super()` with no arguments fails there: left for the magic-call rule
        return node

    def visit_GeneratorExp(self, node):
        return node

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
        target = _method(owner, method, self.classes)
        if abstract_decorated(target, self.classes) and abstract_root(owner, self.classes):
            self.blocks.append((node.lineno, f"super().{method}", f"{owner}.{method} is abstract: its body is a placeholder, not "
                                                                  "behaviour to port; compute the value in the subclass"))
            return node
        if f"{method}__{owner}" in self.taken:
            self.blocks.append((node.lineno, f"method {method}__{owner}", f"the name the port gives {owner}.{method} for `super()` is taken: rename the method"))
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
    defined_as: dict[str, set[str]] = {}
    for c in chain(name, classes):
        for stmt in classes[c].body:
            if isinstance(stmt, ast.FunctionDef):
                defined_as.setdefault(stmt.name, set()).add("method")
                if stmt.name != "__init__":
                    methods[stmt.name] = (c, stmt)
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)) and all(isinstance(t, ast.Name) for t in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])):
                for t in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                    defined_as.setdefault(t.id, set()).add("attribute")
                    if stmt.value is None and t.id in attrs:
                        continue  # `c: int` alone keeps the value an ancestor gives
                    one = ast.Assign([ast.Name(t.id, ast.Store())], stmt.value) if isinstance(stmt, ast.Assign) else stmt
                    attrs[t.id] = ast.copy_location(one, stmt)
            elif not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)) \
                    and not isinstance(stmt, ast.Pass):
                other.append(stmt)
    for n, kinds in defined_as.items():
        if kinds == {"method", "attribute"}:
            blocks.append((line, f"class attribute {n}", f"{n} is a method in one class of {name}'s chain and a value in another: "
                                                         "a struct member has one kind"))
    body: list[ast.stmt] = list(attrs.values())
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
            fn = _Super(selfname, owner, classes, wanted, blocks, set(methods)).visit(fn)
        body.append(fn)
        done.add(fn_name)

    unimplemented = abstract_methods(name, classes)
    for m, (owner, fn) in methods.items():
        if m not in unimplemented:  # no instance of the class can call it (docs/hierarchies.md)
            add(m, owner, fn)
    while set(wanted) - done:
        copy_name = sorted(set(wanted) - done)[0]
        owner, m = wanted[copy_name]
        add(copy_name, owner, _method(owner, m, classes))
    flat = ast.ClassDef(name=name, bases=[], keywords=[], body=body or [ast.Pass()], decorator_list=list(classes[name].decorator_list),
                        type_params=[])
    flat.lineno, flat.col_offset = line, classes[name].col_offset
    flat.keywords = list(classes[name].keywords)
    flat.copies = dict(wanted)  # copy name -> (the class that defines it, the method)
    flat.abstract = sorted(unimplemented)  # Python refuses to build the class
    return flat, blocks


def unassigned_reads(flat: ast.ClassDef, fields: list[str]) -> Blocks:
    """Fields a method reads that the class's `__init__` never assigns: inherited from a base
    whose `__init__` it does not call, so reading them raises AttributeError."""
    known = set(fields) | set(getattr(flat, "abstract", [])) | {s.name for s in flat.body if isinstance(s, ast.FunctionDef)} \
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
