# Porting classes (design, #64)

**Status: implemented** for classes without a base (analyze, record, bridge, diff, fuzz, gate).
This page is the design: what analyze accepts, how a call on an instance is recorded and
compared, and what bridge generates. Where the code went further than the design, it says so.

Before #87 and #103, only module-level functions were ported, and a class stayed in Python even when
it was plain. Mojo writes such a class as a `struct`, and Mojo 1.2 binds a struct to Python as a
type (`PythonTypeBuilder`: constructor, methods, and `Pointer[T, ...]` access to the value). A
prototype with fields, a mutating method that raises, `__eq__` (`Equatable`) and `__repr__`
(`Writable`) built and ran on Mojo 1.2. This corrects S2's reason in `DECISIONS.md` (see S6):
Mojo lacks inheritance, not structs.

The rule that shapes everything below: **a port must never pass gate while behaving differently,
and what gate cannot check, analyze refuses.** The first version is narrow on purpose.

## What analyze accepts (first version)

A class is ported whole, with all its methods, or refused whole (a struct cannot be half
ported), each reason at `file:line`. It is accepted when:

- **No inheritance from outside the unit**: no base other than `object` or another class of
  the unit; a closed hierarchy of the unit's classes is ported whole, as a tagged union, its root
  abstract (`abc.ABC`, `@abc.abstractmethod`) or not ([hierarchies.md](hierarchies.md)).
- **No magic**: no class decorator (`@dataclass` included, for now), metaclass, `__slots__`,
  `__getattr__`, `__setattr__`, `__getattribute__`, `__dict__`, `__class__` or `type(self)` use,
  and no decorated method (`@staticmethod`, `@classmethod`, `@property`, `functools.cache`,
  `cached_property`, ...).
- **Fields, fixed at construction**: the fields are the attributes `__init__` assigns on `self`,
  on every path (none assigned only under an `if`); no other attribute is ever assigned on an
  instance (in a method, or from elsewhere in the unit), none is deleted, and `__init__` neither
  calls methods of `self` nor lets `self` escape (stores it, passes it on, returns it). A private
  name is keyed by its mangled form (`self.__x` is `_Counter__x`) in the state and the shim.
- **Fields that cannot be aliased**: each field is a *scalar* (immutable values), a *container*
  the class builds itself (a literal, `list(...)`, `sorted(...)`, `.copy()`; never `self.items =
  items`), or *untyped* (a parameter kept as given). A container appears only where it cannot be
  shared: the receiver of a method that does not hand it out, an index's base, an argument of a
  built-in that keeps nothing, a loop's iterable, a comparison, or an argument of the class's own
  method that uses it the same way; never returned, stored, captured or put in another value.
  record checks, in every recorded state, that scalars and untyped fields hold immutable values
  and containers immutable elements (or rows of them), so no caller can hold a reference into the
  instance, which is what the port cannot reproduce (see Aliasing). A field holding an instance of
  a class of the unit, its own included, makes the class a graph class
  ([hierarchies.md](hierarchies.md), part 2: a struct cannot contain itself, since Mojo 1.2 and
  1.3 refuse `Optional[Node]` in `Node`, so nodes live in an arena), whose rules replace some of
  these (its `self` is a node, which its methods may pass on).
- **Class attributes** are immutable values, never assigned or mutated (they become `comptime`
  constants), as F4 asks of module state.
- **Methods** are instance methods whose bodies are portable, as for functions.
  `isinstance(other, ThisClass)` is allowed (the shim checks its own type).
- **Special methods**: every one the class defines is in the table below, with the matrix's
  probe holding.

A function of the unit that takes or returns an instance of a ported class is ported with it.

## Special methods

Each row becomes a capability-matrix entry with a probe, checked against the compiler, before
analyze accepts it. **The shim is a Python class, and defines exactly the special methods the
original defines**, each returning what the port's method returns. Python's own rules then
apply to the shim as they did to the original: fallbacks (`str` to `__repr__`, `!=` from `__eq__`,
`in` to iteration, `a > b` to `b < a`, `+=` to `+`), and the post-processing of results (`hash`
turning -1 into -2 and reducing big ints, `len` raising `OverflowError` from 2**63 or on a
negative, `bool` requiring a `bool`). The port only has to return the same raw value.

| Python | Mojo | Rule |
| --- | --- | --- |
| `__eq__`, `__ne__` | methods (the shim calls them) | `NotImplemented` is a value to record (`{"$NotImplemented": true}`), and Python then falls back to identity (`x == x` is `True`, `x == y` is `False`) and derives `!=`. The shim checks the other operand's type before calling Mojo (a bound method given a foreign object raises a plain `Exception`, not what the original does). An `__eq__` that returns something other than a `bool` or `NotImplemented` is refused. **Trap:** Mojo's `Equatable` and `Hashable` (1.2 and 1.3) give every struct field-by-field `==` and hashing by default; a port that declares them gets equality the original may not have. The shim never exposes a special method the original lacks, and a selftest row plants a port that does. |
| `__hash__` | returns the original's raw value | Mojo's `Hashable` is a different hash and is never used for this. A body of int arithmetic on fields is ported; one that calls `hash()` (the common `hash((self.x, self.y))`) is a declared call into Python in this version, or refused when it hashes a `str` (`PYTHONHASHSEED` changes it per process) or relies on the default, `id`-based hash. `__eq__` without `__hash__` makes instances unhashable: the shim sets `__hash__ = None` too. |
| `__lt__`, `__le__`, `__gt__`, `__ge__` | methods | Mojo's `Comparable` derives `__le__`, `__gt__` and `__ge__` from `__lt__` and `__eq__`; Python only reflects (`a > b` tries `b.__lt__(a)`; `a <= b` raises `TypeError` without `__le__` or `__ge__`). The shim defines only the ones the original does, so Python decides. |
| `__str__`, `__repr__` | methods returning `String` (`Writable` for Mojo's own printing) | Mojo's default field-by-field `write_to` is not Python's format, so the port formats as the original does (`float-printing`). Python's default `__repr__` holds a memory address: a class relying on it in values or output is refused. The shim's `__module__` and `__qualname__` are the original's. |
| `__len__`, `__bool__` | methods | `__bool__` must return a `bool` in the original, or the class is refused. |
| `__add__`, `__sub__`, `__mul__`, ... and their `__r*__`, `__i*__` forms | methods of the same name | `NotImplemented` is recorded and hands over to the reflected method, as in Python. An `__iadd__` usually returns `self`: see Identity. |
| `__getitem__`, `__contains__` | methods | A slice argument has no encoding yet: a `__getitem__` that receives one is refused until a `$slice` marker exists. |
| `__init__` | `__init__` (and `Defaultable` when it takes no argument) | |

Later: `@dataclass`, properties, static and class methods, `__iter__`/`__next__` (`Iterator`),
`__enter__`/`__exit__`, `__int__`/`__float__`/`__index__`, `__abs__`/`__round__` and the other
math traits, mutable fields that escape (with read-only views), `__hash__` reimplementing
CPython's tuple hash. Closed class hierarchies are built ([hierarchies.md](hierarchies.md), part 1); fields holding
instances are designed there (#85).

## Recording

Each call is **one case**: the instance's state before the call, the arguments, the outcome, and
the state after it. This is the arguments-after rule ([cases-schema.md](cases-schema.md)) applied
to `self`, so a method that should change the instance and does not is caught. Cases stay
independent; **states come from sequences** of calls, so methods are tried on states only
several calls reach (a `pop` on a non-empty stack).

```json
{"fn": "Stack.__init__", "args": [], "kwargs": {}, "ok": null, "self_after": {"items": []}, ...}
{"fn": "Stack.push", "self": {"items": []}, "args": [4], "kwargs": {}, "ok": null, "self_after": {"items": [4]}, ...}
{"fn": "Stack.pop", "self": {"items": [4]}, "args": [], "kwargs": {}, "ok": 4, "self_after": {"items": []}, ...}
```

- **Names.** `fn` is `Class.__init__` for the constructor and `Class.method` for a method, so a
  module function of the same name cannot collide.
- **State.** `self` (absent for the constructor) and `self_after` are the fields, encoded as
  values, in `__init__`'s order. `self_after` is present on `ok` and on `err` (a method can change
  `self` before it raises); absent when the constructor raises; equal to `self` after a timeout
  or crash, and not compared then.
- **The call key** that must have one outcome becomes `(fn, self, args, kwargs)`: the same method
  with the same arguments on two states is two calls. The schema becomes `recording@2`, and
  `recording.json` holds each class's qualified name and field names (`unit.classes`), covered by
  its hash, so decoding refuses missing, extra or reordered fields (a port renaming a field
  included).
- **Instances as values.** An instance passed as an argument or returned is
  `{"$obj": ["module.QualName", {"x": 1, "y": 2}]}`: its class and its fields, compared by fields,
  never by calling `__eq__` (with a custom `__eq__`, equal instances could encode differently).
  One that **is** `self` is `{"$self": true}` instead (see Identity). Cycles and one mutable value
  shared by two fields cannot be encoded: such a case is refused, counted and reported.
- **Where states come from.** Generated cases build an instance from generated constructor
  arguments, then run a random sequence of method calls on it, each call a case. `--from-tests`
  records the calls the tests make, the state snapshotted before each. `--inputs` gives call
  sequences (`{"seq": {"cls": "Stack", "init": [args, kwargs], "steps": [["push", [1], {}]]}}`,
  an instance argument as a constructor call `{"$new": [Class, args, kwargs]}`, whose arguments
  may hold `$new` too), never a bare `self`, `$obj` or `$ref`: every recorded state is one the
  constructor and the methods reach, so no case asks the port to accept a state the original could
  not be in. For a class whose fields hold instances ([hierarchies.md](hierarchies.md), part 2), a
  fourth element names the instance, and `{"$new": name}` later in the same call gives it again:
  one instance shared, as a DAG shares a node. A step's argument may also be the instance the
  step is on, `{"$self": true}`, or one of its fields' nodes, `{"$of_self": [field, Class]}` (the
  step is left out when that field holds no `Class`); record's own draws give both now and then.
- **Values a field may hold, checked in every state.** analyze judges fields by their source; what
  source cannot show, record checks on every state it sees (`self` and `self_after` of each call,
  each instance among the arguments after the call and in results, fuzz's states too): a scalar or
  untyped field holds a deeply immutable value (`None`, `bool`, `int`, `float`, `complex`, `str`,
  `bytes`, and tuples and frozensets of these; not `bytearray`, not an instance, not a callable);
  a container field is exactly a `list`, `dict` or `set` (not a `defaultdict`, `Counter`, `deque`
  or a user type a `.copy()` could give) whose elements, keys and members are deeply immutable, or
  a list of such lists, up to three levels (a `List[List[T]]` field), with no row appearing twice: one
  object in the original would be two in the port. A class one recorded state breaks is refused,
  with the state. Each method also passes the rule
  record applies to a function (environment, clock, random, callbacks, mutable module state):
  `describe` checks it next to the original.
- **The state is the whole state.** record runs each method case a second time, on an instance
  rebuilt from the encoded `self` (`object.__new__` and the fields), and requires the same
  outcome and `self_after`. A class whose behavior depends on something the fields miss (a cache,
  a counter in a class attribute, call history) fails this and is refused, rather than passing.

## Comparing

`diff`, `fuzz` and `gate` build the port's instance from `self` (`_from_state`), call the method,
and compare the outcome, `stdout`, the arguments after the call and `self_after` (`_state()`), by
the same rules as values. A state `_from_state` refuses is the port's refusal, as for an argument
its types cannot hold (an int beyond 64 bits in a field, say): known-diffs' `int-beyond-i64` sees
the state's values too. The held-out draw runs fresh sequences, as record does, and replays each
on one port instance built by its constructor, so state a port keeps outside its fields, or an
instance from `_from_state` behaving otherwise, shows.

Two kinds of method no port can match are refused by record, with the reason: one that changes
an instance it was given, and one that returns an instance it was given, itself (the bindings
hand the port a copy of an instance argument, so the caller would see neither). On a fresh draw
(fuzz, gate's held-out checks) reaching either is a finding that fails the verdict, as a shared
row is, never an input skipped; so is a method that changes a module global or a class attribute
(the fields are all the state a port has), hands out its instance or a field's container, or
leaves an instance with other fields. A field holding a value its rule refuses (a list in an
`int` field) is one too when every parameter of the class's methods is typed, so the class's own
code put it there; with an untyped (or `Any`) parameter it is skipped, since the generator draws
lists for those and counting them would fail every such class.

## Identity

A method returning `self` lets callers chain (`c.add(1).add(2)`), and `__iadd__` must return
`self` or `x += 1` rebinds `x` to whatever it returned. Values are compared by content, so a port
returning a copy would pass: the `{"$self": true}` marker records identity, the port's result
must be the same object (a bound method that receives the Python object as `self` can return it
as is; checked on Mojo 1.2), and the shim maps a returned Mojo `self` to its own wrapper. A
selftest row plants a port that returns a copy.

## What bridge generates

- In `port.mojo`: a `struct` stub per class (named with `_` added when Mojo reserves the name:
  `class guard` is `struct guard_`), its fields typed from `__init__`'s annotations and the
  recorded values, and a stub per method. A field typed `PythonObject` would let a mutable value
  through the port's own types, so a class whose field needs one is refused, not bridged.
- In the bindings: the type (`add_type`), its constructor, each method, a getter per field
  (reading one field converts that field only, not the whole state), and `_from_state` and
  `_state`. These are generated, never written by the agent: `bridge check` already refuses a
  folder whose bindings differ from what bridge generates, and gate runs it.
  The type is registered with its module (`add_type[port.Box]("_mojo_x.Box")`): under a bare
  name Python warns that it has no `__module__`, and `-W error` turns that into an abort inside
  the module's init. Mojo then puts the type on the module under that whole dotted name, so the
  shim fetches it once by it (`_mojo_anything_type_Box`); bridge refuses any name of the unit
  starting `_mojo_anything_`.
- In the shim: a Python class with the original's name, `__module__`, `__qualname__` and
  signatures, wrapping the Mojo value; each field a property that reads it (an immutable value, or
  a read-only view of a container, inner lists included: a `tuple` for a list, `frozenset`,
  `MappingProxyType`, so a caller's `obj.items.append(x)` fails loudly instead of changing a copy)
  and writes it; exactly the special methods the original defines; and a `__dict__`, so callers
  can still add attributes of their own (the methods never read them: analyze checked that).

## Ownership and copies

A port is fast when it copies only what it must. Heap-owning values (`String`, `List`, structs
holding them) are where copies cost:

- **A struct with heap-owning fields is `Copyable` and `Movable`, never `ImplicitlyCopyable`.**
  Every copy is then an explicit `.copy()` the compiler makes you write (an implicit one is a
  compile error: "cannot be implicitly copied"), so the copies a port makes are visible and
  counted. `ImplicitlyCopyable` only for structs of trivial fields (`Int`, `Float64`, `Bool`).
  Mojo 1.2 refuses it on a struct with a `List` field, but `String` is itself
  `ImplicitlyCopyable`: a struct of `String` fields may be declared so, and then copies silently.
- **Arguments by convention, not by copy.** A method that reads `self` or an argument takes it
  borrowed (`imm`, the default); one that changes it takes `mut`; one that keeps it takes `var`,
  and the caller hands it over with the transfer sigil `^` when it no longer needs it. A method
  returning a field without copying it returns a reference (`-> ref[self.items] List[Int]`; the
  origin names the field), inside Mojo only: what reaches Python is converted.
- **The bindings work on the value in place.** A bound method gets a `Pointer` to the struct
  inside its Python object, so calling it copies nothing; only arguments and results cross the
  bridge, converted, and so copied. A hot loop should not read fields one by one through the shim.

## Aliasing, and other limits said up front

- **Aliasing.** In Python, a caller holding a field's object shares it with the instance; across
  the bridge it would hold a copy, and later changes would silently part ways (checked on Mojo
  1.2: a change through a returned inner instance did not reach the outer one). This is why
  mutable fields must never escape, fields cannot hold instances, and the shim's getters return
  read-only views. Recording compares values at each call and cannot see aliasing, so these are
  analyze's refusals, not gate's checks.
- **Identity and type checks by callers.** `isinstance(x, OriginalClass)` or `x is y` across the
  original and the port see different classes, as with functions today.
- **Pickling, `copy.copy`, `vars(obj)` by callers**: not supported in this version.

## Order of work

1. This page; `recording@2` in [cases-schema.md](cases-schema.md) (`self`, `self_after`, the call
   key, `$obj`, `$self`, `$NotImplemented`, `unit.classes`, `seq` inputs).
2. Matrix entries and probes for the special methods, the `Equatable`/`Hashable` default trap and
   the self-referential field.
3. analyze: judge classes by the rules above.
4. record: sequences, constructor and method cases, the state-completeness rerun.
5. bridge: struct stubs, type bindings, `_from_state`/`_state`, the shim class.
6. diff, fuzz, gate: instances from state, `self_after`, identity.
7. selftest rows (a port that does not change `self`, one that returns a copy of `self`, one that
   exposes `__le__` or `__eq__` the original lacks) and a demo with a real class, its copies
   counted.
