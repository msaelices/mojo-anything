# Porting classes (design, #64)

**Status: proposed.** Nothing here is implemented yet. This page fixes the design before the code:
what analyze accepts, how a call on an instance is recorded and compared, and what bridge
generates. Each part below lands in its own pull request.

Today only module-level functions are ported, and a class stays in Python even when it is plain.
Mojo writes such a class as a `struct`, and Mojo 1.2 binds a struct to Python as a type
(`PythonTypeBuilder`: constructor, methods, and `Pointer[T, ...]` access to the value). A
prototype with fields, a mutating method that raises, `__eq__` (`Equatable`) and `__repr__`
(`Writable`) built and ran on Mojo 1.2.

## What analyze accepts (first version)

A class is ported, with all its methods, when:

- it has no base other than `object`: inheritance stays a blocker, since Mojo has traits, not
  subclassing;
- it has no class decorator, metaclass, `__slots__`, `__getattr__`, `__setattr__`,
  `__getattribute__`, `__dict__` or `__class__` use;
- its **fields** are the attributes assigned on `self` in `__init__`, and nothing assigns any
  other attribute on an instance (in a method, or from outside in the unit);
- class attributes, if any, are never assigned (they become `comptime` constants);
- its methods are instance methods whose bodies are portable, as for functions (a
  `@staticmethod`, `@classmethod` or `@property` is left out, with why, in this version);
- every special method it defines is in the table below, with the matrix's probe holding.

Otherwise the class is refused, each reason at `file:line`, as functions are. A function of the
unit that takes or returns an instance of a ported class is ported with it.

## Special methods

Each row becomes a capability-matrix entry with a probe, checked against the compiler, before
analyze accepts it.

| Python | Mojo | Rule the port and the shim keep |
| --- | --- | --- |
| `__eq__`, `__ne__` | `Equatable` | Comparing with another type (`p == 5`) is recorded like any call: `NotImplemented` (Python then gives `False`) or an exception. |
| `__hash__` | returns the original's int | Mojo's `Hashable` is a different hash: the port computes the value the original returns. A `__hash__` built on `hash()` of a `str` changes per process (`PYTHONHASHSEED`) and cannot be recorded: refused. `__eq__` without `__hash__` makes instances unhashable, and the shim sets `__hash__ = None` too. |
| `__lt__`, `__le__`, `__gt__`, `__ge__` | methods (`Comparable` if all four) | Mojo's `Comparable` derives `__le__`, `__gt__` and `__ge__` from `__lt__` and `__eq__`; Python does not (`a <= b` raises `TypeError` unless the original defines it). The shim exposes only those the original defines. |
| `__str__`, `__repr__` | `Writable` (`write_to`, `write_repr_to`) | The shim defines only those the original defines, so Python's fallback (`str` uses `__repr__`) stays. Mojo's default, field-by-field `write_to` is not Python's format: floats and strings are formatted as Python does (`float-printing`). |
| `__len__`, `__bool__` | `Sized`, `Boolable` | `__len__` must give an int ≥ 0; without `__bool__`, Python uses `__len__`. |
| `__add__`, `__sub__`, `__mul__`, ... and their `__r*__`, `__i*__` forms | methods of the same name | `a += b` calls `__iadd__` when the original defines it, and otherwise `__add__` and rebinds: the shim exposes only those the original defines. Returning `NotImplemented` hands over to the reflected method, as in Python. |
| `__getitem__`, `__contains__` | methods of the same name | Without `__contains__`, Python's `in` falls back to iteration (`__iter__`, then `__getitem__` with 0, 1, 2, ...): the shim keeps that by defining only what the original defines. |
| `__init__` | `__init__` (and `Defaultable` when it takes no argument) | |

Later: `__iter__`/`__next__` (`Iterator`), `__enter__`/`__exit__`, `__int__`/`__float__`/
`__index__`, `__abs__`/`__round__` and the other math traits, properties, static and class
methods.

## Recording a call on an instance

Each call is one case, independent of the others: the instance's state before the call, the
arguments, the outcome, and the state after it. This is the arguments-after rule
([cases-schema.md](cases-schema.md)) applied to `self`, so a method that should mutate the
instance and does not is caught, without replaying sequences of calls.

```json
{"fn": "Counter", "args": ["a", 3], "kwargs": {}, "ok": null, "self_after": {"name": "a", "count": 3}, ...}
{"fn": "Counter.add", "self": {"name": "a", "count": 3}, "args": [4], "kwargs": {}, "ok": null, "self_after": {"name": "a", "count": 7}, ...}
```

- `fn` is `Class` for the constructor and `Class.method` for a method; `self` (absent for the
  constructor) and `self_after` are the fields, encoded as values, in `__init__`'s order.
- An instance as an argument, a result or a field is `{"$obj": ["Point", {"x": 1, "y": 2}]}`:
  its class and its fields. Decoding builds it from its state, without calling `__init__`
  (`object.__new__` and the fields on the original's side, a generated `_from_state` on the
  port's).
- Generated cases construct an instance from generated arguments, then call each method on a
  fresh one. `--from-tests` records the calls the tests make on instances, with the state
  snapshotted before each call; `--inputs` lines may give `self`.
- record refuses a class whose fields it cannot encode, as it refuses such arguments today.

## Comparing

`diff`, `fuzz` and `gate` build the port's instance from `self` (`_from_state`), call the method,
and compare the outcome, `stdout`, the arguments after the call and `self_after` (`_state()`), by
the same rules as values. Held-out inputs draw constructor arguments and method arguments the same
way.

## What bridge generates

- In `port.mojo`: a `struct` stub per class, its fields typed from `__init__`'s annotations (an
  untyped field is a `PythonObject`, a declared call into Python), and a stub per method.
- In the bindings: the type (`add_type`), its constructor, each method, and the hidden
  `_from_state` and `_state`.
- In the shim: a Python class with the original's name and signatures wrapping the Mojo value,
  each field a property that reads and writes it (so `obj.x = 5` from callers still works), and
  exactly the special methods the original defines.

## Ownership and copies

A port is fast when it copies only what it must. Heap-owning values (`String`, `List`, structs
holding them) are where copies cost, so the generated code and the skill follow these rules:

- **A struct with heap-owning fields is `Copyable` and `Movable`, never `ImplicitlyCopyable`.**
  Every copy is then an explicit `.copy()` the compiler makes you write (an implicit one is a
  compile error: "cannot be implicitly copied"), so the copies a port makes are visible and
  counted. `ImplicitlyCopyable` only for structs of trivial fields (`Int`, `Float64`, `Bool`).
- **Arguments by convention, not by copy.** A method that reads `self` or an argument takes it
  borrowed (`imm`, the default); one that changes it takes `mut`; one that keeps it (stores it in
  a field) takes `var`, and the caller hands it over with the transfer sigil `^` when it no longer
  needs it (`self.items = items^`). A method returning a field without copying it returns a
  reference (`-> ref[self.items] List[Int]`; the origin names the field).
- **The bindings work on the value in place.** A bound method gets a `Pointer` to the struct
  inside its Python object, so calling it copies nothing; only arguments and results cross the
  bridge, converted.
- **What crosses the bridge is converted, so it is copied.** A `str` becomes a `String`, a list
  a `List`, and the way back too. `_state()` and the shim's property getters therefore return
  copies: that is where Python's aliasing (`obj.items.append(x)` changing the instance) and the
  port part ways (Limits, below), and where a hot loop should not read fields one by one through
  the shim.

## Limits, said up front

- **Identity and type checks.** Callers that test `isinstance(x, OriginalClass)` or compare with
  `is` see a different class, as they would see a different function today.
- **Aliasing.** A method that returns a mutable field (`return self.items`) gives the caller the
  object itself in Python, and a copy from the port: later mutation through it would differ.
  Recording compares values at the call, so gate cannot see this; analyze reports it as a risk.
- **Pickling, `copy`, `__dict__` access by callers**: not supported in this version.

## Order of work

1. This page, and the format in [cases-schema.md](cases-schema.md) once settled.
2. Matrix entries and probes for the special methods above.
3. analyze: judge classes.
4. record: constructor and method cases, `$obj`.
5. bridge: struct stubs, type bindings, shim class.
6. diff, fuzz, gate: instances from state, `self_after`.
7. selftest rows (a port that does not mutate `self`, one that adds `__le__` the original lacks)
   and a demo with a real class, with its copies counted.
