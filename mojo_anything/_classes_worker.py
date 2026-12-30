"""Recording classes, inside the worker that runs the original (docs/classes.md, #64).

A class is recorded by sequences of calls: a constructor, then methods chosen at random, each a
case with the instance's state (its fields) before and after. Every state record sees is checked:
a field holds a deeply immutable value, or exactly a list, dict or set of them, so no caller can
hold a reference into the instance. A call that changes the class's attributes or the module's
globals is refused. record makes each method call again, in another process, on an instance
rebuilt from the recorded state (`rerun`): it must do the same, so the fields are the whole state.
"""

from __future__ import annotations

import abc
import array
import ast
import contextlib
import inspect
import io
import random
import sys
from typing import Any, get_type_hints

from mojo_anything import classes as class_rules
from mojo_anything import generate
from mojo_anything.cases import SELF, Obj, UnencodableValue, decode_value, encode_value, exception_type_name

SCALARS = (type(None), bool, int, float, complex, str, bytes)
BINARY = {"__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__", "__contains__"} | {
    f"__{p}{op}__" for op in ("add", "sub", "mul", "truediv", "floordiv", "mod", "pow", "matmul", "lshift", "rshift", "and", "or", "xor")
    for p in ("", "r", "i")}
STEPS = 8  # method calls per sequence, at most


class NotRecordable(Exception):
    """A class whose behavior a recording of its states cannot capture."""


class Unmatchable(NotRecordable):
    """A call that does what no port can match: on a fresh input (fuzz, gate's held-out draws) a
    difference, not an input to skip. Record skips the class, with the reason, as for any
    NotRecordable."""


class SharesRows(Unmatchable):
    """A call where the original shares what the port would copy: a list (`shared_rows`,
    `_shared_containers`, a row twice in a field) or an instance it was given (changed, or
    returned itself). On a fresh input (fuzz, gate's held-out draws) a difference, not an input
    to skip."""


def _immutable(value: Any) -> bool:
    if type(value) in SCALARS:
        return True
    if type(value) in (tuple, frozenset):
        return all(_immutable(v) for v in value)
    return False


def _rows(value: Any, seen: set[int], twice: list, level: int = 1) -> bool:
    """A list of lists of immutable values, at most three levels deep (`value` is the first),
    where the port's `List[List[List[T]]]` stops: what a list-of-lists field holds. A row seen
    before goes in `twice`: one object in the original, two in the port, which a recorded state
    cannot tell apart."""
    if type(value) is not list or not value or not all(type(v) is list for v in value):
        return False
    for row in value:
        if id(row) in seen:
            twice.append(row)
        seen.add(id(row))
        if not (all(_immutable(v) for v in row) or (level < 2 and _rows(row, seen, twice, level + 1))):
            return False
    return True


def field_kinds(cls: type, module) -> dict[str, str]:
    """analyze's kind of each field of `cls`, from the unit's source: record then holds every
    state to it. A class whose source cannot be read is not recorded."""
    import ast

    try:
        tree = ast.parse(inspect.getsource(module))
    except (OSError, TypeError, SyntaxError) as e:
        raise NotRecordable(f"its source cannot be read ({type(e).__name__}), so its fields cannot be judged") from None
    defs = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    if cls.__name__ not in defs:
        raise NotRecordable("it is not a class at the top level of the unit's source, so its fields cannot be judged")
    return dict(class_rules.plan_class(defs[cls.__name__], defs, tree, whole=False).kinds)


def lineage(cls: type) -> list[type]:
    """`cls.__mro__` without `object` and `abc.ABC`, which an abstract root (docs/hierarchies.md)
    derives from and which gives it nothing to port."""
    return [c for c in cls.__mro__ if c not in (object, abc.ABC)]


def bases(cls: type) -> list[type]:
    """`cls.__bases__` without `object` and `abc.ABC`."""
    return [b for b in cls.__bases__ if b not in (object, abc.ABC)]


def abstract(cls: type) -> list[str]:
    """The abstract methods `cls` leaves unimplemented (an `abc.ABC` hierarchy): Python refuses
    to build such a class."""
    return sorted(getattr(cls, "__abstractmethods__", ()))


def blank(cls: type) -> Any:
    """An instance of `cls` that no `__init__` ran on, to read its methods' signatures from; an
    abstract class's too, which Python would refuse to build."""
    saved = getattr(cls, "__abstractmethods__", frozenset())
    if not saved:
        return object.__new__(cls)
    cls.__abstractmethods__ = frozenset()
    try:
        return object.__new__(cls)
    finally:
        cls.__abstractmethods__ = saved


def members(cls: type) -> dict[str, Any]:
    """What `cls` defines and inherits from the classes of a hierarchy (docs/hierarchies.md), as
    `vars` of one class: a base's names first, a subclass's override in place. The abstract
    methods it leaves unimplemented are not among them: no instance of it can call one."""
    out: dict[str, Any] = {}
    for c in reversed(lineage(cls)):
        out.update(vars(c))
    for name in abstract(cls):
        out.pop(name, None)
    return out


def unit_base(cls: type) -> type | None:
    """The class of the unit `cls` derives from (docs/hierarchies.md), or None for a class on its own."""
    found = bases(cls)
    return found[0] if len(found) == 1 and found[0].__module__ == cls.__module__ else None


def family(cls: type) -> list[type]:
    """`cls` and every class below it, in the order they were defined below each other."""
    out, todo = [], [cls]
    while todo:
        c = todo.pop(0)
        if c not in out:
            out.append(c)
            todo += c.__subclasses__()
    return out


def in_hierarchy(cls: type) -> bool:
    return unit_base(cls) is not None or bool(cls.__subclasses__())


def typed_only(cls: type) -> bool:
    """Whether every parameter of every method of `cls` has a hint the generator draws from
    (never the mixed values, lists among them, it draws for an untyped or `Any` parameter): then
    a scalar field holding a mutable value came from the class's own code, not from a draw."""
    for name, member in members(cls).items():
        if not inspect.isfunction(member):
            continue
        try:
            hints = get_type_hints(member)
        except Exception:  # noqa: BLE001 - unresolvable hints: not known to be typed
            return False
        instances = {n for _, n, _ in _instance_params(cls, name)}  # built with $new, never drawn
        for p in list(inspect.signature(member).parameters.values())[1:]:
            if p.name in instances:
                continue
            if p.name not in hints:
                return False
            try:
                if "unknown" in repr(generate.shape_of(hints[p.name])):
                    return False
            except generate.Unrecordable:  # a hint record cannot draw: not known to be typed
                return False
    return True


def check_field(cls: type, name: str, value: Any, kind: str | None = None, rows: set[int] | None = None, typed: bool = False) -> None:
    """A field holds a deeply immutable value, exactly a list, dict or set of them, or a list of
    such lists (`_rows`); one analyze judged a scalar or untyped field (not a container) holds an
    immutable value only. `typed` (`typed_only`): a scalar field breaking that is the class's own
    doing, which no port can match; otherwise it may be a draw's, and the input is skipped."""
    if _immutable(value):
        return
    if kind in ("scalar", "untyped"):
        raise (Unmatchable if kind == "scalar" and typed else NotRecordable)(f"field {name} of a {cls.__name__} held {_describe(value)}: analyze judged it to hold an immutable value "
                            "(its annotation or its source says so), and a port relies on that")
    if type(value) in (list, set) and all(_immutable(v) for v in value):
        if type(value) is list and rows is not None:  # a flat list may be a row of another field
            if id(value) in rows:
                raise SharesRows(f"field {name} of a {cls.__name__} held {_describe(value)}, also a row of another field: "
                                 "the port would hold two lists")
            rows.add(id(value))
        return
    twice: list = []
    if _rows(value, rows if rows is not None else set(), twice):  # rows: those of the other fields too
        if twice:
            raise SharesRows(f"field {name} of a {cls.__name__} held {_describe(value)}, a row of it twice or also in another field: "
                             "a list of such lists holds no row twice, since the port would hold two")
        return
    if type(value) is dict and all(_immutable(k) and _immutable(v) for k, v in value.items()):
        return
    raise NotRecordable(f"field {name} of a {cls.__name__} held {_describe(value)}: a field holds an immutable value, "
                        "a list, dict or set of them, or a list of such lists, three levels at most (a caller could share anything else "
                        "with the instance, and a port's type stops at List[List[List[T]]])")


def _describe(value: Any) -> str:
    text = repr(value)
    return f"a {type(value).__qualname__} ({text if len(text) <= 60 else text[:57] + '...'})"


class Classes:
    """The classes being recorded: their qualified names and fields, to turn instances into values
    (`Obj`) and back."""

    def __init__(self, module):
        self.module = module
        self.fields: dict[type, list[str] | None] = {}  # None until a first instance shows them
        self.kinds: dict[type, dict[str, str]] = {}  # analyze's kind of each field: scalar, untyped, container, instance
        self.typed: dict[type, bool] = {}  # typed_only, per class

    def register(self, cls: type) -> None:
        self.fields.setdefault(cls, None)
        if cls not in self.kinds:
            typed = typed_only(cls)  # before kinds: a failure leaves the class unregistered, not half
            self.kinds[cls] = field_kinds(cls, self.module)
            self.typed[cls] = typed

    def qualname(self, cls: type) -> str:
        return f"{self.module.__name__}.{cls.__qualname__}"

    def by_qualname(self, qualname: str) -> type:
        for cls in self.fields:
            if self.qualname(cls) == qualname:
                return cls
        raise NotRecordable(f"an instance of {qualname}, which is not recorded")

    def state(self, obj: Any) -> dict[str, Any]:
        cls = type(obj)
        names = list(vars(obj))
        if self.fields.get(cls) is None:
            self.fields[cls] = names
        if set(names) != set(self.fields[cls]):
            raise Unmatchable(f"a {cls.__name__} has fields {sorted(names)}, another had {sorted(self.fields[cls])}: every instance has the same fields")
        if in_hierarchy(cls) and (names != self.fields[cls] or (set(self.kinds.get(cls, {})) == set(names) and names != list(self.kinds[cls]))):
            # A union case's struct has its fields in one order, analyze's: the order `vars` has.
            expected = self.fields[cls] if names != self.fields[cls] else list(self.kinds[cls])
            raise Unmatchable(f"a {cls.__name__} has its fields in the order {names}, not {expected}: "
                              "a class of a hierarchy assigns them in one order (docs/hierarchies.md)")
        rows: set[int] = set()  # no row in two places, in one field or two
        for name in names:
            check_field(cls, name, vars(obj)[name], self.kinds.get(cls, {}).get(name), rows, self.typed.get(cls, False))
        # A snapshot, in the class's first order: the instance's own containers change later.
        return _fresh({name: vars(obj)[name] for name in self.fields[cls]})

    def to_value(self, value: Any, me: Any = None, top: bool = True) -> Any:
        """A recordable value: instances of recorded classes as `Obj`, `self` itself as `SELF` (only
        as a whole result). An instance inside another value, or one of its field's containers
        handed out, is refused: a port would hand out a copy."""
        if me is not None and value is me:
            if top:
                return SELF
            raise Unmatchable("a method hands its instance out inside another value")
        if me is not None and type(value) in (list, dict, set) and any(value is v for v in vars(me).values()):
            raise Unmatchable("a method hands out one of its fields' containers itself")
        if type(value) in self.fields:
            return Obj.of(self.qualname(type(value)), self.state(value))
        if isinstance(value, list):
            return [self.to_value(v, me, False) for v in value]
        if isinstance(value, tuple):
            return tuple(self.to_value(v, me, False) for v in value)
        if isinstance(value, dict):
            return {self.to_value(k, me, False): self.to_value(v, me, False) for k, v in value.items()}
        return value

    def from_value(self, value: Any) -> Any:
        """An instance rebuilt from its fields, without calling __init__ (and values inside)."""
        if isinstance(value, Obj):
            return self.rebuild(self.by_qualname(value.qualname), value.state())
        if isinstance(value, list):
            return [self.from_value(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self.from_value(v) for v in value)
        if isinstance(value, dict):
            return {self.from_value(k): self.from_value(v) for k, v in value.items()}
        return value

    @staticmethod
    def rebuild(cls: type, state: dict[str, Any]) -> Any:
        obj = object.__new__(cls)
        for name, value in state.items():
            object.__setattr__(obj, name, value)
        return obj


def recordable_class(cls: type, module) -> None:
    """The runtime half of analyze's rules (docs/classes.md): a plain class, or one of a closed
    single-inheritance hierarchy of the unit (docs/hierarchies.md), whose methods, its own and
    those it inherits, pass the rule a function gets."""
    if (bases(cls) or abc.ABC in cls.__bases__ and not in_hierarchy(cls)) and unit_base(cls) is None:
        raise NotRecordable(f"has bases {[b.__name__ for b in cls.__bases__]}: inheritance is not ported")
    # Closed: once the unit is imported, every class below it is a class of the unit's own source
    # (a caller's subclass would be a case the union does not have). A subclass defined only in
    # the unit's tests is not seen here: the shim refuses it when it is defined.
    source: set[str] = set()
    if in_hierarchy(cls):
        try:
            source = {n.name for n in ast.parse(inspect.getsource(module)).body if isinstance(n, ast.ClassDef)}
        except (OSError, TypeError, SyntaxError) as e:
            raise NotRecordable(f"its source cannot be read ({type(e).__name__}), so its hierarchy cannot be judged") from None
    for sub in family(cls)[1:]:
        if sub.__module__ != module.__name__ or getattr(module, sub.__name__, None) is not sub or sub.__name__ not in source:
            raise NotRecordable(f"is subclassed by {sub.__module__}.{sub.__qualname__}, outside the unit's classes: a hierarchy must be closed")
    if any("__slots__" in vars(c) for c in lineage(cls)):
        raise NotRecordable("has __slots__")
    for name, member in members(cls).items():
        if isinstance(member, (staticmethod, classmethod, property)):
            raise NotRecordable(f"{name} is a {type(member).__name__}: not in this version")
        if inspect.isfunction(member):
            try:
                generate.check_recordable(member, module)
            except generate.Unrecordable as e:
                raise NotRecordable(f"{name} {e}") from None


def methods_of(cls: type) -> list[str]:
    """The methods callers use: public ones and special ones, not __init__ nor private helpers."""
    return [n for n, m in members(cls).items() if inspect.isfunction(m) and n != "__init__" and (not n.startswith("_") or (n.startswith("__") and n.endswith("__")))]


def plan(cls: type, count: int, seed: int) -> dict:
    """Sequences of encoded calls: a constructor, then up to STEPS methods. Arguments of a
    parameter hinted with the class, or `other` of a binary special method, are instances made
    by a constructor call of the plan."""
    rng = random.Random(seed)
    unbound = blank(cls)
    for name in ["__init__", *methods_of(cls)] if "__init__" in members(cls) else methods_of(cls):
        try:
            params = generate.params_of(getattr(unbound, name), frozenset(n for _, n, _ in _instance_params(cls, name)))
        except generate.Unrecordable:  # refused below, with its own reason
            continue
        for p in params:
            if generate._holds_array(p.shape):
                raise generate.Unrecordable(generate.method_array_reason(p.name, p.shape))
    ctor = generate.calls_for(unbound.__init__, max(count, 1), seed) if "__init__" in members(cls) else [([], {})] * max(count, 1)
    methods = methods_of(cls)
    instance_params = {m: _instance_params(cls, m) for m in methods}
    per_method = {m: generate.calls_for(getattr(unbound, m), max(count, 1), seed + k + 1, frozenset(n for _, n, _ in instance_params[m]))
                  for k, m in enumerate(methods)}
    partners: dict[type, list] = {cls: ctor}
    # A parameter hinted with a base takes an instance of any class of its hierarchy
    # (docs/hierarchies.md), each built by its own constructor.
    for params in instance_params.values():
        for _, _, hinted in params:
            for other in family(hinted):
                if other not in partners and not abstract(other):  # an abstract class has no instances
                    partners[other] = generate.calls_for(blank(other).__init__, max(count, 1), seed) if "__init__" in members(other) else [([], {})]
    sequences = []
    for i in range(max(1, count // 4)):
        steps = []
        for _ in range(rng.randint(0, STEPS) if methods else 0):
            m = rng.choice(methods)
            args, kwargs = rng.choice(per_method[m])
            args = list(args)
            for index, name, hinted in instance_params[m]:
                kinds = family(hinted)
                other = rng.choice(kinds) if len(kinds) > 1 else hinted  # a class on its own draws as before
                partner = rng.choice(partners[other])
                value = {"$new": [other.__name__, [encode_value(a) for a in partner[0]], {k: encode_value(v) for k, v in partner[1].items()}]}
                if index < len(args):
                    args[index] = value
                elif name in kwargs:
                    kwargs[name] = value
            steps.append([m, [a if isinstance(a, dict) and "$new" in a else encode_value(a) for a in args],
                          {k: v if isinstance(v, dict) and "$new" in v else encode_value(v) for k, v in kwargs.items()}])
        a, k = ctor[i % len(ctor)]
        sequences.append({"cls": cls.__name__, "init": [[encode_value(x) for x in a], {n: encode_value(v) for n, v in k.items()}],
                          "steps": [] if abstract(cls) else steps})  # an abstract class: its constructor raises
    return {"sequences": sequences[:2] if abstract(cls) else sequences, "abstract": abstract(cls)}


def _instance_params(cls: type, method: str) -> list[tuple[int, str, type]]:
    """Parameters that take an instance of a class of the unit: (index, name, class)."""
    fn = members(cls)[method]
    params = list(inspect.signature(fn).parameters.values())[1:]
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}
    module_classes = {c for c in vars(sys.modules[cls.__module__]).values() if inspect.isclass(c) and c.__module__ == cls.__module__}
    out = []
    for index, p in enumerate(params):
        hint = hints.get(p.name)
        named = [c for c in [hint, *getattr(hint, "__args__", ())] if c in module_classes]
        if named:
            out.append((index, p.name, named[0]))
        elif method in BINARY and index == 0 and p.name == "other":
            # Any class of its hierarchy (`Lit == Add`), so a dispatch that tells them apart is tested.
            top = cls
            while unit_base(top) is not None:
                top = unit_base(top)
            out.append((index, p.name, top))
    return out


def run(module, classes: Classes, seq: dict) -> list[dict]:
    """Run one sequence: the case lines (without `src`), the constructor's first. Raises
    NotRecordable when a state breaks a rule or the fields are not the whole state."""
    cls = getattr(module, seq["cls"])
    classes.register(cls)
    init_args, init_kwargs = seq["init"]
    lines = []
    try:
        line, obj = _call(classes, cls, None, "__init__", init_args, init_kwargs)
    except NotRecordable as e:
        e.fn = f"{cls.__name__}.__init__"
        raise
    lines.append(line)
    if obj is None:
        return lines
    for method, args, kwargs in seq["steps"]:
        if method not in methods_of(cls):
            e = NotRecordable(f"{cls.__name__}.{method} is not a method record calls")
            e.fn = f"{cls.__name__}.{method}"
            raise e
        try:
            before = classes.state(obj)
            line, _ = _call(classes, cls, obj, method, args, kwargs, before)
        except _NoPartner:
            continue  # an instance argument the plan could not build: the step is left out
        except NotRecordable as e:  # the step that broke a rule: what fuzz counts it against
            e.fn = f"{cls.__name__}.{method}"
            raise
        lines.append(line)
    return lines


def rerun(module, classes: Classes, cls_name: str, method: str, state_enc: dict, args: list, kwargs: dict) -> dict:
    """One method call on an instance rebuilt from a recorded state (in a process of its own, so
    its effects cannot reach the recorded run)."""
    cls = getattr(module, cls_name)
    classes.register(cls)
    state = {k: decode_value(v) for k, v in state_enc.items()}
    line, _ = _call(classes, cls, classes.rebuild(cls, state), method, args, kwargs, state)
    return line


class _NoPartner(Exception):
    """A constructor call meant to build an instance argument raised."""


def world(cls: type, module) -> str:
    """The class's attributes and the module's globals that are data, as text: a call that changes
    them keeps state the fields do not hold."""
    out = []
    for where, names in (("class attribute", members(cls)), ("module global", vars(module))):
        for name, value in names.items():
            if name.startswith("__") or inspect.isroutine(value) or inspect.isclass(value) or inspect.ismodule(value) \
                    or isinstance(value, (staticmethod, classmethod, property)):
                continue
            try:
                text = repr(encode_value(value))
            except UnencodableValue:
                text = f"<{type(value).__qualname__} {id(value)}>"
            out.append(f"{where} {name}={text}")
    return "\n".join(out)


def _fresh(state: dict) -> dict:
    return {k: decode_value(encode_value(v)) for k, v in state.items()}


def _decode_args(classes: Classes, cls: type, args_enc: list, kwargs_enc: dict) -> tuple[list, dict]:
    def one(v):
        if isinstance(v, dict) and "$new" in v:
            name, a, k = v["$new"]
            other = getattr(sys.modules[cls.__module__], name)
            classes.register(other)
            try:
                return other(*[decode_value(x) for x in a], **{n: decode_value(x) for n, x in k.items()})
            except Exception:  # noqa: BLE001 - never pass something the plan did not mean
                raise _NoPartner from None
        return classes.from_value(decode_value(v))
    return [one(a) for a in args_enc], {k: one(v) for k, v in kwargs_enc.items()}


def _call(classes: Classes, cls: type, obj: Any, method: str, args_enc: list, kwargs_enc: dict, before: dict | None = None,
          opened=None) -> tuple[dict, Any]:
    args, kwargs = _decode_args(classes, cls, args_enc, kwargs_enc)
    module = sys.modules[cls.__module__]
    world_before = world(cls, module)
    out = io.StringIO()
    fn = f"{cls.__name__}.{method}"
    try:
        enc_args = [encode_value(classes.to_value(a)) for a in args]
        enc_kwargs = {k: encode_value(classes.to_value(v)) for k, v in kwargs.items()}
    except UnencodableValue as e:
        raise NotRecordable(f"{fn}: an argument record cannot hold: {e}") from None
    line: dict[str, Any] = {"fn": fn, "args": enc_args, "kwargs": enc_kwargs}
    if before is not None:
        line["self"] = {k: encode_value(v) for k, v in before.items()}
    built = None
    opened = opened or _OPENED
    opened.paths, opened.imports = set(), set()
    try:
        with contextlib.redirect_stdout(out):
            opened.active = True
            try:
                if obj is None:
                    built = cls(*args, **kwargs)
                    result = None
                else:
                    result = getattr(obj, method)(*args, **kwargs)
            finally:
                opened.active = False
    except BaseException as e:  # noqa: BLE001 - SystemExit and KeyboardInterrupt are behavior too, as for functions
        line["err"] = {"type": exception_type_name(e), "message": str(e)}
    else:
        given = [v for v in _instances(classes, [*args, *kwargs.values()]) if v is not obj]
        if any(v is g for v in _instances(classes, [result]) for g in given):
            raise SharesRows(f"{fn} returns an instance it was given, itself: a port gets a copy of it, so the caller would hold another object")
        try:
            line["ok"] = encode_value(classes.to_value(result, me=obj))
        except UnencodableValue as e:
            raise NotRecordable(f"{fn} returned a value record cannot hold: {e}") from None
    line["stdout"] = out.getvalue()
    try:
        line["args_after"] = [encode_value(classes.to_value(a)) for a in args]
        line["kwargs_after"] = {k: encode_value(classes.to_value(v)) for k, v in kwargs.items()}
    except UnencodableValue as e:
        raise NotRecordable(f"{fn} left an argument record cannot hold: {e}") from None
    for value, before_v, after_v in zip([*args, *kwargs.values()], [*enc_args, *enc_kwargs.values()],
                                        [*line["args_after"], *line["kwargs_after"].values()]):
        if _instances(classes, [value]) and before_v != after_v:
            raise SharesRows(f"{fn} changes an instance passed to it: a port gets a copy of it, so the change would not reach the caller")
    shared = _shared_containers(classes, obj if obj is not None else built, [*args, *kwargs.values()], result if "err" not in line else None)
    if shared:
        raise SharesRows(f"{fn}: {shared}: a port holds its own copies, so the two would come apart")
    shared = shared_rows(result, copied_args(getattr(obj, method), args, kwargs) if obj is not None else []) if "err" not in line else None
    if shared:
        raise SharesRows(f"{fn} {shared}")
    if obj is not None:  # a method: the state after, also when it raised
        line["self_after"] = {k: encode_value(v) for k, v in classes.state(obj).items()}
    elif "err" not in line:  # a constructor that returned
        line["self_after"] = {k: encode_value(v) for k, v in classes.state(built).items()}
    if world(cls, module) != world_before:
        raise Unmatchable(f"{fn} changes a class attribute or a module global (a cache counts): state outside the fields, "
                          "which are all mojo-anything compares, so it cannot be ported as is")
    line["_opened"] = sorted(opened.paths)
    line["_absent"] = sorted(name for name in opened.imports if name not in sys.modules)
    return line, built


def _lists_in(value, out: list, depth: int = 0, dicts: bool = False, bytearrays: bool = False) -> list:
    """(id, depth) of every list inside `value`, `value` itself at depth 0, tuples entered too,
    with `dicts` a dict's values (a result: a port builds the dict from its own lists), and with
    `bytearrays` every bytearray and array.array too."""
    if type(value) is list or bytearrays and type(value) in (bytearray, array.array):
        out.append((id(value), depth))
    if depth < 64:
        if isinstance(value, (list, tuple)):
            for v in value:
                _lists_in(v, out, depth + 1, dicts, bytearrays)
        elif dicts and type(value) is dict:
            for v in value.values():
                _lists_in(v, out, depth + 1, dicts, bytearrays)
    return out


_CONVERTED: dict = {}  # function -> names of its parameters bridge converts to a Mojo list (a bytearray's too)


def copied_args(fn, args: list, kwargs: dict) -> list:
    """The lists and bytearrays a bridged port gets as copies: those whose parameter bridge
    converts to a Mojo `List[...]` (from its hint, as `describe` gives it; a bytes is immutable, so
    its copy is never seen). Others (untyped, a dict, a set, a list bridge keeps as `PythonObject`)
    reach the port as the caller's own objects."""
    func = getattr(fn, "__func__", fn)
    if func not in _CONVERTED:
        from mojo_anything import describe

        module = sys.modules[func.__module__]
        # The unit's classes, as bridge gives them to describe: an instance parameter is a struct.
        classes = {v: n for n, v in vars(module).items() if inspect.isclass(v) and v.__module__ == module.__name__}
        try:
            params = describe.describe(func, module, classes, method=func is not fn)["params"]
            # An array.array is a `mut List[E]` once the port declares it so: taken as a copy too. A
            # memoryview is a `Span[E, _]`: whatever the port returns of it is a new value.
            _CONVERTED[func] = {p["name"] for p in params if p["mojo"].startswith("List[") or p.get("array") or p.get("view") or p.get("ndarray")}
        except generate.Unrecordable:  # bridge does not bridge it either: there is no port of it
            _CONVERTED[func] = set()
    if not _CONVERTED[func]:
        return []
    try:
        bound = inspect.signature(fn).bind(*args, **kwargs)
    except TypeError:
        return []
    return [v for name, v in bound.arguments.items() if name in _CONVERTED[func] and type(v) is not bytes]


def shared_rows(result, copied: list = ()) -> str | None:
    """Why a list inside the result is one object the port would make two of: a row that appears
    twice; or the result is, or holds, a list argument the port gets as a copy (`copied_args`), or
    a row of one, so it returns a copy too. An argument the port gets as the caller's own object
    (`PythonObject`) may be returned, whole or inside another value: the port shares it too. The
    value a recording keeps cannot tell; the caller who changes it later can."""
    shared = [v for v in copied if type(v).__name__ == "ndarray" and type(v).__module__ == "numpy"]
    if shared:  # a NumPy array argument: any result object over its memory (itself, a slice, its base)
        numpy = sys.modules["numpy"]
        for v in _objects_in(result, set()):
            if type(v) in (bytearray, array.array, memoryview) or (type(v).__name__ == "ndarray" and type(v).__module__ == "numpy"):
                if any(numpy.may_share_memory(v, a) for a in shared):
                    return ("returned its NumPy array argument, an array over the same memory or the object behind it, in its result: "
                            "the port reads it as a `Span[E, _]` and returns a new value, so a caller who changes the memory would not see it there")
    memories = {id(_memory_of(v)) for v in copied if type(v) is memoryview}
    if memories and any(id(_memory_of(v) if type(v) is memoryview else v) in memories
                        for v in _objects_in(result, set()) if type(v) is not bytes):  # a bytes is immutable: sharing it is not seen
        return ("returned its memoryview argument, a view over the same memory or the object behind it, in its result: the "
                "port reads it as a `Span[E, _]` and returns a new value, so a caller who changes the memory would not see it there")
    if type(result) in (list, bytearray, array.array) and any(result is v for v in copied):
        return (f"returned its {type(result).__name__} argument itself: the port gets a copy of it (a List; an array.array too, once declared one) and returns that, so a caller who "
                "changes one would not see it in the other")
    inside = [i for i, depth in _lists_in(result, [], dicts=True) if depth > 0]
    if len(inside) != len(set(inside)):  # not a bytearray: one inside a result is never converted
        return "returned the same list twice inside its result: the port would return two lists"
    rows = {i for v in copied for i, depth in _lists_in(v, []) if depth > 0}
    top = {id(v) for v in copied if type(v) in (list, bytearray, array.array)}
    if {i for i, depth in _lists_in(result, [], dicts=True, bytearrays=True) if depth > 0} & top:
        return "returned one of its list, bytearray or array arguments inside its result: the port would return a copy"
    if set(inside) & rows or (type(result) is list and id(result) in rows):
        return "returned a list that is also inside an argument: the port would return a copy"
    return None


def _memory_of(view: memoryview):
    """The object a memoryview's memory belongs to (itself, released)."""
    try:
        return view.obj
    except ValueError:
        return view


def _objects_in(value, seen: set) -> list:
    """`value` and the objects in its lists, tuples and dict values, at any depth."""
    if isinstance(value, (list, tuple, dict)) and id(value) not in seen:
        seen.add(id(value))
        return [value] + [v for item in (value.values() if isinstance(value, dict) else value) for v in _objects_in(item, seen)]
    return [value]


def _containers(classes: Classes, values, out: dict) -> dict:
    """The lists, dicts and sets in `values` at any depth, by id, without entering instances of
    recorded classes (their fields are theirs)."""
    for v in values:
        if type(v) in classes.fields:
            continue
        if type(v) in (list, dict, set):
            if id(v) in out:
                continue
            out[id(v)] = v
        if isinstance(v, (list, tuple, set, frozenset)):
            _containers(classes, v, out)
        elif isinstance(v, dict):
            _containers(classes, [*v.keys(), *v.values()], out)
    return out


def _shared_containers(classes: Classes, obj, given: list, result) -> str | None:
    """Why a container is held by two of: the instance's fields, a given instance's fields, the
    arguments and the result; None when none is. analyze judges this from source; this sees it
    in every recorded call, whatever the source hides (an annotation, an alias)."""
    mine = _containers(classes, list(vars(obj).values()), {}) if obj is not None and type(obj) in classes.fields else {}
    theirs: dict = {}
    seen: set[int] = set()
    for other in _instances(classes, [*given, result]):  # instances given, and instances in the result
        if other is obj or id(other) in seen:
            continue
        seen.add(id(other))
        held = _containers(classes, list(vars(other).values()), {})
        if held.keys() & theirs.keys():
            return "two instances hold the same list, dict or set"
        theirs.update(held)
    outside = _containers(classes, [*given, result], {})
    if mine.keys() & outside.keys():
        return "a field holds a list, dict or set that is also an argument or the result"
    if mine.keys() & theirs.keys():
        return "a field holds a list, dict or set of another instance"
    if theirs.keys() & outside.keys():
        return "the result holds a list, dict or set of an instance it was given"
    return None


def _instances(classes: Classes, values) -> list:
    """The instances of recorded classes in `values`, at any depth."""
    out = []
    for v in values:
        if type(v) in classes.fields:
            out.append(v)
        elif isinstance(v, (list, tuple, set, frozenset)):
            out += _instances(classes, v)
        elif isinstance(v, dict):
            out += _instances(classes, [*v.keys(), *v.values()])
    return out


class _NoOpened:
    active, paths, imports = False, set(), set()


_OPENED = _NoOpened()  # replaced by the worker's audit-hook tracker (_worker.Opened)
