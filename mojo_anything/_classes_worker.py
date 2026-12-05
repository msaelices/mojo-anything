"""Recording classes, inside the worker that runs the original (docs/classes.md, #64).

A class is recorded by sequences of calls: a constructor, then methods chosen at random, each a
case with the instance's state (its fields) before and after. Every state record sees is checked:
a field holds a deeply immutable value, or exactly a list, dict or set of them, so no caller can
hold a reference into the instance. Each method call is made again on an instance rebuilt from
the recorded state, and must do the same: the fields are the whole state.
"""

from __future__ import annotations

import contextlib
import inspect
import io
import random
from typing import Any, get_type_hints

from mojo_anything import generate
from mojo_anything.cases import SELF, Obj, UnencodableValue, decode_value, encode_value, exception_type_name

SCALARS = (type(None), bool, int, float, complex, str, bytes)
BINARY = {"__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__", "__contains__"} | {
    f"__{p}{op}__" for op in ("add", "sub", "mul", "truediv", "floordiv", "mod", "pow", "matmul", "lshift", "rshift", "and", "or", "xor")
    for p in ("", "r", "i")}
STEPS = 8  # method calls per sequence, at most


class NotRecordable(Exception):
    """A class whose behavior a recording of its states cannot capture."""


def _immutable(value: Any) -> bool:
    if type(value) in SCALARS:
        return True
    if type(value) in (tuple, frozenset):
        return all(_immutable(v) for v in value)
    return False


def check_field(cls: type, name: str, value: Any) -> None:
    """A field holds a deeply immutable value, or exactly a list, dict or set of them."""
    if _immutable(value):
        return
    if type(value) in (list, set) and all(_immutable(v) for v in value):
        return
    if type(value) is dict and all(_immutable(k) and _immutable(v) for k, v in value.items()):
        return
    raise NotRecordable(f"field {name} of a {cls.__name__} held {_describe(value)}: a field holds an immutable value, "
                        "or a list, dict or set of them (a caller could share anything else with the instance)")


def _describe(value: Any) -> str:
    text = repr(value)
    return f"a {type(value).__qualname__} ({text if len(text) <= 60 else text[:57] + '...'})"


class Classes:
    """The classes being recorded: their qualified names and fields, to turn instances into values
    (`Obj`) and back."""

    def __init__(self, module):
        self.module = module
        self.fields: dict[type, list[str] | None] = {}  # None until a first instance shows them

    def register(self, cls: type) -> None:
        self.fields.setdefault(cls, None)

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
        if names != self.fields[cls]:
            raise NotRecordable(f"a {cls.__name__} has fields {names}, another had {self.fields[cls]}: every instance has the same fields")
        for name in names:
            check_field(cls, name, vars(obj)[name])
        return _fresh(vars(obj))  # a snapshot: the instance's own containers change later

    def to_value(self, value: Any, me: Any = None, top: bool = True) -> Any:
        """A recordable value: instances of recorded classes as `Obj`, `self` itself as `SELF`."""
        if me is not None and value is me and top:
            return SELF
        if type(value) in self.fields:
            return Obj.of(self.qualname(type(value)), self.state(value))
        if isinstance(value, list):
            return [self.to_value(v, me, False) for v in value]
        if isinstance(value, tuple):
            return tuple(self.to_value(v, me, False) for v in value)
        if isinstance(value, dict):
            return {self.to_value(k, me, False): self.to_value(v, me, False) for k, v in value.items()}
        if any(value is m for m in ([me] if me is not None else [])):
            raise NotRecordable("an instance hands itself out inside another value")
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
    """The runtime half of analyze's rules (docs/classes.md): a plain class whose methods pass
    the rule a function gets."""
    if cls.__bases__ != (object,):
        raise NotRecordable(f"has bases {[b.__name__ for b in cls.__bases__]}: inheritance is not ported")
    if "__slots__" in vars(cls):
        raise NotRecordable("has __slots__")
    for name, member in vars(cls).items():
        if isinstance(member, (staticmethod, classmethod, property)):
            raise NotRecordable(f"{name} is a {type(member).__name__}: not in this version")
        if inspect.isfunction(member):
            try:
                generate.check_recordable(member, module)
            except generate.Unrecordable as e:
                raise NotRecordable(f"{name} {e}") from None


def methods_of(cls: type) -> list[str]:
    """The methods callers use: public ones and special ones, not __init__ nor private helpers."""
    return [n for n, m in vars(cls).items() if inspect.isfunction(m) and n != "__init__" and (not n.startswith("_") or (n.startswith("__") and n.endswith("__")))]


def plan(cls: type, count: int, seed: int) -> dict:
    """Sequences of encoded calls: a constructor, then up to STEPS methods. Arguments of a
    parameter hinted with the class, or `other` of a binary special method, are instances made
    by a constructor call of the plan."""
    rng = random.Random(seed)
    unbound = object.__new__(cls)
    ctor = generate.calls_for(unbound.__init__, max(count, 1), seed) if "__init__" in vars(cls) else [([], {})] * max(count, 1)
    methods = methods_of(cls)
    per_method = {m: generate.calls_for(getattr(unbound, m), max(count, 1), seed + k + 1) for k, m in enumerate(methods)}
    instance_params = {m: _instance_params(cls, m) for m in methods}
    sequences = []
    for i in range(max(1, count // 4)):
        steps = []
        for _ in range(rng.randint(0, STEPS) if methods else 0):
            m = rng.choice(methods)
            args, kwargs = rng.choice(per_method[m])
            args = list(args)
            for index, name in instance_params[m]:
                partner = rng.choice(ctor)
                value = {"$new": [[encode_value(a) for a in partner[0]], {k: encode_value(v) for k, v in partner[1].items()}]}
                if index < len(args):
                    args[index] = value
                elif name in kwargs:
                    kwargs[name] = value
            steps.append([m, [a if isinstance(a, dict) and "$new" in a else encode_value(a) for a in args],
                          {k: v if isinstance(v, dict) and "$new" in v else encode_value(v) for k, v in kwargs.items()}])
        a, k = ctor[i % len(ctor)]
        sequences.append({"cls": cls.__name__, "init": [[encode_value(x) for x in a], {n: encode_value(v) for n, v in k.items()}], "steps": steps})
    return {"sequences": sequences}


def _instance_params(cls: type, method: str) -> list[tuple[int, str]]:
    fn = vars(cls)[method]
    params = list(inspect.signature(fn).parameters.values())[1:]
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}
    out = []
    for index, p in enumerate(params):
        if hints.get(p.name) is cls or (method in BINARY and index == 0 and p.name == "other"):
            out.append((index, p.name))
    return out


def run(module, classes: Classes, seq: dict) -> list[dict]:
    """Run one sequence: the case lines (without `src`), the constructor's first. Raises
    NotRecordable when a state breaks a rule or the fields are not the whole state."""
    cls = getattr(module, seq["cls"])
    classes.register(cls)
    init_args, init_kwargs = seq["init"]
    lines = []
    line, obj = _call(classes, cls, None, "__init__", init_args, init_kwargs)
    lines.append(line)
    if obj is None:
        return lines
    for method, args, kwargs in seq["steps"]:
        before = classes.state(obj)
        line, _ = _call(classes, cls, obj, method, args, kwargs, before)
        again, _ = _call(classes, cls, classes.rebuild(cls, _fresh(before)), method, args, kwargs, before)
        if _comparable(again) != _comparable(line):
            raise NotRecordable(f"{cls.__name__}.{method} does something else on an instance rebuilt from its fields: "
                                "its behavior depends on state the fields do not hold")
        lines.append(line)
    return lines


def _fresh(state: dict) -> dict:
    return {k: decode_value(encode_value(v)) for k, v in state.items()}


def _comparable(line: dict) -> str:
    import json
    return json.dumps({k: v for k, v in line.items() if k != "err"} | ({"err": line["err"]["type"]} if "err" in line else {}), sort_keys=True)


def _decode_args(classes: Classes, cls: type, args_enc: list, kwargs_enc: dict) -> tuple[list, dict]:
    def one(v):
        if isinstance(v, dict) and "$new" in v:
            a, k = v["$new"]
            try:
                return cls(*[decode_value(x) for x in a], **{n: decode_value(x) for n, x in k.items()})
            except Exception:  # noqa: BLE001 - a partner that cannot be built: pass a plain value instead
                return None
        return classes.from_value(decode_value(v))
    return [one(a) for a in args_enc], {k: one(v) for k, v in kwargs_enc.items()}


def _call(classes: Classes, cls: type, obj: Any, method: str, args_enc: list, kwargs_enc: dict, before: dict | None = None) -> tuple[dict, Any]:
    args, kwargs = _decode_args(classes, cls, args_enc, kwargs_enc)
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
    try:
        with contextlib.redirect_stdout(out):
            if obj is None:
                built = cls(*args, **kwargs)
                result = None
            else:
                result = getattr(obj, method)(*args, **kwargs)
    except Exception as e:  # noqa: BLE001 - an exception is behavior
        line["err"] = {"type": exception_type_name(e), "message": str(e)}
    else:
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
    if obj is not None:  # a method: the state after, also when it raised
        line["self_after"] = {k: encode_value(v) for k, v in classes.state(obj).items()}
    elif "err" not in line:  # a constructor that returned
        line["self_after"] = {k: encode_value(v) for k, v in classes.state(built).items()}
    return line, built
