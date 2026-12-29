# Porting class hierarchies and fields holding instances (design, #85)

**Status: design.** Nothing below is built yet; the order of work at the end says what comes
first. It extends [classes.md](classes.md) (#64), whose rules all still hold, and follows the
decision on #85 (DECISIONS.md S7): **closed hierarchies as tagged unions, instances in an arena
with indices, in the Mojo spelling that is stable when it is built** (`union` and `match` on Mojo
1.3).

Why it matters: the code where Mojo would pay off most is often a tree of objects of several
kinds. A typechecker's expressions (`Expr` with `BVar`, `App`, `Lambda`, ...), where an `App`
holds other expressions, is the clearest case; rpylean, the Python kernel in the Lean Kernel
Arena, is one.

The rule that shapes everything, as in classes.md: **a port must never pass gate while behaving
differently, and what gate cannot check, analyze refuses.**

## Why not traits

Traits and generic functions (`def whnf[E: Expr](e: E)`) dispatch at compile time: each call site
must know the concrete type. An expression tree is read at run time, and `App.fn` may be any kind
of expression. A struct field has one concrete type, `App[F: Expr, A: Expr]` would put the tree's
shape in its type, and Mojo has no trait objects (`Some[Trait]` is a generic parameter). Traits
stay the answer for a base that only shares an interface and is never used as a field's or a
parameter's type (part 3).

## Part 1: closed hierarchies as tagged unions

### What analyze accepts

A **hierarchy** is a base class of the unit and every class of the unit that derives from it,
directly or not. It is ported whole or refused whole, each reason at `file:line`. It is accepted
when:

- **Closed.** Every subclass is defined in the unit, and nothing outside subclasses any of them.
  analyze checks the unit's source; record checks `__subclasses__()`, recursively, in the loaded
  module, and refuses a class that gained one (another module of the program subclassing it at
  import).
- **Single inheritance**, any depth: each class has one base, a class of the hierarchy or
  `object`. No mixins, no multiple bases, no base from outside the unit (a standard-library class
  included; exceptions and `Enum`s keep their own traps).
- **Each class is a class of classes.md**, judged with what it inherits: no magic, fields fixed
  at construction, fields that cannot be aliased (part 2 widens this to instances), immutable
  class attributes, portable method bodies, the special-methods table.
- **Constructors.** A class's fields are those its `__init__` assigns, with the base's: an
  `__init__` that calls `super().__init__(...)` (or `Base.__init__(self, ...)`), once, on every
  path, before reading `self`, has the base's fields too; one that does not call it has only its
  own, as in Python. A class without `__init__` inherits its base's. The field rules apply to the
  whole set.
- **`super()`** only as `super().__init__(...)` and `super().method(...)` with no arguments to
  `super` (a call into the next class's version, which the port resolves at compile time).
- **No class identity**: `type(x)`, `x.__class__` and `type(x).__name__` stay refused (as in
  classes.md); `isinstance(x, C)` and `issubclass` with a class of the hierarchy are allowed.
- **Abstract classes.** A class is abstract when the unit never calls its constructor and some
  method of it only raises `NotImplementedError` (`abc.ABC` is a base from outside the unit, so
  refused for now). It is not a case of the union, and record refuses an instance of it (a caller
  building one gets the original's `NotImplementedError` from the shim's method, as in Python).
  An abstract method that every concrete subclass overrides needs no case; one that some concrete
  subclass does not override is ported as written: it raises.

An **open** hierarchy (a subclass outside the unit, or one the unit expects callers to write) is
still refused: a union is closed by construction.

### The Mojo shape

| Python | Mojo |
| --- | --- |
| the hierarchy's root `Expr` | `union Expr` with one case per concrete class |
| a concrete class `App` | a struct `App` of its fields (inherited ones first, in `__init__` order), the payload of `case App(App)` |
| a method defined once, in the base | a method of the union, the body as written |
| a method overridden in subclasses | a method of the union that matches on the case and calls each class's version (a method of its struct) |
| `super().method(...)` | a call to the next class's version, resolved when bridge generates the dispatch |
| `isinstance(x, App)` | a match on the case (`isa`-like helper generated per class) |
| `isinstance(x, Lambda)` where `Lambda` has subclasses | true for the cases of `Lambda` and every class below it |

A case's payload is one struct, read with field patterns (`case .App(App(f=f, a=a))`): an enum
case pattern takes one payload subpattern. A missing case in a `match` is a warning in Mojo, not
an error: gate's `build-warnings` makes it one.

Compiler-checked on Mojo 1.3 while writing this page (to become matrix probes, step 2):
- a `union` with payload cases, methods that `match` on `self`, and trait conformances
  (`Copyable, Movable`) builds, and lives in a `List`;
- a `union` is bound to Python as **one** type (`add_type[Shape]`), its methods dispatching by
  case: `circle(1.0).area()` and `square(2.0).area()` from Python give 3.0 and 4.0;
- **trap**: declaring `Writable` on a `union` without writing `write_repr_to` fails to compile
  deep in the standard library (the default reflects on fields, and a union has cases). Bridge
  writes both methods.

### Recording and comparing

classes.md's recording applies per concrete class, unchanged in shape:

- A call is recorded under the **concrete** class: `App.__init__`, `App.method`, even when the
  method is inherited, so each class's behaviour is checked on its own states. `self` and
  `self_after` hold the class's whole field set.
- `$obj` already names the instance's class (`["module.App", {...}]`): an instance argument or
  result of any class of the hierarchy encodes as it does today, and the class is part of the
  value (an `App` where the original gives a `Lambda` differs).
- `unit.classes` gains, per class, its `base` and whether it is `abstract`, covered by the
  recording's hash; decoding refuses an `$obj` of an abstract class.
- A function of the unit whose parameter or result is the base takes or gives any concrete
  class: generated cases draw instances of each concrete class, built by its constructor.

### What bridge generates

- In `port.mojo`: the union and one struct per concrete class, with stubs; the dispatch methods
  are generated when every class's version is a method of its struct, so the agent writes
  bodies, not dispatch.
- In the bindings: **one Python type for the union** (the probe above), each constructor a
  function returning it, `_state` and `_from_state` dispatching on the case (the state names the
  class).
- In the shim: one Python class per original class, with the original's names, bases and
  signatures, so `isinstance(x, Expr)` and `issubclass` hold for callers; each wraps the union
  value and checks, when given one back from Mojo, that its case is its class (a result is
  wrapped by the class its case names).

### Checks this part needs

- A selftest row: a port whose dispatch sends one subclass to another's version of a method; diff
  must refuse it (the recorded calls of that subclass differ).
- A selftest row: a port that returns an instance of the wrong concrete class with the same field
  values; the `$obj` class differs.
- held-out draws build instances of every concrete class, so a case the recording missed is drawn.

## Part 2: fields holding instances, through an arena

### What analyze accepts

A field may hold an instance of a class of the unit (its own hierarchy included, so a tree), or
`None`, or a tuple of such (`args: tuple[Expr, ...]`), when:

- **The instances are immutable**: no method of any class in the graph assigns a field after
  `__init__` or mutates a container field (part 1's rules, with no mutating methods). Sharing a
  node is then unobservable through values, and copies the bridge makes cannot part ways: the
  aliasing that classes.md refuses cannot happen.
- **No cycles.** An instance cannot reach itself (record refuses a case whose graph has one, and
  fuzz counts a drawn one as a finding). Cycles wait for an encoding of them.

### The Mojo shape

Instances live in an arena, `List[Expr]` inside a struct the port owns, and a field holding an
instance holds its index (`Int`), so `App` is `struct App: var f: Int; var a: Int`. This is what
the fastest kernels do (hash-consing with indices, no pointers). Each Python object the shim hands
out holds a reference-counted pointer to its arena and an index into it; building an `App` from
two Python objects in different arenas copies the smaller graph into the larger arena (immutable
nodes make the copy invisible to values).

### Recording sharing

Two fields holding one object are a different graph from two fields holding equal copies, and a
port may legitimately share less (no hash-consing) or more (hash-consing everything). The
original's sharing is what is recorded and compared, as the issue asks: a port that copies a node
the original shares, or shares nodes the original keeps apart, differs. (Performance depends on
it: an unshared DAG can be exponentially larger.)

- **Encoding.** An instance reachable through instance fields is encoded as a **graph**: within one
  value (an argument, a result, a `self`), each object gets a number the first time a fixed walk
  meets it (fields in order, depth first), and later meetings are `{"$ref": n}`. Equal graphs with
  equal sharing then encode to equal bytes, keeping the schema's rule that each value has exactly
  one encoding. Across the values of one case (an argument and the result sharing a node), the
  numbering is per case, so a result that returns a node of an argument shows it.
- **Comparing**: by encoding, so sharing is compared exactly. A known difference
  `sharing` (V5, a flag, on the verdict's first line) may loosen it to comparing values only, for
  a port that hash-conses and the user accepts.
- The port's `_state` reports its arena indices, so the bindings can number the port's graph the
  same way.

### Checks this part needs

- Selftest rows: a port that copies a node the original shares, and one that shares nodes the
  original keeps apart; diff must refuse both.
- A port with a mutating method on a graph class is refused by analyze, with the reason.

## Part 3: traits for the static part

A base whose subclasses are only ever used through their concrete types (no field, parameter or
result typed with the base, no `isinstance` on it, no container mixing them) shares an interface,
not values: it becomes a `trait` the structs conform to, with generic functions, and each class is
ported as in classes.md. analyze chooses this over a union when the conditions hold, since it is
cheaper (no dispatch); bridge writes the trait.

## Limits said up front

- Identity across the bridge: `a.fn is f` is `True` in the original and `False` through the shim
  (each read wraps anew), as `x is y` already is for values; callers comparing nodes with `is`
  are not supported.
- Callers subclassing a shim class get a Python subclass the port knows nothing about; the shim
  refuses to wrap an instance of one (`__init_subclass__` raising), so it fails loudly.
- `__eq__` and `__hash__` on graph classes follow classes.md (the original's, never Mojo's
  defaults).

## Order of work

Each step is its own pull request, gated by the checks above.

1. This page and S7.
2. Matrix entries and probes: `union` with methods and traits, bound to Python as one type, in a
   `List`, the `Writable` trap, a recursive arena (`List[Expr]` with index fields).
3. Part 1: analyze (closed single-inheritance hierarchies), record (concrete-class calls, `base`
   and `abstract` in `unit.classes`, the subclass check), bridge (union, structs, dispatch, one
   bound type, the shim classes), diff, fuzz and gate, the two selftest rows.
4. Part 1 demo: a small real hierarchy (shapes or an expression evaluator) under `demo/`.
5. Part 2: the graph encoding (`$ref`, `recording@3`), analyze's immutability rule, the arena in
   bridge, the sharing selftest rows.
6. Part 3: traits.
7. rpylean's pure leaves (export-format parsing, names, universe levels) as a demo against
   CPython, the issue's first step toward its motivating target. Its other blockers (Python 2 and
   RPython, global caches and a mutable environment, big-int literals) stay out of scope.
