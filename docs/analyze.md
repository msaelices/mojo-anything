# `analyze`

Says, before any port, whether the installed Mojo can port a unit, and why not. It is blocking
(DECISIONS.md F1): `bridge new` runs it and refuses a unit judged not portable.

```sh
pixi run python -m mojo_anything.analyze path/to/unit.py            # one unit
pixi run python -m mojo_anything.analyze path/to/unit.py --fn name  # only these functions/classes
pixi run python -m mojo_anything.analyze src/                       # every .py file, best first
pixi run python -m mojo_anything.analyze src/ --json                # the same, for agents
```

Exit status: 0 every unit can be ported, 1 one cannot, 2 a target could not be judged (a missing
file; the other targets are still reported).

## Verdicts

| Verdict | Means |
| --- | --- |
| `portable` | every function to port has a Mojo form, community packages that import included |
| `portable with calls into Python` | it needs calls back into Python, each listed; the port declares them (DECISIONS.md S3, [gate.md](gate.md#declaring-calls-into-python)) |
| `not portable today` | a blocker, named at `file:line` |

The unit is the functions to port: those named with `--fn`, else every exported function (public,
defined in the file; a private one, `_crc32`, only when named; a unit of only private functions
says so). Without `--fn`, a function that cannot be ported is **left out**, with why, as `bridge`
leaves it out, and the verdict covers the rest. With `--fn`, it blocks the unit.

Each finding has a kind:

| Kind | Effect on the verdict |
| --- | --- |
| `blocks` | not portable today |
| `python` | a call into Python: a module with no Mojo form and no community package that imports, an installed package, a parameter or result whose hinted type has no Mojo form, reading files |
| `package` | none, but the port needs the named community package: one that imports from the channel, or one that lags there but builds from its pinned source (the matrix's `sources`, docs/capabilities.md): the finding then gives the command to build it, run only with the user's yes |
| `risk` | none: a trap to port with care, with the matrix's note (`/` on ints, slices, `round`, a missing type hint, ...) |
| `speed` | none: with `--speed`, the original does so little work per call that porting the function alone is unlikely to be much faster (below) |

Community packages' statuses come from a stored snapshot (docs/capabilities.md). When a
finding names one, the header says the snapshot's date and age; the JSON has them under
`packages` (`fetched`, `age_days`). The weekly job (docs/capabilities.md) commits a snapshot only
when something in it changed, so its date is that of its last change, not of its last check.
`--live-packages` checks every package the matrix names for a Python module on the channels as
analyze runs (it downloads, as `capabilities packages` does, and leaves the stored snapshot as it
is); those findings then say "checked on the channel now", and `packages.live` lists them.

## What decides

The rule is shared with `bridge` (DECISIONS.md F3):

1. **The language.** `.py` units are judged as below, `.c` units as in [C units](#c-units-20);
   a header (`.h`) and any other language are refused (S1). A file that cannot be read or parsed
   is refused at the error, never skipped.
2. **What `record` can observe** (F4). The rule `record` and `bridge` apply, run in the worker
   next to the original: generators, async, `*args`, callbacks, the environment, the clock and
   random, mutable defaults, changing module state. A unit that cannot be imported is refused.
3. **The capability matrix** for the installed Mojo ([capabilities.md](capabilities.md)). Each
   function is scanned with the project code it reaches: helpers, classes it uses, module-level
   values it reads (`WORD = re.compile(...)` needs a regex), names from star imports, code of
   sibling modules. Standard-library modules are never scanned as project code, even for a unit
   among them: the matrix judges them. A function not defined by a `def` analyze can read is not
   portable. Constructs weigh by status:
   - a `trap` is a risk;
   - an `unsupported` one goes by its `fallback`: `rewrite` a risk, `python` a call, `none` a
     blocker (inheritance, generators, async, module-level state);
   - a class that is an exception or an `Enum` is judged by its trap, not as a hierarchy.
   - **Graph classes** (docs/hierarchies.md, part 2): a class with a field holding an instance of
     the unit's classes, the classes it holds, and their hierarchies, are judged by `graphs.py`:
     immutable after `__init__`, no identity used. Their port takes the module's arena: a
     function holding their instances is judged as theirs, and a class that is not one of them
     but whose methods take or return their instances is blocked (bridge does not bind it).

   Each imported name is looked up: a `partial` stdlib module is a risk; a `missing` one is a
   risk where the matrix says `fallback: rewrite` (`enum`, `collections.defaultdict`), else a
   package (if a community candidate imports, or builds from its source) or a call; an installed package is a call. A module
   imported in a `try` that catches `ImportError` (an optional accelerator) and not installed
   where the original runs is a risk: the original takes the path without it. "Where the original
   runs" is the tools' environment: NumPy (2 or later) is installed there (#121, a NumPy array
   parameter), so a unit's `try: import numpy` takes the NumPy path, which record records (with
   that NumPy; its files join the fingerprint, so another version makes the recording stale).
4. **The boundary.** A parameter or result hinted with a type `bridge` cannot convert crosses as
   a `PythonObject`: a call. An `Int` there may overflow: a risk.

5. **Classes** (#64, docs/classes.md). Each public class, or each one `--fn` names,
   is judged as a whole by `classes.plan_class`, then each method's body is scanned as a
   function's. What gate cannot check is refused here, by what is allowed rather than by a list
   of what is not:
   - **Structure**: no base from outside the unit, class decorator, metaclass, `__slots__`,
     special name as a class attribute, decorated method, special method outside the design's
     table, `*args`, mutable default, or function or class defined in a method.
   - **Hierarchies** (docs/hierarchies.md, #85): a class with a base or a subclass in the unit is
     judged with its whole hierarchy, which is ported or refused whole (naming one class with
     `--fn` names all of it; each class's `base` is in the report). Each class is judged as one
     class with what it inherits (`hierarchies.flatten`): its `__init__` takes the base's in place
     of the `super().__init__(...)` call, which must be a statement of its own body, run once, so
     its fields come in the order `vars(obj)` has; its methods are the nearest up the chain, each
     `super().m(...)` the ancestor's; its class attributes the values it sees. Refused: several
     bases, `__init_subclass__`, `super()` in any other form (or inside a lambda or a generator
     expression), a method reading a field the class's `__init__` never assigns, a name that is a
     method in one class and a value in another, a private `__x` name (Python mangles it per
     class, not modelled yet), an `isinstance` mixing the hierarchy's classes with others or naming
     them through a value or a parameter. A base's parameter takes the call's argument only when
     that changes nothing (a name, a constant, or a pure expression used once); any other is the
     value the base receives, judged by the base parameter's hint as the base on its own is. A
     function of the unit that builds or reads a hierarchy's instances is left out (`hierarchy
     instances`), unlike one using a class on its own; a hierarchy from another module, or with a
     base from outside the unit, is the `inheritance` construct.
   - **Fields**: assigned by `__init__` on every path; none added or deleted elsewhere, by the
     class or by code of the unit holding an instance; `__init__` neither calls a method nor lets
     `self` escape. Private names are keyed as Python stores them (`_Bag__n`).
   - **Each field's kind**: a *scalar* (immutable values), a *container* the class builds itself
     (a literal, `list(...)`, `sorted(...)`, `.copy()`), or *untyped* (a parameter kept as given).
     A value of any other kind (the caller's list, `xs or []`, `[xs]`, another field) blocks.
     record checks, in every recorded state, that scalars and untyped fields hold immutable
     values and containers immutable elements.
   - **Where a container may appear**: only as the receiver of a method that does not hand it out
     (`append`, `pop`, `get`, not `keys()`), an index's base, an argument of a built-in that keeps
     nothing (`len`, `sorted`, not `map` or `zip`), a loop's iterable or an eager comprehension's,
     in a comparison, or as an argument of the class's own method that uses it the same way.
     Anywhere else (returned, stored, in a display, a lambda, a generator, `:=`, unpacking) it
     blocks. A plainly mutable element stored in it blocks too (by `append`, `insert`, `extend`,
     `+=`, an index however deep, a display, a comprehension or `[x] * n`; inside a tuple or
     either branch of an `if` expression; through a local only ever bound to it): a module-level
     list or a row of a module-level display (the field and the module would hold one object), a
     row of a parameter hinted as a list of lists, or any container `[x] * n` puts in every place.
     Except a row the class builds itself in a list field (a list display or comprehension,
     `list(...)`), down to three levels of lists counting the field: a list of lists, whose rows
     record checks in every state (none twice, none shared with another field, an instance, an
     argument or a result). Not judged here, so left to record, which checks what each state
     holds: a name imported from another module, a loop's or a comprehension's variable over a
     shared list (`for r in TABLE`), a local bound by unpacking or `:=`, `extend` with a
     parameter, and a row of a parameter hinted as a dict or a tuple. A field annotated with more
     than three levels of lists blocks, as does a method's parameter hinted so whose value it
     stores in a field: a port's type stops at `List[List[List[T]]]`.
   - **Where `self` may appear**: as a receiver, a method's whole result, `isinstance`'s argument
     or in a comparison (not `is`); never passed, stored or printed.
   - **State the fields do not capture**: module-level values that are not immutable constants,
     read by a method or a function it calls; `global`; class attributes assigned anywhere.
   - **Python's defaults**: the default `repr` and `hash`, a `__hash__` built on `hash()`, the
     class machinery (`__dict__`, `type(self)`, `setattr`).

   Not checked here, and seen by gate instead: an `__eq__` or `__bool__` returning something other
   than a bool (the recorded result differs from the port's). The report lists each class's
   `fields` (in `__init__`'s order), their `kinds` and `methods`, and `ported_classes`.

For a Mojo without a matrix (a nightly), the newest older matrix is used and the report says so.

A finding shared by several functions is listed once, with every function and line.

## Work per call

A port is called through the bridge: arguments converted in, result out, through a Python shim.
That costs about 400 ns a call with scalar arguments (`bench` measured 360 to 830 ns on
colorsys's and bridgekit's ports), plus about 200 ns per list, tuple, set or dict item converted;
strings are cheap, and a `bytes` costs about 2 µs in and 1 µs out
plus 0.1 ms per megabyte (one copy), a `bytearray` about 3 µs a call, in and back, plus 0.1 ms per megabyte. A function whose original does less work per call than three such crossings
is unlikely to be much faster ported alone, however fast its Mojo: port it with the loop that
calls it.

`--speed` estimates this. It **runs the original's code**, as `record` does:

- Each function to port runs on 50 generated calls, or with `--inputs FILE` (record's format,
  one unit) on up to 50 of its real calls (names and values checked first). Those that return
  are timed as `bench` times, but short and unpinned: an estimate.
- Generated inputs are small (a few items per list, short strings), so a finding on them says
  so: check it against the sizes the function really gets.
- Each function runs in its own worker, in a scratch folder (relative paths land there), output
  discarded, memory capped at 4 GiB above what it has. A call over 0.1 s, a first pass over 2 s,
  calls already far above the threshold, or a function still running after 30 s (C code the
  limit cannot interrupt) end the estimate: that is work enough.
- A function another ported function calls is not judged (its caller crosses the bridge), unless
  they call each other. A function no call reaches gets an informational line, not counted in the
  ranking.

`bridge new` never times.

## Ranking

Units are listed best first: by verdict, then fewest blockers, calls into Python, functions with
too little work per call (with `--speed`), packages and risks.

## C units (#20)

```sh
pixi run python -m mojo_anything.analyze path/to/unit.c [--fn NAME]
```

The unit is the `.c` file's functions with external linkage (a `static` one is a helper, ported
with its callers). There is no fallback to C inside a port, as there is to Python for a Python
unit: every dependency is ported too, or reached through `external_call` into the C library. So
the verdict is `portable` or `not portable today`, never "with calls". Without `--fn`, a function
that blocks is left out, with why, as for Python.

| Blocks a function | Why |
| --- | --- |
| `signature` | record cannot call it: varargs, an array, a union, a callback, a pointer result, a buffer without its length, a bit field, a struct not laid out as its fields in order (`#pragma pack`, `packed`) |
| `state` | it keeps state between calls, which a recording (each call from the state at load) does not show, and so a port that forgets it would match. Found conservatively: it writes a non-const file-scope variable or a non-const `static` local (through `*p`, `p->f`, an index, `++`, `&`), hands one to a call that can write it (an array, a pointer to non-const, `&x`: `memset(table, ...)`), calls through a file-scope function pointer, or reads `errno` before setting it; itself, or a function it calls, in its source or the unit's own headers |
| `setjmp` | it calls `setjmp`/`longjmp` (or `sigsetjmp`) |
| `dependency` | it calls a function neither the unit nor the C library (libc, libm) defines: the shared library is linked with every symbol required (`-z defs`), and each one missing is named, undefined weak symbols too |
| `macro` | no line of the source spells its definition: a macro generates it (not checked in a source with `#line`) |

A function-like macro in the header that declares the unit's functions is there for callers: API
a port cannot export, so it blocks the unit (make it a function, or move a helper into the `.c`
file or a private header). One in a header that declares none of them is a helper: a risk. Macros are read as the preprocessor sees the header (`#if 0` and
comments respected); "the unit's own headers" are those `cc -MM` lists outside the C library,
wherever they are. Inline assembly anywhere in the source (comments and strings aside) blocks it
too.
The risks, each at its line: `%` (C truncates, Mojo floors), `/` (division by zero, `INT_MIN /
-1`), `<<` and `>>` (shift counts, negative values), reading a file-scope variable nothing writes
(port it as a constant), and C library calls whose edge cases a port must copy (`strtol`,
`strtod`, `atoi`, `toupper` and the `is*` family, `printf`, `memcpy`, `rand` and `srand`). The traps, with C
and Mojo examples, are in [languages/c.md](../skills/mojo-anything/languages/c.md). `--speed`
times Python units only.

## Limits

The scan reads code, not types: `/` is a risk wherever it appears, since it is wrong only on ints
(in C too: a float division is listed as well).
Names reached other than by name (`getattr`, a dict of functions) are not followed; `record`
refuses computed attribute lookups.
