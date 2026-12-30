"""What `bridge` needs to know about the unit's functions. Runs in the worker, next to the
original, never in the parent.

The rule for which functions can be bridged is `record`'s (`generate.check_recordable`): a
function `record` leaves out has nothing to check a port against, and separate copies of the
rule drift apart (a lesson from rust-anything).
"""

from __future__ import annotations

import ast
import inspect
import textwrap
import types
import typing

from mojo_anything import _classes_worker as cw
from mojo_anything import generate, mojo_types

MAX_PARAMS = 6  # PythonModuleBuilder.def_function takes at most six arguments


def _literal(value) -> str | None:
    """The source of a default value, if it reads back as the same value and type."""
    text = repr(value)
    try:
        back = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    return text if type(back) is type(value) and back == value else None


def mutated_params(fn) -> list[str]:
    """Parameters the body mutates in place (`xs.append`, `xs[i] = ...`, `xs.attr = ...`)."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return []
    params = set(inspect.signature(fn).parameters)
    found = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id in params and node.func.attr in generate.MUTATING_METHODS):
            found.add(node.func.value.id)
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, (ast.AugAssign, ast.AnnAssign)) else []
        if isinstance(node, ast.Delete):
            targets = node.targets
        for target in targets:
            if isinstance(target, (ast.Subscript, ast.Attribute)) and isinstance(target.value, ast.Name) and target.value.id in params:
                found.add(target.value.id)
    return sorted(found)


# Names renamed in the port, to be safe: Mojo keywords and removed keywords (most refused as a
# function or parameter name; analyze's MOJO_KEYWORDS and MOJO_PARAM_KEYWORDS are the ones
# checked against the compiler) and names the generated code uses. The bindings call by position
# and register each function under the original's name, so callers never see the rename.
MOJO_RESERVED = {"var", "ref", "imm", "read", "mut", "out", "deinit", "struct", "trait", "comptime", "fn", "let", "match", "case", "enum", "union", "guard",
                 "alias", "owned", "inout", "borrowed", "raises", "self", "Self", "std", "main", "port"}


def mojo_name(name: str) -> str:
    """The name a function, parameter, class, field or method of the original takes in Mojo."""
    return name + "_" if name in MOJO_RESERVED else name


class NoIndexType(generate.Unrecordable):
    """A value holding instances of graph classes in a way no one index type takes
    (docs/hierarchies.md, part 2): the arena's reason, not record's."""


def _mentions(hint, ids: dict[type, str]) -> bool:
    if hint in ids:
        return True
    return any(_mentions(a, ids) for a in typing.get_args(hint) if a is not Ellipsis)


def graph_type(hint, ids: dict[type, str]) -> str | None:
    """The Mojo type of a value hinted with a graph class (docs/hierarchies.md, part 2), whose
    instances the port holds as typed indices into the arena: `X` is `XId` (any class of X's
    hierarchy), `X | None` is `Optional[XId]`, `tuple[X, ...]` is `List[XId]` and `tuple[X | None,
    ...]` is `List[Optional[XId]]`. None for a hint that names no graph class; `Unrecordable` for
    one that does in any other way (two hierarchies, or a graph class with another type): no one
    index type takes it."""
    if not ids or hint is None or hint is inspect.Parameter.empty or not _mentions(hint, ids):
        return None
    unions = (typing.Union, types.UnionType)

    def one(h) -> str | None:
        if h in ids:
            return ids[h]
        if typing.get_origin(h) in unions:
            found = {ids.get(a) for a in typing.get_args(h)}
            return found.pop() if len(found) == 1 and None not in found else None
        return None

    def item(h) -> str | None:
        found = one(h)
        if found is None and typing.get_origin(h) in unions and type(None) in typing.get_args(h):
            rest = tuple(a for a in typing.get_args(h) if a is not type(None))
            inner = one(typing.Union[rest] if len(rest) > 1 else rest[0])
            found = f"Optional[{inner}]" if inner else None
        return found

    found = item(hint)
    args = typing.get_args(hint)
    if found is None and typing.get_origin(hint) is tuple and len(args) == 2 and args[1] is Ellipsis:
        inner = item(args[0])
        found = f"List[{inner}]" if inner else None
    if found is None:
        name = getattr(hint, "__name__", None) if not typing.get_args(hint) else None
        raise NoIndexType(
            f"{name or repr(hint).replace('typing.', '')}, which holds an instance of a class whose fields hold instances in a way no one index "
            "type takes: a class of one hierarchy, `X | None`, `tuple[X, ...]` or `tuple[X | None, ...]` (docs/hierarchies.md, part 2)")
    return found


def describe(fn, module, classes: dict[type, str] | None = None, *, method: bool = False, ids: dict[type, str] | None = None) -> dict:
    """The function's signature and the Mojo types its stub starts with. Raises
    `generate.Unrecordable` with the reason when it cannot be bridged. `classes`: the unit's
    ported classes and their struct names, for parameters and results that are instances.
    `method`: a method's or constructor's, whose bindings write nothing back, so a bytearray
    parameter stays PythonObject (a function's is a `mut List[UInt8]`). `ids`: the graph classes and
    their id types (`graph_type`): a parameter or result holding their instances takes those."""
    classes, ids = classes or {}, ids or {}
    generate.check_recordable(fn, module)
    sig = inspect.signature(fn)
    if len(sig.parameters) > MAX_PARAMS:
        raise generate.Unrecordable(f"takes {len(sig.parameters)} parameters; a Mojo extension function takes at most {MAX_PARAMS} for now")
    try:
        hints = typing.get_type_hints(fn)
    except Exception:  # noqa: BLE001 - unresolvable hints: treated as missing
        hints = {}
    params, bytearrays = [], set()
    instances = {name: classes[h] for name, h in hints.items() if h in classes and name != "return"}
    for name, h in hints.items():
        if name == "return":
            continue
        try:
            found = graph_type(h, ids)
        except generate.Unrecordable as e:
            raise NoIndexType(f"has a parameter {name}: {e}") from None
        if found is not None:
            instances[name] = found
    for p, shaped in zip(sig.parameters.values(), generate.params_of(fn, frozenset(instances))):
        # A default is never a bytearray (one would be shared by every call): that parameter
        # takes something else too, so it stays PythonObject.
        if shaped.shape == "bytearray" and not method and p.default is inspect.Parameter.empty:
            bytearrays.add(p.name)
        entry = {
            "name": p.name,
            "kind": {p.POSITIONAL_ONLY: "positional_only", p.KEYWORD_ONLY: "keyword"}.get(p.kind, "positional"),
            "mojo": instances.get(p.name) or ("List[UInt8]" if p.name in bytearrays else mojo_types.from_shape(shaped.shape)),
            "default": None,
        }
        # An array.array: PythonObject until the port declares `mut List[E]` with E its typecode's
        # element type (record finds the typecode in the real calls; bridge runs before it).
        # One with a default stays PythonObject (a method's is refused below).
        # What record refuses, refused here too, so analyze blocks it: a method's array (its
        # typecode cannot be learnt yet) and an array inside another parameter.
        # A memoryview the same way: PythonObject until the port declares `Span[E, _]`.
        if method and generate._holds_array(shaped.shape):
            raise generate.Unrecordable(generate.method_array_reason(p.name, shaped.shape))
        if shaped.shape not in generate.BUFFERS and generate._holds_array(shaped.shape):
            raise generate.Unrecordable(generate.nested_array_reason(p.name, shaped.shape))
        if shaped.shape == "array" and p.default is inspect.Parameter.empty:
            entry["array"] = True
        if shaped.shape == "memoryview" and p.default is inspect.Parameter.empty:
            entry["view"] = True
        if shaped.shape == "ndarray" and p.default is inspect.Parameter.empty:
            generate.hinted_dtype(hints.get(p.name))  # a hint of two dimensions: refused, as record does
            entry["ndarray"] = True
        if p.default is not inspect.Parameter.empty:
            entry["default"] = _literal(p.default)
            if entry["default"] is None:
                raise generate.Unrecordable(f"has a default for {p.name} that is not a plain literal ({p.default!r})")
        params.append(entry)
    returns = hints.get("return", inspect.Parameter.empty)
    try:
        graph_result = graph_type(returns, ids)
    except generate.Unrecordable as e:
        raise NoIndexType(f"returns {e}") from None
    try:
        if graph_result is not None:
            returns_mojo = graph_result
        elif returns in classes:
            returns_mojo = classes[returns]
        else:
            returns_mojo = mojo_types.from_shape(generate.shape_of(returns), is_return=True) if returns is not inspect.Parameter.empty else "PythonObject"
    except generate.Unrecordable:
        returns_mojo = "PythonObject"
    doc = (inspect.getdoc(fn) or "").strip().splitlines()
    return {
        "params": params,
        "returns": returns_mojo,
        # And every bytearray: only a `mut List[UInt8]` takes one, changed or not.
        "mutates": sorted(set(mutated_params(fn)) | bytearrays),
        "doc": doc[0] if doc else "",
        "signature": f"{fn.__name__}{sig}",
    }


BINARY_SPECIAL = {"__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__"} | {
    f"__{p}{op}__" for op in ("add", "sub", "mul", "truediv", "floordiv", "mod", "pow", "matmul", "lshift", "rshift", "and", "or", "xor")
    for p in ("", "r", "i")}


SPECIAL_RESULTS = {"__eq__": "Bool", "__ne__": "Bool", "__lt__": "Bool", "__le__": "Bool", "__gt__": "Bool", "__ge__": "Bool",
                   "__bool__": "Bool", "__contains__": "Bool", "__len__": "Int", "__hash__": "Int", "__index__": "Int",
                   "__repr__": "String", "__str__": "String"}


def describe_class(cls, module, classes: dict[type, str], ids: dict[type, str] | None = None) -> dict:
    """A class to port as a struct (docs/classes.md): its constructor's and methods' signatures
    (without `self`), the methods that return the instance itself, and its fields with the Mojo
    types `__init__`'s hints give them (PythonObject where none does: the port must choose)."""
    unbound = cw.blank(cls)
    init = vars(cls).get("__init__")
    out = {"init": describe(unbound.__init__, module, classes, method=True, ids=ids) if init is not None else
           {"params": [], "returns": "NoneType", "mutates": [], "doc": "", "signature": f"{cls.__name__}()"},
           "methods": {}, "fields": {}, "returns_self": [], "doc": (cls.__doc__ or "").strip().splitlines()[:1], "constants": {}}
    out["doc"] = out["doc"][0] if out["doc"] else ""
    if init is not None:
        out["init"]["doc"] = ((init.__doc__ or "").strip().splitlines() or [""])[0]
    for name, value in vars(cls).items():  # constants, as the original exposes them
        if not name.startswith("__") and not inspect.isroutine(value) and not isinstance(value, (staticmethod, classmethod, property)):
            literal = _literal(value)
            if literal is not None:
                out["constants"][name] = literal
    for name, member in vars(cls).items():
        if inspect.isfunction(member) and name != "__init__" and (not name.startswith("_") or (name.startswith("__") and name.endswith("__"))):
            out["methods"][name] = describe(getattr(unbound, name), module, classes, method=True, ids=ids)
            params = out["methods"][name]["params"]
            if name in BINARY_SPECIAL and params and params[0]["name"] == "other" and params[0]["mojo"] == "PythonObject":
                params[0]["mojo"] = classes[cls]  # recorded with instances; the shim hands back NotImplemented for others
            if out["methods"][name]["returns"] == "PythonObject" and name in SPECIAL_RESULTS:
                # What Python requires of it (or, for comparisons, what they nearly always give): a
                # recorded result of another type still differs, by type, in diff.
                out["methods"][name]["returns"] = SPECIAL_RESULTS[name]
            if _returns_self(member):
                out["returns_self"].append(name)
                out["methods"][name]["returns"] = "Self"
    if init is not None:
        try:
            hints = typing.get_type_hints(init)
        except Exception:  # noqa: BLE001
            hints = {}
        tree = ast.parse(textwrap.dedent(inspect.getsource(init)))
        fn = tree.body[0]
        selfname = fn.args.args[0].arg if fn.args.args else "self"
        for stmt in fn.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and getattr(stmt, "value", None) is not None:
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for t in targets:
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == selfname and t.attr not in out["fields"]:
                        out["fields"][_mangle(t.attr, cls.__name__)] = _field_type(stmt, hints, ids, t.attr)
    out["fields"] = [[name, t] for name, t in out["fields"].items()]  # a list: bridge.json sorts keys, and the order matters
    return out


def describe_hierarchy_class(cls, module, classes: dict[type, str], flat: ast.ClassDef, ids: dict[type, str] | None = None) -> dict:
    """A class of a hierarchy (docs/hierarchies.md), as `describe_class` describes a class on its
    own, with what it inherits: every method it has (`defined_in` names the class each comes
    from), the copies `super()` calls need (`copies`, each with the class that defines it), its
    fields as its flattened `__init__` assigns them, and its `base`."""
    unbound = cw.blank(cls)
    chain = list(reversed(cw.lineage(cls)))  # the root first (no `abc.ABC`)
    init_owner = next((c for c in reversed(chain) if "__init__" in vars(c)), None)
    out = {"init": describe(unbound.__init__, module, classes, method=True, ids=ids) if init_owner is not None else
           {"params": [], "returns": "NoneType", "mutates": [], "doc": "", "signature": f"{cls.__name__}()"},
           "methods": {}, "fields": {}, "returns_self": [], "doc": (cls.__doc__ or "").strip().splitlines()[:1] if "__doc__" in vars(cls) else [],
           "constants": {}, "defined_in": {}, "copies": {}}
    out["doc"] = out["doc"][0] if out["doc"] else ""
    if init_owner is not None:
        out["init"]["doc"] = ((vars(init_owner)["__init__"].__doc__ or "").strip().splitlines() or [""])[0]
    base = cw.bases(cls)
    out["base"] = base[0].__name__ if base else None
    for name, value in vars(cls).items():  # its own constants: the shim's class inherits the rest
        if not name.startswith("__") and not inspect.isroutine(value) and not isinstance(value, (staticmethod, classmethod, property)):
            literal = _literal(value)
            if literal is not None:
                out["constants"][name] = literal
    for owner in chain:
        for name, member in vars(owner).items():
            if inspect.isfunction(member) and name != "__init__" and (not name.startswith("_") or (name.startswith("__") and name.endswith("__"))):
                out["defined_in"][name] = owner.__name__
    for name in cw.abstract(cls):  # no instance of it can call one: not ported
        out["defined_in"].pop(name, None)
    if cw.abstract(cls):
        try:
            object.__new__(cls)
        except TypeError as e:  # Python's own words, which the shim repeats
            out["abstract"] = str(e)
    for name, owner_name in out["defined_in"].items():
        member = vars(next(c for c in chain if c.__name__ == owner_name))[name]
        out["methods"][name] = _method_info(out, name, member, getattr(unbound, name), cls, module, classes, ids)
    for copy_name, (owner_name, name) in sorted(flat.copies.items()):
        owner = next(c for c in chain if c.__name__ == owner_name)
        member = vars(owner)[name]
        info = describe(member.__get__(unbound, cls), module, classes, method=True, ids=ids)
        info["owner"], info["method"] = owner_name, name
        out["copies"][copy_name] = info
    init = next((stmt for stmt in flat.body if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init__"), None)
    if init is not None:
        hints = {}
        for c in chain:  # each `__init__`'s hints, a subclass's over its base's
            if "__init__" in vars(c):
                try:
                    hints.update(typing.get_type_hints(vars(c)["__init__"]))
                except Exception:  # noqa: BLE001
                    pass
        selfname = init.args.args[0].arg if init.args.args else "self"
        # A field a subclass's call gives a literal (`super().__init__("square")`) has the type
        # the base's own `__init__` gives it, from the parameter it is set from there.
        inherited: dict[str, str] = {}
        for c in chain:
            if "__init__" in vars(c):
                try:
                    own = ast.parse(textwrap.dedent(inspect.getsource(vars(c)["__init__"]))).body[0]
                    own_hints = typing.get_type_hints(vars(c)["__init__"])
                except Exception:  # noqa: BLE001
                    continue
                own_self = own.args.args[0].arg if own.args.args else "self"
                for stmt in own.body:
                    if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and getattr(stmt, "value", None) is not None:
                        for t in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == own_self:
                                found = _field_type(stmt, own_hints, ids, t.attr)
                                if found != "PythonObject":
                                    inherited.setdefault(t.attr, found)
        for stmt in init.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and getattr(stmt, "value", None) is not None:
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for t in targets:
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == selfname and t.attr not in out["fields"]:
                        found = _field_type(stmt, hints, ids, t.attr)
                        if found == "PythonObject" and t.attr in inherited and _literal_fits(stmt.value, inherited[t.attr]):
                            found = inherited[t.attr]
                        out["fields"][t.attr] = found
    out["fields"] = [[name, t] for name, t in out["fields"].items()]
    return out


def _method_info(out: dict, name: str, member, bound, cls, module, classes: dict[type, str], ids: dict[type, str] | None = None) -> dict:
    """A method's description, as `describe_class` gives it (an untyped `other` of a binary special
    method takes an instance; a special method's result the type Python requires; `Self` for one
    that returns the instance itself)."""
    info = describe(bound, module, classes, method=True, ids=ids)
    params = info["params"]
    if name in BINARY_SPECIAL and params and params[0]["name"] == "other" and params[0]["mojo"] == "PythonObject":
        params[0]["mojo"] = classes[cls]
    if info["returns"] == "PythonObject" and name in SPECIAL_RESULTS:
        info["returns"] = SPECIAL_RESULTS[name]
    if _returns_self(member):
        out["returns_self"].append(name)
        info["returns"] = "Self"
    return info


def _mangle(name: str, cls: str) -> str:
    return f"_{cls.lstrip('_')}{name}" if name.startswith("__") and not name.endswith("__") and cls.strip("_") else name


def _literal_fits(value: ast.expr, mojo: str) -> bool:
    """A literal whose own Python type is the one the Mojo type stands for (`"square"` for
    String): only then may a field set from it take the base's type."""
    own = {str: "String", bool: "Bool", int: "Int", float: "Float64"}
    return isinstance(value, ast.Constant) and own.get(type(value.value)) == mojo


def _field_type(stmt, hints: dict, ids: dict[type, str] | None = None, field: str = "") -> str:
    """The Mojo type of a field: from its annotation, or the hint of the parameter it is set from;
    a graph class's id type (`graph_type`) for a field holding its instances, given one or built
    there (`self.x = Lit(1)`)."""
    ids = ids or {}
    if isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Name):
        built = next((i for c, i in ids.items() if c.__name__ == stmt.value.func.id), None)
        if built is not None:
            return built
    if isinstance(stmt.value, ast.Name) and stmt.value.id in hints:
        try:
            found = graph_type(hints[stmt.value.id], ids)
        except generate.Unrecordable as e:
            raise NoIndexType(f"its field {field}: {e}") from None
        if found is not None:
            return found
    hint = None
    if isinstance(stmt, ast.AnnAssign):
        try:
            hint = eval(compile(ast.Expression(stmt.annotation), "<hint>", "eval"), {}, {"list": list, "dict": dict, "int": int, "float": float, "str": str, "bool": bool})
        except Exception:  # noqa: BLE001
            hint = None
    elif isinstance(stmt.value, ast.Name) and stmt.value.id in hints:
        hint = hints[stmt.value.id]
    if hint is None:
        return "PythonObject"
    try:
        return mojo_types.from_shape(generate.shape_of(hint))
    except generate.Unrecordable:
        return "PythonObject"


def _returns_self(fn) -> bool:
    """Every return of the method gives back `self` itself (and there is one)."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return False
    node = tree.body[0]
    selfname = node.args.args[0].arg if node.args.args else "self"
    returns = [n for n in ast.walk(node) if isinstance(n, ast.Return)]
    # ... and control cannot fall off the end (which would return None).
    ends = bool(node.body) and isinstance(node.body[-1], (ast.Return, ast.Raise))
    # ... and `self` is never bound to something else (`self = Other(...)`, a loop, a walrus).
    rebound = any(isinstance(n, ast.Name) and n.id == selfname and isinstance(n.ctx, (ast.Store, ast.Del))
                  or isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name == selfname
                  or isinstance(n, ast.MatchMapping) and n.rest == selfname for n in ast.walk(node))
    return bool(returns) and ends and not rebound and all(isinstance(r.value, ast.Name) and r.value.id == selfname for r in returns)
