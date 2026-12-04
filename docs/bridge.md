# `bridge`

Generates everything around a port except the port itself: the Mojo bindings that make it a
Python extension module, and a Python shim with the original's signatures. The agent writes
only `port.mojo`.

```sh
pixi run python -m mojo_anything.bridge new path/to/unit.py --out ports/unit   # stubs, bindings, shim
pixi run python -m mojo_anything.bridge build ports/unit                       # refresh, then mojo build
pixi run python -m mojo_anything.bridge refresh ports/unit                     # after changing a signature
pixi run python -m mojo_anything.bridge check ports/unit --target path/to/unit.py   # is it what was built?
```

`new` takes `--fn NAME` (repeatable; it may name a private function, `_crc32`) and `--load-timeout`, like `record`.

`build` compiles with `mojo build --emit shared-lib --fp-mode contract=off`: Python never fuses
`a * b + c` into one FMA, and Mojo does by default, which changes the last digit of float results.

`new` first runs [`analyze`](analyze.md) on what it is about to bridge (DECISIONS.md F1, F3): it
refuses a unit judged not portable today, with each blocker at `file:line`, and leaves out, with
why, the functions `analyze` leaves out.

## Files

| File | Written by | What it is |
| --- | --- | --- |
| `port.mojo` | `new`, once; then the agent | One function per function of the original, typed from its hints. Stubs raise `NotImplementedError` naming the function. **Never overwritten**: `new` on a folder that has one keeps it. Other `.mojo` files next to it can be imported from it. |
| `bridge.json` | `new` | The original's signatures: names, kinds (positional-only, keyword-only), defaults, which parameters it changes in place; and what was left out and why. |
| `_mojo_<module>.mojo` | `refresh` | Bindings: `PyInit__mojo_<module>` with `PythonModuleBuilder`, converting each argument to the port's Mojo type and the result back. Do not edit. |
| `<module>_port.py` | `refresh` | The shim Python imports: the original's exact signatures, so keywords and defaults bind as in the original. Do not edit. |
| `_mojo_<module>.so`, `build.json` | `build` | The extension, a hash of every other file in the folder, the places the port reaches Python or native code directly, and the warnings (bridge's and the compiler's: `gate` refuses a port with any). |

## Trusting a built folder

`check` (and `bridge.check(dir, target)`, which `diff` and `gate` run) refuses a folder when:

- the folder holds a link (to a file or a folder): what it points to would be neither scanned
  nor hashed, so `build` refuses it too;
- the extension is not the one the last build made, or any file in the folder was added,
  removed or changed since: the port, helper `.mojo` files, precompiled packages, the shim,
  `bridge.json`;
- the bindings or the shim are not byte for byte what `bridge` generates from `port.mojo` and
  `bridge.json` (a hand-edited shim could call the original);
- with `--target`, `bridge.json` no longer describes the original's signatures and defaults.

The shim loads exactly `_mojo_<module>.so`, never another file with a similar name.

## What can be bridged

The same functions `record` records ([record.md](record.md#what-it-leaves-out-and-why)): a
function with nothing recorded has nothing to check its port against. Also refused: more than
six parameters (Mojo's `def_function` limit for now) and defaults that are not plain literals.
A function named with `--fn` that cannot be bridged makes `new` fail.

## Types at the boundary

| Original hint | Stub type | Accepted from Python |
| --- | --- | --- |
| `int` | `Int` | an `int` within 64 bits (not a `bool`) |
| `float` | `Float64` | a `float` (not an `int`) |
| `bool`, `str` | `Bool`, `String` | exactly that type |
| `list[T]` | `List[T]` | a `list` whose items are exactly `T` |
| `tuple[T, U]` | `Tuple[T, U]` | a `tuple` of that length and those types |
| `T \| None` | `Optional[T]` | `None` or `T` |
| `None` (return) | no return type | |
| anything else, or no hint | `PythonObject` | anything |

Conversion is strict on purpose. A value that does not fit raises `PortCannotTake` (a
`TypeError` subclass) naming the parameter and what it got; it never matches a recorded error.
`Int(py=x)` alone would turn `3.7` into `3` and `"3"` into `3`, and a port would pass cases it
does not handle. When the original takes more than one type (an untyped number gets ints and
floats), declare the parameter `PythonObject` in `port.mojo`, deal with each type in the port,
and run `refresh`. A `PythonObject` parameter or result is where the port works on Python
objects; `bridge.json` and `port.mojo` declare each one.

A parameter the original changes in place gets `mut xs: List[T]` in the stub, and the bindings
write the port's list back into the caller's own object (`xs[:] = ...`), not a copy, also when
the port raises: changes made before an exception reach the caller, as in the original. The
port works on a copy, so the same list passed for two parameters is refused
(`PortCannotTake`): the original would see both changes in one object. `refresh` warns when a
list the original changes is not `mut` in the port, and when a default cannot fit the port's
type (every call that leaves it out would be refused).

A `str` with lone surrogates cannot become a Mojo `String` and is refused too.

## Calls back into Python

A `PythonObject` parameter or result of a bridged function is a declared call back into Python:
operations on it, in that function's body, run Python code. A `PythonObject` anywhere else is a
call no type declares: one the port builds from a Mojo value (`PythonObject(x).bit_length()` in
a function whose parameter and result types have none), one in a default value, a helper's
signature or at module level, and any use of a declaring function's name from undeclared code
(a call, a reference, `port.f` from a helper, a call split over lines), in `port.mojo` or a
helper file. A bridged function defined more than once (overloads) is refused. The port's own
tests (`test_*.mojo`) may build PythonObjects and call what they test; the other ways into
Python are listed there too, and any mention of a test module in the port's other files is
listed (gate's `literals` also refuses importing one). A port that reaches Python, or
native code, any other way is not declared by any type either. `build`
reads the port's own Mojo files and lists in `build.json` (`python_calls`), with a warning:
any import from `std.python` other than `PythonObject` (so also `Python as P`), `import
std.python`, `Python.<anything>`, `external_call`, `DLHandle`, `std.ffi`, `std.subprocess`,
`popen`, `fork`, `exec*` and `system` calls, reading files (`open(`, `FileHandle`, `std.fs`, `std.pathlib`: a table read at run time is read by no check), any dunder attribute (`.__class__`, `.__getattr__`, `.__globals__`, ...: the walks
from a value to the interpreter's internals need no `Python.` at all); and every precompiled
`.mojoc` or `.mojopkg`, which cannot be read. `check` recomputes the list, so editing
`build.json` does not hide it, and `gate` refuses any not declared, with a reason, in
`python-calls.jsonl` ([gate.md](gate.md#declaring-calls-into-python)). The stubs import
`PythonObject` only when a type needs it.

The scan is a heuristic over source text. So `diff` and `gate` also run the port in a process
the kernel keeps from reading the original ([diff.md](diff.md#where-the-port-runs)).

## Raising Python exceptions

A port raises `Error("ValueError: message")`. The shim raises the builtin exception named
before the colon, with the rest as its only argument (`Error("ZeroDivisionError")` gives one
with no argument; `Error("KeyError: k")` gives `KeyError("k")`). Only `Exception` subclasses
built from one message can be raised this way. Anything else raises `PortError`, which never
matches a recorded exception: an error that names no builtin exception, `SystemExit`,
`KeyboardInterrupt`, and exceptions built from several arguments such as
`UnicodeDecodeError`. An exception raised by Python code the port called (through a
`PythonObject`) reaches the shim as a Mojo error without its type, so it also raises
`PortError`: catch it in the port and re-raise it with its name.

## Changing a signature

Edit the types in `port.mojo` and run `refresh` (or `build`). Keep the parameters in the
original's order; names may differ. Names Mojo reserves get `_` added: a parameter `ref`
becomes `ref_`, and a function `main` is `main_` in the port, still registered as `main`.
Signatures may span lines and carry comments and defaults; compile-time parameters
(`def f[T: ...]`) are refused, since the bindings need one concrete signature.
`refresh` refuses a port whose functions are missing, take a different number of parameters, or
use a type it cannot convert, and says which.

## Limits for now

- `mojo.importer` is not used: build with `bridge build`.
- Mojo's `print` writes to file descriptor 1, not to Python's `sys.stdout`; `diff` (#8) has to
  capture it there.
- No classes or methods, no `*args` or `**kwargs` (refused, as in `record`).
- Nested containers (`list[list[int]]`) and dicts stay `PythonObject`.
