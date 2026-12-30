# `bridge`

Generates everything around a port except the port: the Mojo bindings that make it a Python
extension module, a Python shim with the original's signatures, and the runtime the shim runs on.
The agent writes only `port.mojo`.

```sh
pixi run python -m mojo_anything.bridge new path/to/unit.py --out ports/unit   # stubs, bindings, shim
pixi run python -m mojo_anything.bridge build ports/unit                       # refresh, then mojo build
pixi run python -m mojo_anything.bridge refresh ports/unit                     # after changing a signature
pixi run python -m mojo_anything.bridge check ports/unit --target path/to/unit.py   # is it what was built?
```

`new` takes `--fn NAME` (repeatable; may name a private function, `_crc32`) and `--load-timeout`,
like `record`.

`build` compiles with `mojo build --emit shared-lib --fp-mode contract=off`: Mojo fuses
`a * b + c` into one FMA by default and Python never does, which changes the last digit of float
results.

`new` first runs [`analyze`](analyze.md) on what it will bridge (DECISIONS.md F1, F3): it refuses a
unit judged not portable today, with each blocker at `file:line`, and leaves out, with why, the
functions `analyze` leaves out.

## Files

| File | Written by | What it is |
| --- | --- | --- |
| `port.mojo` | `new`, once; then the agent | One function per original function, typed from its hints. Stubs raise `NotImplementedError` naming the function. **Never overwritten**: `new` keeps an existing one. It can import other `.mojo` files next to it. |
| `bridge.json` | `new` | The original's signatures: names, kinds (positional-only, keyword-only), defaults, parameters changed in place; and what was left out and why. |
| `_mojo_<module>.mojo` | `refresh` | Bindings: `PyInit__mojo_<module>` with `PythonModuleBuilder`, converting each argument to the port's Mojo type and the result back. Do not edit. |
| `<module>_port.py` | `refresh` | The shim Python imports: the original's exact signatures, so keywords and defaults bind as in the original. Do not edit. |
| `_mojo_<module>_rt.py` | `refresh` | The runtime the shim calls (type checks, errors to exceptions, `python_call`): a copy of mojo-anything's `port_runtime.py`, standard library only. Do not edit. |
| `_mojo_<module>.so`, `build.json` | `build` | The extension; a hash of every other file in the folder; the places the port reaches Python or native code directly; the packages built from source compiled into it; the warnings (bridge's and the compiler's: `gate` refuses a port with any). |

`build` compiles a copy of the folder in which `port.mojo` is `_mojo_<module>_port.mojo` and its
imports (`import port`, `from port import ...`, in the bindings and the port's own files; tests are
not compiled into the extension) name it so. Mojo names a type by its module, and Python's
bindings register one type per name in a process: compiled as `port`, two ports that both define
a class `Box` could not be imported together (the second aborts the process, #129). The
compiler's messages are read back to name `port.mojo` in the port folder and `port`. The copy is
kept in `__mojocache__/build/` (neither hashed nor scanned): a crash in the extension at run time
names its files, where `_mojo_<module>_port.mojo` is `port.mojo`, and a type error from the
bindings names `_mojo_<module>_port.Box` for the port's `Box`. Do not name a file of the port
`_mojo_<module>_port.mojo`.

## Trusting a built folder

`check` (and `bridge.check(dir, target)`, run by `diff` and `gate`) refuses a folder when:

- it holds a link (to a file or folder): the target would be neither scanned nor hashed, so `build`
  refuses it too;
- the extension is not the last build's, or any file was added, removed or changed since: the port,
  helper `.mojo` files, precompiled packages, the shim, `bridge.json`;
- the bindings or shim are not byte for byte what `bridge` generates from `port.mojo` and
  `bridge.json` (a hand-edited shim could call the original);
- with `--target`, `bridge.json` no longer matches the original's signatures and defaults.

The shim loads exactly `_mojo_<module>.so`, never a similarly named file.

## What can be bridged

The functions `record` records ([record.md](record.md#what-it-leaves-out-and-why)): one with
nothing recorded has nothing to check its port against. Also refused: more than six parameters
(Mojo's `def_function` limit for now) and defaults that are not plain literals. A function named
with `--fn` that cannot be bridged makes `new` fail.

## Types at the boundary

| Original hint | Stub type | Accepted from Python |
| --- | --- | --- |
| `int` | `Int` | an `int` within 64 bits (not a `bool`) |
| `float` | `Float64` | a `float` (not an `int`) |
| `bool`, `str` | `Bool`, `String` | exactly that type |
| `bytes` | `List[UInt8]` | a `bytes` (not a `bytearray`), copied in one go each way: about 2 µs in and 1 µs out, plus 0.1 ms per megabyte, where a list pays per item |
| `bytearray` (a parameter) | `mut List[UInt8]` | a `bytearray` (not a `bytes`), copied in and written back into the caller's in one go each: about 3 µs a call plus 0.1 ms per megabyte |
| `array.array` (a parameter) | `mut List[E]`, E its typecode's element type (below) | an `array.array` of a typecode whose items are E, copied in and written back into the caller's in one go each, as a bytearray |
| `memoryview` (a parameter) | `Span[E, _]`, E its format's element type (below) | a one-dimensional C-contiguous `memoryview` whose items are E, read in place: no copy, never written |
| `numpy.ndarray`, `numpy.typing.NDArray[...]` (a parameter) | `Span[E, _]`, E its dtype's element type (below) | a one-dimensional C-contiguous NumPy array (exactly `numpy.ndarray`) of a native fixed-width int, float32 or float64 dtype whose items are E, aligned, read in place: its buffer held for the call, as a memoryview's |
| `list[T]` | `List[T]` | a `list` whose items are exactly `T` |
| `list[list[T]]`, `list[list[list[T]]]` | `List[List[T]]`, `List[List[List[T]]]` | a `list` of `list`s, down to items exactly `T` |
| `tuple[T, U]` | `Tuple[T, U]` | a `tuple` of that length and those types |
| `T \| None` | `Optional[T]` | `None` or `T` |
| `None` (return) | no return type | |
| anything else, or no hint | `PythonObject` | anything |

Conversion is strict on purpose: `Int(py=x)` alone would turn `3.7` and `"3"` into `3`, and a port
would pass cases it does not handle. A value that does not fit raises `PortCannotTake` (a
`TypeError` subclass) naming the parameter and what it got; it never matches a recorded error.
When the original takes several types (an untyped number gets ints and floats), declare the
parameter `PythonObject` in `port.mojo`, handle each type in the port, and run `refresh`. A
`PythonObject` parameter or result is where the port works on Python objects; `bridge.json` and
`port.mojo` declare each one.

A parameter the original changes in place gets `mut xs: List[T]` in the stub. The bindings write the
port's list back into the caller's own object (`xs[:] = ...`), not a copy, even when the port
raises: changes made before an exception reach the caller, as in the original. The port works on a
copy, so the same list passed for two parameters is refused (`PortCannotTake`): the original would
see both changes in one object. `refresh` warns when a list the original changes is not `mut` in the
port, and when a default cannot fit the port's type (every call omitting it would be refused).

A `bytearray` parameter is a `mut List[UInt8]`, changed or not: a `List[UInt8]` without `mut` takes
only a `bytes`, whose copy is never seen, while a bytearray's would come back as a `bytes` or not at
all. The bindings write the port's bytes back into the caller's own bytearray, in place when the
length is the same and by `buf[:] = ...` when the port changed it, even when the port raises; a
`bytes` passed for it is refused (`PortCannotTake`). An error resizing it (a `BufferError` while the
caller holds a `memoryview` of it) reaches the caller as itself. A `bytearray` result, a bytearray
parameter with a default (never a bytearray: it would be shared by every call), or one of a method,
stays `PythonObject` (a `List[UInt8]` result is a `bytes`, and methods write nothing
back). record refuses a function that returns its bytearray argument, as it does a list.

An `array.array` parameter (#121) starts as `PythonObject` in the stub, which names it: bridge runs
before record, and a hint says no typecode. Declare it `mut List[E]`, E the element type of the
typecode the original's real calls use (record finds it in `--inputs` and `--from-tests`, and
refuses a function with no array there, or two typecodes for one parameter):

| Typecode | `b` | `B` | `h` | `H` | `i` | `I` | `l` | `L` | `q` | `Q` | `f` | `d` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| E | `Int8` | `UInt8` | `Int16` | `UInt16` | `Int32` | `UInt32` | `Int64`* | `UInt64`* | `Int64` | `UInt64` | `Float32` | `Float64` |

\* `l` and `L` are 4 bytes on some platforms (`Int32`, `UInt32`): the runtime checks the array's
item size, not its letter. An array whose items are not E is refused (`PortCannotTake`), and so is
anything but an exact `array.array` (the bindings check again before copying, for a call that
skips the shim). The bindings write the port's list back as for a bytearray: in place when
its length is the same, else by `xs[:] = ...` (a `BufferError` while the caller holds a memoryview
reaches the caller as itself), even when the port raises (then that `BufferError`, not the port's
error, reaches the caller, as for a bytearray). Without `mut`, or with another element
type, refresh refuses. Assigning a value its typecode cannot hold raises `OverflowError` in the
original (`array('i')[0] = 2**31`); E wraps in Mojo: the port checks and raises it (analyze says
so). An array result stays `PythonObject`. Refused, each with the reason: a method or constructor
taking an array (the whole class: record cannot learn its typecode yet), an array inside another
parameter (`list[array]`, `array | None`), an array default (not a literal), `u` and `w` arrays
(characters), and a function returning its array argument.

A `memoryview` parameter (#121) starts as `PythonObject` too. Declare it `Span[E, _]`, E the
element type of its format, by the same table (record learns the format from the real calls, as an
array's typecode; `@i` is `i`). The port reads the caller's memory, no copy: the bindings hold an
export of the view's buffer for the call (the C API's `PyObject_GetBuffer`), so nothing can resize
or free it meanwhile (resizing the bytearray under it raises `BufferError`), and release it when the
port returns or raises. The span's origin is immutable: a port that writes into it does not compile (short of an
`unsafe_` cast, which would write into the caller's memory, a `bytes` even),
and record refuses a function that writes into its memoryview argument. Refused at the call
(`PortCannotTake`), with the reason: anything but a `memoryview`, one of another element type, of more
than one dimension, with strides, of a non-numeric format, or released; and a view over a list,
bytearray or array the port changes (another `mut` parameter: the port changes a copy, which the
view would not see). record refuses a function returning its view, or a view over the same memory
(`v[1:]`): the port can only return a new value. `mut`, or anything but `Span[E, _]` (`ImmSpan[E, _]` too) or `PythonObject`,
and refresh refuses. A memoryview result, one with a default, a method's and one inside another
value are handled as an array's (above). The `.so` takes `PyObject_GetBuffer` from the Python
process that loads it (checked on Linux; macOS is not covered by CI).

A NumPy array parameter (`numpy.ndarray`, or `numpy.typing.NDArray[...]`) is taken the same way:
`Span[E, _]`, E its dtype's element type (`int8` to `uint64` are `Int8` to `UInt64`, `float32` and
`float64` are `Float32` and `Float64`), its dtype learnt from an `NDArray[np.int32]` hint (or
`np.ndarray[Any, np.dtype[...]]`) and the real calls, and kept in `unit.arrays`; a hint and calls
of different dtypes leave the function out (the port takes one). Refused at the call, with the reason:
anything but exactly a `numpy.ndarray` (a masked array, a matrix), another dtype (`bool`,
`float16`, complex, object, strings), more than one dimension, strides (`a[::2]`, a transpose),
a non-native byte order (`>i4` here) and unaligned items (`np.frombuffer(b, offset=1)`; the
bindings check a memoryview's alignment too); and an array over a bytearray or array the port
changes.
record refuses a function that writes into its array, or returns it, a slice of it or anything
over the same memory (`a.data`). The bindings import nothing of NumPy: the array's buffer is held
as a memoryview's. Unlike a bytearray, NumPy lets `a.resize(n, refcheck=False)` go through while
the buffer is held: a port that runs such Python during the call (through a `PythonObject`
parameter) leaves its span over freed memory. Flags the original changes (`a.flags.writeable =
False`) are not recorded, as a memoryview's read-only state is not.

A list of lists cannot be `mut`: writing it
back would put new inner lists in the caller's list, where the original changes the caller's own;
declare such a parameter `PythonObject`. A list the port changes that is also inside another
argument (a row of a list of lists) is refused too. record refuses a function whose result (its
lists, tuples and dict values) holds one list or bytearray twice, or returns a list argument that bridge converts
to a `List`, a row of one, or holds either inside it (`return xs`, even after changing it in place,
`return {"a": xs}`, `return (xs, 1)`): the port would return separate copies, which a caller who
changes them later would see. On a fresh input (fuzz, gate's held-out draws) such a call fails the
verdict. An argument the port gets as the caller's own object (`PythonObject`: a dict, a set, an
untyped one, a bare `list`) may be returned, as it is or inside another value. A port that declares
such a parameter `List` after all is not checked for this: keep it `PythonObject` if the original
returns it.

A `str` with lone surrogates cannot become a Mojo `String` and is refused too.

## Calls back into Python

A `PythonObject` parameter or result of a bridged function, or of a method of a bridged class
(the definition bridge binds: its constructor and its methods, not a special method, #158), is a
declared call back into Python:
operations on it, in that function's or method's body, run Python code. Any other `PythonObject`
is a call no type declares:

- one the port builds from a Mojo value (`PythonObject(x).bit_length()` in a function whose
  parameter and result types have none);
- one in a default value, a helper's signature (a method bridge does not bind, a union's method,
  a field) or at module level;
- any use of a declaring function's name from undeclared code (a call, a reference, `port.f` from a
  helper, a call split over lines), in `port.mojo` or a helper file; for a declaring method, its
  name after a dot (`self.m(...)`, `b.m`), wherever it comes, another struct's `m` included; for a
  declaring constructor, building the struct (`Box(...)`, `Self(...)`) and any other name for it
  (`import Box as B`, `comptime B = Box`).

A special method never declares: an operator calls it (`a + b`, `len(a)`, `a == b`) without naming
it, so its callers cannot be found. Nor does an overload bridge does not bind (a second
`__init__`), whatever its types. Since a declaring method's name counts after any dot, one named
as a method of Mojo's own types (`pop`, `insert`, `get`, `upper`) makes those calls hits too
(`self.items.pop()`): give its parameters Mojo types where the original's values allow it, or
rename the Mojo helper the port calls.

A method's result that may not fit its Mojo type is the usual case: `min_child` of a binary heap
returns `2 * index`, beyond 64 bits from index `2**62` on, so its port returns a `PythonObject`,
built from the Mojo `Int` when it fits.

A bridged function defined more than once (overloads) is refused. The port's own tests
(`test_*.mojo`) may build PythonObjects and call what they test; their other ways into Python are
listed too, as is any mention of a test module in the port's other files (gate's `literals` also
refuses importing one).

Reaching Python or native code any other way is not declared by any type either. `build` reads the
port's own Mojo files and lists in `build.json` (`python_calls`), with a warning:

- any import from `std.python` other than `PythonObject` (so also `Python as P`),
  `import std.python`, `Python.<anything>`;
- `external_call`, `DLHandle`, `std.ffi`, `std.subprocess`, `popen`, `fork`, `exec*` and `system`
  calls;
- reading files (`open(`, `FileHandle`, `std.fs`, `std.pathlib`: a table read at run time is read
  by no check);
- any dunder attribute (`.__class__`, `.__getattr__`, `.__globals__`, ...: the walks from a value
  to the interpreter's internals need no `Python.` at all);
- every precompiled `.mojoc` or `.mojopkg`, which cannot be read.

`check` recomputes the list, so editing `build.json` does not hide it, and `gate` refuses any not
declared, with a reason, in `python-calls.jsonl`
([gate.md](gate.md#declaring-calls-into-python)). The stubs import `PythonObject` only when a type
needs it.

The scan is a heuristic over source text, so `diff` and `gate` also run the port in a process the
kernel keeps from reading the original ([diff.md](diff.md#where-the-port-runs)).

## Raising Python exceptions

A port raises `Error("ValueError: message")`. The shim raises the builtin exception named before
the colon, with the rest as its only argument (`Error("ZeroDivisionError")` gives one with no
argument; `Error("KeyError: k")` gives `KeyError("k")`). Only `Exception` subclasses built from one
message can be raised this way. Anything else raises `PortError`, which never matches a recorded
exception: an error naming no builtin exception, `SystemExit`, `KeyboardInterrupt`, and exceptions
built from several arguments such as `UnicodeDecodeError`.

An exception from Python code the port runs through a `PythonObject` reaches the port as an
`Error` holding only `str(exception)`: Mojo's standard library drops the exception and its class.
Let such an error propagate and the shim raises `PortError`. To raise what the original raises,
call the Python code through `python_call`, which keeps the exception for the shim:

```mojo
var rt = Python.import_module("_mojo_textkit_rt")  # the port's runtime: _mojo_<module>_rt
var operator = Python.import_module("operator")
return rt.python_call(operator.getitem, table, key)  # KeyError('b') reaches the caller as is
```

When the port's error has the kept exception's text, the shim raises that exception itself,
with its class, arguments and cause (so `KeyError` and `UnicodeDecodeError` match too). The match
is by text: if the port catches a kept exception and later fails with an error of the same text,
the shim raises the kept one. An error the port raises in its place, with other text, is read by
its name as above. An operator on `PythonObject` values (`a * b`) is kept when written as its
`operator` function (`operator.mul`), which raises the same error; a conversion such as
`Float64(py=x)` has no Python call that fails the same way (`float("abc")` raises `ValueError`
where `Float64(py="abc")` gives a `TypeError`'s text), so it is not kept.

What the port receives from `python_call` is a `PythonError` carrying the exception's text, read
once. Mojo cannot read every text: it aborts the process when `str()` raises or gives a text that
is not valid UTF-8 (a lone surrogate), and a NUL cuts the text on its way back to Python. For such
an exception the `PythonError` carries a stand-in text, unique to it, and the shim still raises the
original. Without `python_call`, such an exception from a `PythonObject` operation aborts the
process (a fix that keeps the exception in Mojo's `Error` is proposed in
[modular/modular#7924](https://github.com/modular/modular/issues/7924)).

The shim still raises `PortError` when the exception is a `BaseException` other than an
`Exception` (`KeyboardInterrupt`, `SystemExit`), when `python_call` ran on another thread, or when
the port called back into a shim between the failure and its own error.

Each `Python.import_module` the port makes for this is a call into Python that gate requires
declared (`python-calls.jsonl`), and the declaration covers every `Python.import_module` in the
file ([gate.md](gate.md#declaring-calls-into-python)). The port's own tests import the runtime
too: gate runs them with the port folder on `PYTHONPATH`; `mojo run` by hand needs the same
(`PYTHONPATH=ports/unit`).

## Packages built from source

A port may import a community package that lags on the channel but builds from its pinned source
(the matrix's `sources`, [capabilities.md](capabilities.md#source-builds); `analyze` names it).
`bridge build` reads the port's own Mojo files for imports of those packages (a module the port
folder defines itself is the port's) and builds against them, and only them, with what they
need. No file built earlier is trusted: each package is built again, into a scratch folder, from
the pinned commit's files as the fetched repository's objects hold them (`git fsck` checks them
against their hashes, then `git cat-file` writes each blob as it is, with none of the filters or
attributes the repository's own config could set), not from the checkout's files, which could be
edited and the edit hidden from `git status`. Links and submodules are not written. gate's own build and its run of the port's
tests do the same. A package not fetched, fetched at another commit than the matrix pins, or whose
repository was changed, is refused with the command to fetch it: `capabilities source NAME --yes`, run only with the user's yes. A compiler with no
matrix of its own has no source builds (the build says which Mojo the package is for).

The package is compiled into the extension, so nothing of it ships with the port; `build.json`
records each one's repository, commit and license (`built_from_source`), and `check` refuses a
record that no longer matches the port's imports. Like a package from the channel, its own code
is not scanned for calls into Python; instead, its entry's `reaches` lists the names whose calls
read or write files, or reach Python or native code (emberjson's `read_lines`, `write_lines`,
`to_python_object`; the random and clock functions and types of `crypto` and `uuid`), and any
mention of one in the port's code (the import line included, so an alias does not hide it) is
listed with the port's own calls into Python, which gate refuses.

To run the port's tests by hand against those packages, pass the folder `capabilities source`
printed: `mojo run -I ports/unit -I <that folder> ports/unit/test_x.mojo`.

## What a port ships

A port is its folder: it needs neither mojo-anything nor anything but Python's standard library
and the Mojo runtime libraries its extension links. The extension is not committed: `bridge
build` makes it again after a clone, and it finds those libraries where the Mojo it was built
with keeps them (its RUNPATH names the pixi environment of the checkout that built it, so moving
or deleting that environment breaks it). Shipping the libraries with the port is part of
packaging (#22). Python code uses it by importing the shim with
the folder on its path. The shim loads its runtime from the file next to it, by path, under the
runtime's own name, so the port's Mojo code importing that name for `python_call` gets the same
module. Each port carries its own copy, named after its module, so ports of different modules,
built by different versions of mojo-anything, run side by side. Two folders of the same module
loaded in one process share the runtime loaded first when the copies are the same, and the
second is refused (`ImportError`) when they differ. Their extensions cannot both be loaded when
the port has a class: its Mojo type has one name in both (the second aborts the process).

`bridge check` refuses a runtime that differs from the one its version writes, as it refuses an
edited shim; `bridge build` after updating mojo-anything writes the new one. gate's
`self-contained` check refuses a port whose Mojo code names `mojo_anything`, and its
`self-contained-run` check runs the shim in a Python with only the standard library and the port
folder on its path: it imports the shim and replays the recorded calls whose arguments are plain
values (but those a known difference accepts). Each must do what was recorded
(a plain result, or the exception's type), and none may look for `mojo_anything` (an import tried
and caught counts too). This catches a port that leans on mojo-anything by accident or behaves
otherwise without it on a recorded call; a port written to tell the two runs apart some other way
is, like one that tells diff's worker from a caller, beyond what running it can show. A path no recorded call takes is not run there: diff and the held-out inputs run
in a process that has mojo-anything loaded, so record the inputs that reach every path.

## Changing a signature

Edit the types in `port.mojo` and run `refresh` (or `build`). Keep the original's parameter order;
names may differ. Names Mojo reserves get `_` added: parameter `ref` becomes `ref_`, and function
`main` is `main_` in the port, still registered as `main`. So is a class: Python's `guard` is Mojo's
`guard_`. Signatures may span lines and carry comments and defaults; compile-time parameters (`def
f[T: ...]`) are refused, since the bindings need one concrete signature. `refresh` refuses, saying
which, a port whose functions are missing, take a different number of parameters, or use a type it
cannot convert.

## Limits for now

- `mojo.importer` is not used: build with `bridge build`.
- Mojo's `print` writes to file descriptor 1, not Python's `sys.stdout`; `diff` (#8) has to capture
  it there.
- No `*args` or `**kwargs` (refused, as in `record`). Classes: see below (#64).
- Dicts, sets, and lists holding tuples or optionals stay `PythonObject`.

## Classes (#64, [classes.md](classes.md))

A class analyze judges portable becomes a **struct** in `port.mojo`, the agent's to write:
- `bridge new` writes its stub: the fields in `__init__`'s order, typed from the hints
  (`PythonObject` where none says: give it a Mojo type, gate refuses a `PythonObject` field), the
  constructor, each public and special method (`mut self`), a `write_to`, and once per file the
  `FromState` marker struct.
- One initializer is bridge's: `__init__(out self, *, from_state: FromState, var <fields>)`,
  which builds an instance from a recorded state. `refresh` checks it is exactly what the current
  fields need, and says the text otherwise.
- A method the original returns `self` from is declared without a result: the bindings hand back
  the same Python object.
- A parameter or result typed with a struct of the unit is an instance (downcast in, `alloc` out).

The bindings register each struct as a Python type with its constructor, each method (special
ones under a plain name, so the type's own slots do not answer for them), one getter per field
(`_mojo_anything_get<i>`, converting that field only), `_state()` and `_from_state(state)`. The
shim's class keeps the original's name and signatures, wraps the Mojo value, defines exactly the
special methods the original defines (`__hash__ = None` after an `__eq__` without `__hash__`),
and exposes each field as a property whose getter returns a read-only view (of a list, a list
that refuses changes, its rows too) and whose setter rebuilds the instance from its state.

**Class hierarchies** ([hierarchies.md](hierarchies.md), #85). A class with a base, or a
subclass, of the unit is bridged with its whole hierarchy (naming one class names all of it; one
class left out leaves it out, with why): a struct per class, with a stub for each method it
inherits too and for each copy `super()` calls, and a `union` of them that takes the root's name
(the root's struct gets a `_`). `refresh` checks the union's cases, as bridge writes them. The
bindings bind the union as one Python type and generate the dispatch: each call runs the struct
of the instance's class. The shim keeps each class with its base, so `isinstance` holds, and
refuses a caller's subclass.

## C units (#18)

```sh
pixi run python -m mojo_anything.bridge new path/to/unit.c --out ports/unit            # port.mojo's stubs
pixi run python -m mojo_anything.bridge build ports/unit --target path/to/unit.c --into build/unit   # lib + header
```

A C unit's port is `port.mojo` alone (and the `.mojo` files it imports): no bindings, shim or
`bridge.json`, since `diff`, `fuzz` and `gate` call its exports directly, and the folder holds
nothing else ([diff.md](diff.md#c-units-19)). `refresh` and `check` have nothing to do there.

`new` reads the declarations as `record` does (`c_unit`: the v1 types), runs
[`analyze`](analyze.md#c-units-20) and refuses a unit it blocks, and writes one stub per function
with external linkage, under the original's C name, never overwriting an existing `port.mojo`.
`--fn` repeats; a function v1 or analyze leaves out is listed with why (and refused when asked for
by `--fn`), and so is `main`: a library exports none.

| C | Mojo, in the stub |
| --- | --- |
| a scalar | its `std.ffi` name, at the target's width (`c_int`, `c_long`, `c_size_t`, `c_char`, `c_double`...), or `Int32`, `UInt8`... for the fixed-width ones, `Bool` for `bool` |
| `const char *` parameter | `ImmPointer[c_char, ImmUnsafeUntrackedOrigin]` |
| `const char *` result | `Optional[ImmPointer[c_char, ImmUnsafeUntrackedOrigin]]` (NULL is `None`) |
| a byte buffer and its length | `ImmPointer[UInt8, ImmUnsafeUntrackedOrigin]` (`MutPointer[..., MutUnsafeUntrackedOrigin]` when not `const`; the element type of `char` is `c_char`, of `void` `UInt8`), then the length's `c_size_t` |
| an out-pointer to a scalar | `MutPointer[T, MutUnsafeUntrackedOrigin]` |
| a struct by value | a `TrivialRegisterPassable` struct of the same name and fields, in C's order: one per struct, whatever its spellings (`struct point` and `point_t` are one struct) |

A function, struct, field or parameter named like a Mojo keyword (`out`, `ref`, `match`, `class`),
or like a name `port.mojo` already uses (`abort`, a function's name for a struct, a type the
signature spells for a parameter: `struct box box`), gets a trailing
`_` in Mojo. That name is not part of the C ABI: the symbol is `@export`'s, a field's place its
order. A stub aborts with `NotImplementedError: <name> is not ported yet`, which gate refuses to
call done.

An `abi("C")` function cannot raise: report an error as the original does (a return code, a NULL
result, `errno`: [languages/c.md](../skills/mojo-anything/languages/c.md#errno-is-a-result)). A C
host runs no Mojo `main()`, so Mojo's runtime is not started: a function that needs it (its thread
pool, async tasks) calls `initialize_runtime()` (from `std.runtime`) first. Most ports need none,
and the stubs leave it out.

`build` compiles `port.mojo` with `mojo build --emit shared-lib --fp-mode contract=off` into
`--into`, as `lib<unit>.so` (`lib<unit>.dylib` on macOS, its install name `@rpath/...`, signed
again), and writes `<unit>.h` next to it. `--into` is neither the port folder (it holds only
`.mojo` files) nor the unit's own folder, and a `<unit>.h` there that bridge did not generate is
never replaced: the generated header has the original's name, and the original's must survive.

Mojo emits no header; this one is generated from the original's declarations of the functions the
library exports (a function not ported yet is listed, and left out of the header), with the
structs they pass defined once each as the original names them (`struct box`, a typedef, its other
spellings typedefs of it) and the standard headers their types need. It holds those functions
only: the original's globals, macros and enums are not part of a port. Before writing it (the
library and the header are replaced together), the C compiler checks it: alone, with `CFLAGS` and
as C99, and its prototypes in one translation unit after the original's source, where a prototype
that differs from the original's declaration is an error. The header says what the original
declares, not what `port.mojo` exports: that the port takes and returns the same is what `diff`,
`fuzz` and `gate` check, so run them first.

A C host builds against the header in place of the original's and links `-l<unit>`:

```sh
cc host.c -I build/unit -L build/unit -l<unit> -Wl,-rpath,"$PWD/build/unit"   # or '$ORIGIN/...' relative to the host
```

The library needs Mojo's own runtime libraries (`libKGENCompilerRTShared.so` and others), found
through the absolute `RUNPATH` Mojo gives it: the `lib` folder of the environment that built it.
It runs where that environment is; a host shipped elsewhere ships those libraries too.

`tests/test_c_bridge.py` builds `tests/fixtures/c_host/host.c` against the original's header and
library and against the generated ones, and checks that both print the same.

There is no static library: Mojo emits none.
