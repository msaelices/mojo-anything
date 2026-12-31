# Porting class hierarchies and fields holding instances (design, #85)

**Status: part 1 is built** (step 3): analyze judges closed hierarchies, record records them
(`recording@3`), bridge writes their port, and diff, fuzz and gate check it, with selftest rows
for a wrong dispatch and a wrong class (docs/analyze.md, docs/record.md, docs/bridge.md,
docs/selftest.md). **Part 2 is built** (step 5): analyze judges classes whose fields hold
instances, record records them (`recording@4`), bridge writes their port through one arena per
module, and diff, fuzz, gate and bench check it, with selftest rows for each wrong sharing and
each of gate's arena rules (a second unit, `selftest_kit/planted_graph.py`). Part 3 is not built:
whether to build it is open (part 3 below says why). The order of work at the end says what
comes next. It extends [classes.md](classes.md) (#64) and follows the decision on #85 (DECISIONS.md
S7): **closed hierarchies as tagged unions, instances in an arena with indices, in the Mojo
spelling that is stable when it is built** (`union` and `match` on Mojo 1.3). classes.md's rules
hold for each class, except the ones part 2 replaces, listed there.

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
could serve a base that only shares an interface and is never used as a field's or a parameter's
type, but part 1's union already ports such a base (part 3).

## Part 1: closed hierarchies as tagged unions

### What analyze accepts

A **hierarchy** is a base class of the unit and every class of the unit that derives from it,
directly or not. It is ported whole or refused whole, each reason at `file:line`. It is accepted
when:

- **Closed.** Every subclass is defined in the unit, and nothing outside subclasses any of them.
  analyze checks the unit's source; record checks `__subclasses__()`, recursively, in the loaded
  module after the unit and its tests are imported, and refuses a class that gained one.
- **Single inheritance**, any depth: each class has one base, a class of the hierarchy or
  `object`. No mixins, no multiple bases, no base from outside the unit (standard-library classes
  included; exceptions and `Enum`s keep their own traps), no `__init_subclass__`, no class
  decorator, no metaclass. The one exception is an **abstract root**: the root may derive from
  `abc.ABC` (or take `metaclass=abc.ABCMeta`), and its classes may mark methods
  `@abc.abstractmethod` (below).
- **Each class is a class of classes.md**, judged with what it inherits: no magic, fields fixed
  at construction, fields that cannot be aliased (part 2 widens this to instances), portable
  method bodies, the special-methods table.
- **Constructors.** A class's fields are those its `__init__` assigns, the base's included when it
  calls `super().__init__(...)` (or `Base.__init__(self, ...)`): once, on every path, as a
  statement of `__init__`'s own body (not in a loop, a `try` or a nested function). Passing `self`
  that way is the one exception to classes.md's rule that `self` does not escape `__init__`. A
  class without `__init__` inherits its base's. An `__init__` that calls a method of `self` stays
  refused (classes.md), so an overridden method cannot run on a half-built instance. A class whose
  `__init__` does not call the base's has only its own fields, as in Python: a method it inherits
  that reads a base field is refused, since it would raise `AttributeError`.
- **Field order** is the order in which the fields are first assigned when `__init__` runs, the
  base's `__init__` taking the place of its call: the order Python's `vars(obj)` has. record checks
  it on every recorded state.
- **Class attributes** are immutable values, never assigned (classes.md); one a subclass overrides
  is read per class (`self.kind` is `"lit"` in a `Lit` and `"expr"` in an `Expr`), so each class
  has its own constant. Reading it through the class (`Expr.kind`) names one class's value.
- **`super()`** only as `super().__init__(...)` and `super().method(...)`, with no arguments to
  `super`: the next class up that defines the method, known when bridge generates the port (single
  inheritance has one chain).
- **No class identity**: `type(x)`, `x.__class__` and `type(x).__name__` stay refused (as in
  classes.md). `isinstance(x, C)` and `issubclass(C, D)` are accepted when every class named is a
  class of the hierarchy, a tuple of them included; mixed with a class from elsewhere (`int`,
  another hierarchy) they are refused in this version.

A class Python lets callers build is a case of the union, the base too, with its own fields. A
method that only raises `NotImplementedError` is ported as written: it raises, in the base and in
any subclass that does not override it.

**Abstract classes.** With an abstract root (`class Shape(ABC)`, `ABC`, `ABCMeta` and
`abstractmethod` imported from `abc` under their own names), a class that leaves an
`@abstractmethod` unimplemented is abstract: Python refuses to build it, with a `TypeError`. Such
a class is still a case of the union, so the hierarchy keeps its shape, but no instance of it ever
exists:
- its abstract methods are no methods of it, or of any class: an instance that could call one
  cannot exist. A subclass's override is an ordinary method;
- record records its constructor raising that `TypeError` (no method calls), and builds no
  instance of it as an argument; fuzz checks only the constructor;
- bridge writes its struct whole: the fields, and every body (the constructor, the methods it
  has) raising Python's own `TypeError`, so nothing in it is left to port. The shim's class
  raises that `TypeError` itself, before reading the arguments, as Python does; the struct is
  never built. The message is Python's when bridge ran: after a Python upgrade that rewords it,
  run `bridge new` again (record, on the new Python, records the new words);
- `super().m()` reaching an abstract `m` is refused: its body is a placeholder, not behaviour.

A lone abstract class (no subclass in the unit) has no instances and nothing to port: it stays
refused, as a class with a base from outside the unit. An **open** hierarchy (a subclass outside the unit, or one the
unit expects callers to write) is still refused: a union is closed by construction.

### The Mojo shape

| Python | Mojo |
| --- | --- |
| the hierarchy | `union Expr` with one case per class |
| each class `App` | a struct of its fields, in the field order above, the payload of `case App(App)`; the root's struct takes another name when it would clash with the union's (bridge adds `_` until the name is free) |
| a method, defined or inherited | a method of each class's struct: an inherited one is copied onto every class that inherits it, so `self.x` reads that class's field |
| `super().m(...)` | a call to the ancestor's copy on the same struct (`m__Expr`, named after the class that defines it) |
| a class attribute | a `comptime` constant per struct, the value that class sees |
| a call on an instance | a method of the union that only matches on the case and calls the struct's method |
| `isinstance(x, Lambda)` | a match on the case: true for `Lambda` and every class below it |

The case pattern is `case .App(p)`, the struct's fields read through `p` or field patterns
(`case .App(App(f=f, a=a))`); a struct payload, rather than several, keeps field names and
methods. A missing case in a `match` is a warning in Mojo, not an error: gate's
`build-warnings` makes it one. A case with no payload is written `case Nil()`.

Compiler-checked on Mojo 1.3 while writing this page (to become matrix probes, step 2):
- a `union` with payload cases, methods that `match` on `self`, and trait conformances
  (`Copyable, Movable`) builds, and lives in a `List`;
- a `union` is bound to Python as **one** type (`add_type[Shape]`), its methods dispatching by
  case: `circle(1.0).area()` and `square(2.0).area()` from Python give 3.0 and 4.0;
- **trap**: `add_type` needs `Writable`, whose default `write_repr_to` reflects into the payloads
  (or a struct's fields) and fails to compile, deep in the standard library, when one is not
  `Writable`. Bridge makes every payload struct `Writable`;
- **trap**: a `union` that declares `Equatable` or `Hashable` gets `==` and hashing by case and
  payload with no method written, as a struct gets field-by-field ones (classes.md): equality the
  original may not have. The shim never exposes a special method the original lacks;
- **trap**: `case .X(var p)` on an `ImplicitlyCopyable` payload binds a copy, so a change to `p` is
  lost (gate's `self_after` catches it); `case .X(ref p)` changes the payload;
- a case pattern may take several payloads on 1.3 (`case .App(a, b)`); on 1.2 it took one.

### Recording and comparing

classes.md's recording applies per class, and the schema becomes `recording@3`:

- A call is recorded under the class of the instance it is made on: `App.__init__`,
  `App.method`, even when the method is inherited, so each class's behaviour is checked on its own
  states. `self` and `self_after` hold the class's whole field set.
- `$obj` already names the instance's class (`["module.App", {...}]`): an instance argument or
  result of any class of the hierarchy encodes as it does today, and the class is part of the
  value (an `App` where the original gives a `Lambda` differs).
- `unit.classes` gains each class's `base` (a class of the unit, or `null`), covered by the
  recording's hash; `recording@2`'s decoder refuses unknown keys there, so this is the schema
  bump.
- A function of the unit whose parameter or result is the base takes or gives any class of the
  hierarchy: generated cases, fuzz and gate's held-out draws build instances of every class, each
  by its constructor.

### What bridge generates

- In `port.mojo`: one struct per class (the root's named with a `_` added, the union taking the
  root's name), each with a stub for every method the class has, inherited ones included, and for
  each copy `super()` calls (`describe__Expr`); then the union, one case per class, root first and
  each class before the classes below it (by name among siblings: bridge.json sorts its keys).
  The agent writes the bodies (with part 2, each method and function of a graph class also takes
  the arena: see there). `refresh` checks the union's cases are exactly these, in this order; the
  agent may add methods to it, for calls between instances inside Mojo.
- In the bindings: **one Python type for the union** (the probe above;
  `tests/test_union_binding.py`), named with its module (`"_mojo_x.Expr"`: a bare name makes Python
  warn that the type has no `__module__`, an error under `-W error`). The dispatch is generated
  here, not written: a constructor and a from-state builder per class (static methods building
  that class's case), and for each method of each class that defines it a wrapper that matches
  on the case and calls the struct's copy of the instance's class; one for a class that overrides
  it raises `TypeError`, as does a getter for a field the instance's class does not have
  (`AttributeError`). `_state` and the case's name match on the case too.
- In the shim: one Python class per original class, with the original's names, bases and
  signatures, so `isinstance(x, Expr)` and `issubclass` hold for callers. Each class defines its
  constructor (built as its own case), the methods it defines itself (it inherits the others from
  its base's class, and the bindings run each class's copy), its own constants and a property per
  field; a value coming back from Mojo is wrapped by the class its case names. A caller's
  subclass of a shim class is refused when it is defined (the shim's root defines
  `__init_subclass__` raising once the shim's own classes are defined).
- Limit: a base's method called through the class on a subclass's instance that overrides it
  (`Expr.describe(add)`, rather than `add.describe()`) raises `TypeError` in the port.

### Checks this part needs

- Selftest rows (docs/selftest.md): `wrong-override`, a subclass's struct running its base's
  body, and `wrong-class-same-fields`, a method returning an instance of the base where the
  original returns one of the subclass, with the same fields; diff refuses each, by value (the
  class is part of an instance's value).
- An abstract class: diff and fuzz compare its constructor's `TypeError`, raised by the generated
  shim whatever the arguments (`tests/test_bridge.py`); bridge check refuses a shim changed by
  hand, so a port cannot build one.
- The dispatch bridge generates (in the bindings, a case per class) is checked by every call
  recorded on each class. A dispatch the port writes itself, a union method matching on the
  case to call through a root-typed argument (`other.area()`), is checked only through the
  methods that use it: diff on the recorded calls, fuzz on fresh instances of each class.
  Generating those union methods too, so each class's logic lives once, in its struct, is left
  for later (#85).
- A port cannot expose an `__eq__` the original lacks (the union's default, if it declares
  `Equatable`): the shim is generated and checked, defines exactly the special methods each
  original class defines, and never hands `==` to the bound type, so a class without `__eq__`
  compares by identity (`tests/test_bridge.py`).

## Part 2: fields holding instances, through an arena

### What analyze accepts

A field may hold an instance of a class of the unit (its own hierarchy included, so a tree),
`None`, or a tuple of such, when:

- **The instances are immutable**: no code of the unit assigns or deletes a field outside
  `__init__`, on any instance (a method's `self.x = ...`, a module function's `node.x = ...`),
  and no method mutates a container field. The shim's properties for these classes are read-only,
  so a caller's `app.f = y` raises `AttributeError` instead of changing a node other objects
  share (a documented limit, like classes.md's read-only views).
- **The unit does not use identity**, which the port's objects keep only partly (below): no `is` or
  `is not` between instances (against `None` is fine), no `id()`, no module-level instance
  constant (a sentinel compared by identity), and no dict or set keyed by instances of a class
  without its own `__eq__` and `__hash__`.
- **No cycles.** An instance cannot reach itself: record refuses a case whose graph has one, and a
  fresh draw that builds one is a finding. Cycles wait for an encoding of them.

This replaces three rules of classes.md for these classes: a field may hold an instance; a method
may return an instance it was given (`whnf(e)` returning `e` is common), since immutable instances
cannot have been changed; and cases-schema.md's "an instance is never a field of another". An
instance as a set member or a dict key stays refused, as there.

### The Mojo shape

Instances live in **one arena per extension module**, and a field holding an instance holds its
index, typed by its hierarchy (a class on its own is a hierarchy of one): `ExprId` (a struct of
one `Int`), `Optional[ExprId]` for a field that may be None, `List[ExprId]` for a tuple
(`List[Optional[ExprId]]` when an item may be None). So `App` is `struct App: var f: ExprId; var
a: ExprId`, and a field of one hierarchy cannot be given another's index by mistake (an id built
by hand, `ExprId(k)`, still compiles: gate's rule below). A field holding instances of two
hierarchies has no one index type: bridge refuses it, with the reason. Mojo has no global
variables (the matrix's `global-variables`), so the arena is a value of a generated `Arena` type
that the bindings create once, inside a Python object the shim module holds, and pass to the
port: every method of a graph class, and every function holding their ids, takes it (`arena:
Arena` to read nodes, `mut arena: Arena` to build them; where, below), and bridge generates those
signatures. Each wrapper holds its index; the arena outlives every wrapper, since the module
holds it.

The generated `Arena` holds a `List` per hierarchy and gives the port only `arena[id]` (a read)
and `arena.add(node) -> ExprId` (an append that returns the new index), each overloaded on the
index and node types: nothing changes a node once added. `arena[id]` is a read-only reference
into its `List` (the matrix's `arena-typed-ids`), so a read copies nothing: assignment through
it is refused, a reference held across an `add` is refused (the `List` may move), and a port
that wants a node of its own writes `arena[id].copy()`. The getter takes a read-only `self`:
with `ref self` the same getter is mutable, so bridge generates it and refresh checks it is
unchanged. Mojo has no private fields (a struct's storage fields can be assigned from anywhere),
so in the port's files, outside the code bridge generates (the `Arena` and the id structs), gate
refuses any mention of the storage fields (one `List` per hierarchy), any id built by hand or its
index read (`ExprId(k)`, `id.i`), another name for an id type or the `Arena`, and any pointer,
`rebind`, `bitcast`, origin cast, reflection (`reflect[T].field_ref`) or raw MLIR at all: a port
of these classes needs none, and each could reach the storage some way a name-based rule cannot
follow (a helper, a closure, a generic); each has a selftest row.

**The port's signatures.** bridge writes the id structs and the `Arena` as one block after
`FromState` (an id is `@fieldwise_init struct ExprId(Equatable, TrivialRegisterPassable,
Writable): var i: Int`, named after its hierarchy's root; the `Arena` holds `_nodes_Expr:
List[Expr]`, a hierarchy's union or a lone class's struct), and refresh checks the block is
bridge's, statement for statement. A graph class's struct has its fields as ids and:

- each method takes a read-only `self` (the class is immutable), then `me: ExprId` (the node's
  own id: a method returning `self` returns `me`, so every case of a union has one signature),
  then the arena: `arena: Arena`, or `mut arena: Arena` when the method builds a node. A method
  builds when its body, or a method or function it calls (by name, so conservatively), calls a
  graph class's constructor, reads a graph class's name other than in a hint or an
  `isinstance` (`map(Lit, xs)`, an alias `Mk = Lit`), or calls a class taken from a value
  (`type(e)(...)`, `e.__class__(...)`) (`graphs.builders`); a method of a hierarchy takes `mut
  arena` in every class when one class's does. A port may take `mut arena` where bridge wrote
  `arena` (refresh accepts it, and the bindings pass the arena as the port takes it), never the
  reverse, and never `ref arena`;
- its constructor takes the arena first (`mut` when it builds a node), then the ids: the
  bindings add the node it returns to the arena;
- a function, or another class's method, whose parameters or result hold ids takes the arena
  first, the same way;
- each id a parameter or the result holds has the type and shape bridge wrote (refresh refuses
  another id, another shape, or an id where the original holds no instance).

A graph hierarchy's union gets, once, a method for each method every class of it has, matching on
the case and calling that case's struct's method (`arena[e].eval(e, arena)` then works on any
node); the port may change them, as any method it adds to the union. A node read through
`arena[id]` is borrowed from the arena, so a method that builds (`mut arena`) is called on a copy:
`arena[e].copy().whnf(e, arena)`. The copy is the node's, a tuple field's `List` included; a
port that wants none reads the node's fields through `arena[me]` inside the method instead of
through `self`.

Indices and no pointers are what the fastest kernels use. A node is never copied into another
arena, so each node has one index for its whole life, and sharing is exactly what the code built:
`App(n, App(n, m))` holds `n` once.

The shim keeps **one wrapper per node** (a `WeakValueDictionary` from (hierarchy, index) to
Python object: each hierarchy counts from 0), so reading the same field twice gives the same
object: `app.f is app.f`, `app.f == app.f` and
`{app.f: 1}[app.f]` behave as in the original, for classes with identity equality too. Two nodes
built apart are two objects, as in Python (`App(n, n) == App(n, n)` is `False` without an `__eq__`),
unless the port shares them, which the recording catches (below).

**Limit**: nodes are not freed before the process ends (an arena with indices does not know which
are still reachable). A long-running program building many short-lived graphs grows; collecting an
arena is later work.

### Recording sharing

Two fields holding one object are a different graph from two fields holding equal copies, and the
original's sharing is what is recorded and compared: a port that copies a node the original
shares, or shares nodes the original keeps apart (hash-consing), differs. Performance depends on
it too: an unshared DAG can be exponentially larger.

- **Numbering is per case.** A fixed walk visits the case's values in this order: `self`, `args` (in
  order), `kwargs` (in the order the case holds them), then `ok` or `err`, `args_after`,
  `kwargs_after`, `self_after`; inside each value, containers in order and an instance's fields in
  field order, depth first. The first time the walk meets an instance it is encoded as `$obj` with a
  number (`{"$obj": [cls, fields, k]}`, `k` counting from 0 in walk order: a third element, so
  markers keep one key); each later meeting is `{"$ref": k}`. Equal graphs with equal sharing then
  encode to equal bytes, keeping the schema's rule that each value has exactly one encoding.
- **Only instances are numbered.** Lists, dicts and other values are copied values, as in
  classes.md (a field's container is never shared: the no-repeated-row rule stays).
- **Markers.** A method whose result is `self` is `{"$self": true}`, as today, and so is `self`
  wherever else an instance may be in the method's arguments and result (`Add(self, other)`
  returned, `n.combine(n)`), since `self` is never numbered; a
  result that is a node inside `self` (or inside an argument) is a `$ref` to its number. A case's values are then not
  self-contained: a case is decoded and compared whole.
- **Comparing** is by encoding, so sharing is compared exactly; there is no known difference that
  loosens it. A port whose results the original's identity rules cannot tell apart from a shared
  one (a unit with its own structural `__eq__` and `__hash__`, no identity use) would be a reason
  to add one later, bounded as V5 asks.
- The port's `_state` reports arena indices with their hierarchy (a node is a (hierarchy, index)
  pair), and the shim gives a pair's one wrapper, so diff numbers the port's graph by the same
  walk.
- **Nodes from earlier calls.** With one arena for the process, a port could return a node an
  earlier call built (hash-consing across calls), and per-case numbering would not show it, while a
  caller would (`mk(x) == mk(x)` is `False` in the original, `True` in the port). The original
  cannot (module-level instance constants and mutable module state are refused), so the shim
  gives each hierarchy's length in the arena (`_mojo_anything_lengths()`), which diff reads
  before each call, and every node in `ok`,
  `args_after`, `kwargs_after` and `self_after` must either be met by the walk of `self`, `args`
  and `kwargs` or have an index at or above its hierarchy's length. Anything else is a
  difference, reported as the port's.
- **bench only: `_mojo_anything_truncate(lengths)`.** bench rebuilds every timed call's nodes,
  and the arena only grows, while the original frees its instances. So bench reads the lengths
  before each chunk of calls and, once the chunk is dropped, gives them back to this private
  hook of the shim, which pops each hierarchy's `List` back to them. It refuses while a wrapper of
  a node at or above them lives (it would read the next node built at its index). Nothing else
  calls it: the arena of diff, fuzz and gate only grows, which the earlier-nodes rule needs.

### Checks this part needs

- Selftest rows: a port that copies a node the original shares, one that shares nodes the
  original keeps apart, and one that returns a node an earlier call built; diff must refuse each.
  A port that reaches the arena's storage fields, builds an id by hand or reads its index is
  refused by gate.
- Draws (generated cases, fuzz, gate's held-out checks) build DAGs with repeated nodes and equal
  but distinct subtrees, each built through the constructors, so a port that breaks or adds
  sharing only on fresh inputs is caught.
- analyze refuses a graph class with a field assigned outside `__init__`, and a unit using
  identity, each with the reason.

## Part 3: traits for the static part

**Status: not built; whether to build it is open** (#85). The sketch: a base whose subclasses are
only ever used through their concrete types (no field, parameter or result typed with the base,
no `isinstance` on it, no container mixing them) shares an interface, not values, and becomes a
`trait` the structs conform to, with each class ported as in classes.md, instead of part 1's
union. What was checked before designing it further:

**Part 1 already ports these units.** Such a base and its subclasses are a closed hierarchy, so
analyze accepts them as a union, and record, bridge, diff, fuzz and gate check them like any
other (`tests/fixtures/analyze/static_shapes.py`: `Shape` with `Circle` and `Square`, inherited
and overridden methods, `super().describe()`, a class attribute a subclass overrides and a method
reads; analyze says portable, record records it, bridge writes `Shape_`, `Circle`, `Square` and `union Shape`). Each class's struct
already holds every method it has, inherited ones copied onto its own fields; the union adds one
`match` per call from Python. A function taking or returning one of the classes is left out
(`circle_area` in the fixture), as for any hierarchy: record cannot generate an instance
argument, and a hierarchy's instance does not cross a function's boundary (a plain class's
crosses as a `PythonObject`).

**What a trait can hold, on Mojo 1.3** (compiler-checked while writing this): method signatures,
and default bodies that call the trait's other methods (`describe` calling `area`). A trait has no
fields (`var` in a trait is an error: "traits do not support 'var' fields"), so a default body
cannot read `self.name` (it could call an accessor the trait requires, `def name(self) -> String`,
but copying the method onto each struct, as part 1 does, stays simpler). A class attribute a
subclass overrides fits a trait's `comptime` associated value (`comptime sides: Int`, and
`comptime sides = 4` in the struct).

**So a trait would change the port's shape, not what can be ported.** One class refused still
takes the others with it in either shape: the shim's Python classes keep the original's tree
(`class Circle(Shape)`, closed by `__init_subclass__`), and a base with a subclass left in Python
would not be that tree. Under the conditions above,
nothing in the unit uses the base as a type, so nothing in the port would use the trait: it would
be a declaration each struct conforms to, plus a default body for the methods that only call
other methods. What it would save is the union's `match` per call, and each class would be bound
to Python as its own type. What it would cost is a second port shape for the same Python: analyze's
choice between the two, bridge's trait and per-class bindings, the shim's classes over separate
types, and selftest rows for each, all to keep the guarantees part 1 already gives.

**Open question, for the user:** build part 3 as sketched (idiomatic Mojo, no dispatch, at the
cost of a second shape), or drop it and leave such bases to part 1's union. Until it is decided,
these units are ported as unions. If it is built, the first step is analyze's choice (the
conditions above, a closed hierarchy that meets them, reported as "trait"); then bridge's trait,
with every method still on each struct and a default body only where it reads no field; record,
diff, fuzz and gate need nothing new, since each class is recorded and compared as part 1 does.

## Limits said up front

- Identity across separate calls: the wrapper table keeps `is` true for one node while a caller
  holds it; part 2's rules keep the unit from depending on identity, and a caller's `is` between
  objects the port and the original built differently is not checked.
- Callers subclassing a shim class are refused when they define the subclass.
- `__eq__` and `__hash__` follow classes.md: the original's, never Mojo's defaults.
- Arena nodes live until the process ends (part 2).
- A node's wrapper is one object only while something holds it: once no caller does, the table
  drops it and the next read makes a new one (`weakref.ref(app.f)()` is `None` at once). So a
  wrapper takes no attribute of its own (no `__dict__`: one set on it would be lost with it), and
  its fields and index cannot be set.
- A class whose fields hold instances has no special method but `__init__` (analyze and bridge
  refuse it, with the reason): its port's methods take the node's id and the arena after `self`,
  which Mojo's operators cannot (`__eq__` takes two operands). A structural `__eq__` for these
  classes (comparing nodes, not ids) is later work.

## Order of work

Each step is its own pull request, gated by the checks above.

1. This page and S7.
2. Matrix entries and probes: `union` with methods and traits, bound to Python as one type, in a
   `List`, the `Writable` and default-equality traps, `var` and `ref` case patterns, payload-less
   cases, an arena (`List[Expr]` with index fields) behind a bound type.
3. Part 1: analyze (closed single-inheritance hierarchies), record (calls per class, `base` in
   `unit.classes`, `recording@3`, the subclass check), bridge (union, structs, copied methods,
   dispatch, one bound type, the shim classes), diff, fuzz and gate, the selftest rows.
4. Part 1 demo: a small real hierarchy (shapes or an expression evaluator) under `demo/`.
5. Part 2: the graph encoding (`$n` and `$ref`, `recording@4`), analyze's immutability and
   identity rules, the arena and wrapper table in bridge, the sharing draws and selftest rows.
   5a. analyze (`graphs.py`): a graph class is a class with a field given an instance of the
   unit's classes in any of its methods (a parameter hinted with one, `None` or a tuple of them,
   or a direct call of one: the one test field kinds share), a class whose instances such a field
   holds, and their hierarchies. Refused, each with its reason:
   - a change: a field of a graph class assigned or deleted outside an `__init__` of a graph
     class, on any instance (not another class's own field of the same name), `setattr`,
     `delattr`, `object.__setattr__`, and a container field changed in place outside it;
   - identity: `is` or `is not` with no `None`, `True`, `False` or `...` side, any use of `id`,
     `operator.is_`, `weakref`, and an instance built anywhere the module runs when it loads (an
     `if`, a `try`, a walrus, a default argument or a decorator included);
   - for a class without its own `__eq__` and `__hash__`, an instance as a set member, a dict key,
     an `in`, `index`, `count` or `remove` operand, hashed (`set`, `frozenset`, `dict.fromkeys`,
     `hash`), or the argument of a `functools.cache` or `lru_cache` function. What may hold one
     is what the code shows: a parameter, local or loop variable whose hint or value names such a
     class, a field holding instances, a call building one or hinted to return one, `self`, and
     any other call given or called on one (`enumerate(ns)`, `todo.pop()`, `d.items()`) unless
     it is a built-in or a function of the unit known to return something else.
   `==` stays allowed, as above; for a class without its own `__eq__` it compares identity, so
   the port's equality for such a class must compare arena indices (bridge, 5c). A graph
   class's `self` is a node like any other: its methods may pass it on (`Add(self, o)`), which
   part 1's rule refuses for other classes, as its port passes `me` on. Until 5d, analyze
   refused every graph class (bridge, diff, fuzz and gate did not port them yet); it no longer
   does. A known limit: with that rule skipped, a few uses of `self` the port cannot follow as
   written are judged portable all the same (`copy.copy(self)`, `(lambda: self)()`,
   `[self][0]`); only the verdict is loose, as diff refuses a port that gets them wrong. A
   parameter or result holding nodes in a container no index type takes (`list[Expr]`,
   `tuple[Expr, Expr]`; `tuple[Expr, ...]` is taken) is refused, with its hierarchy: bridge
   does not convert such a container of nodes yet. A bare hint (`-> list`, or none) says
   nothing about nodes, so a method returning `[self, self.a]` under one is judged portable
   and bridged as a `PythonObject` result no port can fill; diff refuses any port of it.
   5b. record. The format first (`cases.py`): `recording@4`, each class's `nodes`, `$obj` with its
   number and `$ref`, a case encoded and decoded whole in walk order, `$self` inside a method's
   result ([cases-schema.md](cases-schema.md)). Then record's worker (`_classes_worker.py`):
   - a recording with an instance of a graph class in any planned call is numbered whole
     (`recording@4`); the others are written as before, whatever else the source holds, and
     the tools number a recording's lines as its schema says, never as the source does. Within one
     call, one instance of a graph class is one value, so it is written once and `$ref`ed after,
     and a value read back is one instance again, so the call on a rebuilt instance (`rerun`,
     verify) has the same sharing;
   - a field holding instances holds one of a graph class, `None` or a tuple of them; `self` is
     `$self` anywhere in a graph class's arguments and result, and a method may return an
     instance it was given;
   - every instance a call meets, `self` included, must be as it was once the call returns (a
     change is the class's, refused), and a field that leads back to its own instance is a cycle,
     refused;
   - draws build each instance argument by its constructor, its own instance parameters too
     (a constructor's included, so a class whose constructor takes an instance it does not keep
     is now recorded, where it was left out), three calls deep before only instances without one
     are drawn: an instance built earlier in the call's arguments again (and, for a step of a
     sequence, `self` or one of its fields' nodes again, 5d), an equal one built apart, `None` for a
     parameter that may be None, and tuples. `--inputs` names an instance to give it again
     ([classes.md](classes.md));
   - `unit.classes` gives each class its `nodes` (fields holding instances, in field order) and
     its `base`.
   5c. bridge. First the arena's shape, compiler-checked (the matrix's `arena-typed-ids`): typed
   indices, a `List` per hierarchy, `arena[id]` a read-only reference. Then the stubs
   (`port.mojo`'s `Arena`, the id structs, the fields and the `me` and `arena` parameters, a
   field of two hierarchies refused, refresh's checks), then the bindings: the module's arena,
   which the bindings hold in a bound struct of their own (the port's `Arena` is only Movable, a
   bound type must be Writable) and the shim creates once; a constructor adds its node and
   returns its index; each method, getter, `_state` and function holding ids is a module function
   taking the arena and the node's index (one that builds runs on a copy of its node); the shim's
   wrapper holds the index, one per (hierarchy, index) in a `WeakValueDictionary`, with read-only
   properties, an argument taken only as a wrapper of its hierarchy, `_state` giving (hierarchy,
   index) pairs, `_from_state` taking wrappers or those pairs, and each hierarchy's length
   (`_mojo_anything_lengths()`). A graph class's shim cannot be subclassed, as a union's. A class
   that is not a graph class with a method holding ids is refused (no unit has needed one), by
   analyze too.
   5d. diff, fuzz, gate and bench take `recording@4`. First diff: the port's process decodes a
   case whole, rebuilds one node per recorded instance (so the recording's sharing is the
   port's input), and numbers the port's case by the same walk, a node met again being the same
   value (its `$ref`); its answer also holds `walked`, self and the arguments as the port rebuilt
   them, which open the numbering and must be the recorded ones. Each hierarchy's length is read
   before the call, and a node of the outcome the walk of self and the arguments did not meet,
   below its hierarchy's length then, is a difference ("a node built by an earlier call"). diff's
   tests plant the wrong sharings (a copy of a shared node, a copy of the node the call is on,
   one node for two built apart, a node an earlier call built) next to a correct port
   (`tests/fixtures/hierarchies/graph_share*`). Then fuzz, gate and bench. fuzz asks the original for fresh sequences numbered as the recording is (the
   recording decides), compares each call by diff's numbered path, and runs a sequence on one
   port node (the port worker's `chain`) a step at a time, each step a case of its own: its
   recorded self is the sequence's node, each node of that self the port's node in the same place,
   so an argument the step gives as one of them is that node. gate's near calls copy a case's
   self and arguments together and encode them as one case, self first, so the nodes they share
   stay shared; its `arena` check refuses, in the port's own Mojo files outside the block bridge
   writes, the arena's storage fields; an id built by hand (`ExprId(k)`) or its index read (`.i`,
   whatever it is read on: a field of the port's own named `i` must be renamed); another name for
   an id type or `Arena` (an import `as`, a `comptime` naming one); and any pointer, `rebind`,
   `bitcast` or origin cast: a port with graph classes takes none in its own files, everything it
   needs goes through `arena[id]` (a rule by statement or by function left ways round it: a
   generic helper, a closure, `ref[_] self`). It is syntactic: an id written out (`String(me)`,
   its `write_to`) gives its index back unseen, a known limit.
   bench decodes each call's self and arguments as one case and rebuilds them once each, self
   first, on both sides, before the clock starts, and drops each chunk's nodes from the port's
   arena after it (`_mojo_anything_truncate`, above). Last, analyze and bridge stopped refusing
   graph classes (they had, until the tools above took them); selftest got its rows, on a second
   unit beside `planted.py` (`planted_graph.py`): the sharing rows, from diff's tests, and one per
   arena rule; and a step of a fresh sequence is given, now and then, `self` or one of its
   fields' nodes again (`{"$self": true}`, `{"$of_self": [field, class]}` in the plan, recorded
   as `$self` and a `$ref` into self's walk). Step 5 is done.
6. Part 3: traits, if it is built (part 3 says what it would and would not change; until then a
   base only its subclasses use is ported as part 1's union).
7. rpylean's pure leaves (export-format parsing, names, universe levels) as a demo against
   CPython 3, the issue's first step toward its motivating target. rpylean is RPython (Python 2
   syntax); a leaf that does not run on CPython 3 as is gets a faithful CPython 3 transcription,
   said in the demo. Its other blockers (`rpython.rlib`, global caches and a mutable environment,
   big-int literals) stay out of scope.
