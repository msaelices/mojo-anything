# `record`

Runs the original on generated edge cases and your own inputs, and records what each call
returned or raised, printed, and left in its arguments (`cases.jsonl` and `recording.json`, see
[cases-schema.md](cases-schema.md)).

> **Recording runs the original's real code.** Work on a copy of the project, and point anything
> with side effects (files, databases, network) at test resources.

```sh
pixi run python -m mojo_anything.record path/to/unit.py --out recordings/unit
pixi run python -m mojo_anything.record colorsys --out recordings/colorsys      # an importable module
pixi run python -m mojo_anything.record path/to/unit.py --out recordings/unit --from-tests tests/
pixi run python -m mojo_anything.record path/to/unit.py --out recordings/unit --from-tests 'tests/test_x.py -k fast'
```

| Option | Meaning |
| --- | --- |
| `--fn NAME` | Record only this function (repeatable). Default: every public function defined in the unit; a private one (`_crc32`) only when named. |
| `--inputs FILE` | Extra calls, one per line: `{"fn": name, "args": [...], "kwargs": {...}}`, values encoded as in the schema, or a sequence on a class (`{"seq": ...}`, see Classes). `"src": "inputs"`. |
| `--cases N` | Generated cases per function (default 200). `0`: only `--from-tests` and `--inputs`. |
| `--from-tests ARGS` | Also record the calls the original's own tests make. Pytest arguments as one string: `tests/`, `'tests/test_x.py -k fast'`. `"src": "tests"`. |
| `--test-calls N` | Distinct test calls kept per function (default 500), sampled across the run. |
| `--tests-timeout SECONDS` | Limit for the whole test run (default 600). |
| `--seed S` | Generator seed (default 0). Same unit, seed and count give the same `cases.jsonl`. |
| `--timeout SECONDS` | Limit per call (default 5). Longer is recorded as a timeout; the original is restarted. |
| `--load-timeout SECONDS` | Limit for importing the unit in each process (default 60), apart from calls. |
| `--messages` | Compare exception messages too, not only types. |
| `--float-tolerance X` | Accepted relative float difference, decided by the user. Above 1e-6 also needs `--allow-large-tolerance`. |

## What it generates

From type hints when present (`int`, `float`, `str`, `bool`, `bytes`, `bytearray`, `array.array`, `memoryview`, `numpy.ndarray` (and `numpy.typing.NDArray[...]`), `None`, unions, `list`,
`tuple`, `set`, `dict`, `Literal`). Edge values first: 0, ±1, 32- and 64-bit boundaries and beyond;
±0.0, halves, thirds, smallest and largest floats, NaN, infinities; empty, non-ASCII, combining,
Turkish, Arabic-Indic digit and emoji strings, and code points from every Unicode plane, among them
pairs that share their low 16 bits (`A` and U+10041). Then seeded random draws, strings included,
whose characters also come from every plane, and bytes (empty, NUL, all 256 values, random runs of
up to 300; a bytearray holds the same, a new one for each call). An `array.array` parameter takes
the typecode of the arrays the real calls give it (`--inputs`, `--from-tests`): a function with
none, or with two typecodes for one parameter, or with an array inside another parameter
(`list[array]`, `array | None`), is left out with that reason; a malformed `$array` line in
`--inputs` fails the record with its own reason. Its arrays, a new one
each call, hold the typecode's range ends and small values (a float32's for `f`), up to 40 items;
`unit.arrays` in the recording keeps each parameter's typecode for fuzz and gate. A `memoryview`
parameter is the same, its format from the real calls (one 1-D C-contiguous view of a numeric
format: a real call with another, strided or 2-D say, leaves the function out with that reason);
its values are views over new arrays, and a function that writes into its view fails the record (the
port reads it only). A NumPy array parameter is the same, its dtype from an `NDArray[...]` hint and the real calls (1-D,
C-contiguous, aligned, a native fixed-width int, float32 or float64); its values are new arrays. A third of the calls omit parameters with defaults, to exercise them. One in eight gives
same-typed parameters equal values (as copies), to reach `a == b` branches and grey colors.

Without a hint, a parameter takes its default's type, or is a number when the body only does
arithmetic and comparisons with it; every fourth numeric case then passes a real int, which exposes
float-only ports. Otherwise it gets mixed types (`int(s)`, `s * "ab"` or `s.lower()` do not make it
a number). If over half a function's cases raise, `record` warns that the input types are probably
wrong: add hints or `--inputs`.

## Calls from the original's tests

`--from-tests` runs pytest with a plugin that wraps the unit's public functions before collection,
so `import unit` and `from unit import f` both reach the wrapper. It notes the arguments before the
call, then calls the original unchanged; the tests see no difference.

- Only the tests' own calls are captured, not the unit's calls to itself during one (recursion, one
  public function calling another), even from a callback the test passed in. Later calls, from a
  returned generator or a started thread, are captured: they are real calls.
- While any thread is inside the unit, the recursion limit is raised by the wrapper's frames, so
  deep recursion behaves as without it; a limit the unit sets itself is kept.
- If the tests import the unit's file again under another name (`pkg.unit` next to `unit`), calls
  through that copy are invisible and `record` fails: record under the name the tests use.

- Only arguments are kept. Each captured call reruns like a generated one, in fresh processes, so
  mocks, monkeypatching and fixtures never reach the recording. A call that needed a fixture (a
  temporary file, a patched clock) records what the original does without it.
- Repeated calls count once. Past `--test-calls`, the kept calls are a seeded sample of the whole
  run, not the first ones (usually a suite's simplest).
- Arguments are kept as passed: explicit `None` differs from omitted, keywords stay keywords.
- Calls with unrecordable arguments (a callback, an open file, a self-containing value, an object of
  another type) are skipped and counted by reason.
- With `--cases 0`, a function no test or input calls has no cases: it is listed as left out, and
  `record` fails if `--fn` named it.
- No `__pycache__` or `.pytest_cache` is written into the project. One process (pytest-xdist off),
  fixed `PYTHONHASHSEED`, so the same seed keeps the same sample. On `--tests-timeout`, everything
  the tests started is stopped.
- Failing tests: `record` warns and goes on. Tests that cannot run, collect nothing or never call
  the unit: it fails. Calls to left-out functions are counted, not recorded.

The sidecar's `unit.from_tests` keeps the pytest arguments (paths relative to the working
directory) and those counts.

## What it leaves out, and why

A function whose behavior a recording cannot capture is left out, with its reason. The check covers
the body, names imported inside it, and the project's own functions it calls (in the unit or a
sibling module, methods of its classes and of module-level instances, also through
`functools.cache` and `lru_cache`):

- generators, async functions, `*args` or `**kwargs`;
- a parameter that is called (a callback), or typed `Callable`;
- the environment: `os.environ`, `os.getenv` (also imported by name), `os.getcwd`, `os.getuid`,
  `os.path.expanduser` and the like;
- the machine or user: `getpass`, `socket`, `platform` (except its Python version), `pwd`,
  `subprocess`, `shutil`;
- an attribute looked up by computed name (`getattr(os, name)`), which cannot be checked;
- the clock or random: anything from `time` (except `sleep`), `random`, `uuid`, `secrets`, and
  `datetime.now()`, `date.today()` and kin (`--pin-clock` will come later);
- module state changed after import: a name some function rebinds through `global`, assigns into,
  or mutates with `append`, `update` and the like. A read-only module-level table is fine;
- a mutable default argument.

Then **every call runs again** in a second fresh process, shuffled, twice in a row. A function
whose results differ reads something besides its arguments (a module-level object or counter, a
cache) and is left out. One that times out only in some runs is left out with its own reason: raise
`--timeout`.

Files the calls open and folders they list are watched. A data file or listed folder in the unit's
folder joins the fingerprint, so changing it makes the recording stale. The import system listing a
folder for an import inside a call is not fingerprinted (else adding a file next to the unit would
make the recording stale). A module a call failed to import (an optional speed-up) is
fingerprinted as absent: if it appears later, the recording is stale. Reading a file anywhere else
(outside Python's own installation) depends on the machine: the function is left out.

A function no call of which returned with an outcome record can hold is left out too, with the
first such call's reason: one that returns an instance of a class or a plain `object()`, or that
leaves an argument record cannot hold. Its calls that raised, timed out or crashed go with it, and
the rest of the unit is recorded. One that also returns values record can hold is not left out: the
recording fails (below). analyze leaves out a function that returns an instance of a class
hierarchy, but it may call the others portable: then name the recorded functions to bridge with
`--fn`, or gate fails on the one bridged and not recorded.

A function named with `--fn` is never left out silently: `record` fails and says why.

## When it refuses to write

`record` writes the whole recording or nothing, under a per-unit lock, keeping the previous one on
failure. It fails when:

- a call cannot be recorded (a result or argument the schema cannot hold), and its function also
  returned values that can, or is called from `--inputs`: nothing is dropped silently;
- the same call gave two outcomes (the original is nondeterministic);
- a case's decoded values contain the value of a secret-named environment variable (`*TOKEN*`,
  `*SECRET*`, `*PASSW*`, `*API_KEY*`, ...);
- an `--inputs` line is malformed, has keys other than `fn`, `args`, `kwargs`, names an unrecorded
  function, or does not fit its signature;
- a case contains your home directory, working directory, user name or host name (an environment
  read the checks above missed);
- every call to a function timed out (no behavior to record);
- the unit cannot be imported within `--load-timeout`;
- the recorder itself fails on a call: a mojo-anything bug, never the original's behavior.

## How it runs the original

In fresh, separate Python processes, file descriptor 0 on `/dev/null`, each importing the unit under
`--load-timeout` before any call. Calls get fresh copies of their arguments, so the recorded input
is the value before the call. A dying process is recorded as a crash with its signal or exit code.
A timed-out or crashed call has nothing to read back: `args_after` repeats the input and `diff`
does not compare it.

Output is captured from `sys.stdout` during the call. Not recorded: standard error, writes to file
descriptor 1 directly (C extensions), thread output after the call returned.

The fingerprint covers, by content, the unit's file and every module it imported outside the
standard library (compiled extensions and lazy imports during calls included), plus Python version,
platform, time zone and locale. Paths are relative to the unit's folder or the Python environment
(`{python}/...`), so the recording holds no home directory and matches on another clone.

## Classes (#64, docs/classes.md)

A public class (or one `--fn` names) is recorded by **sequences of calls**: a constructor with
generated arguments, then up to 8 of its public and special methods chosen at random, so methods
run on states only several calls reach. Each call is a case with the instance's fields before
(`self`) and after (`self_after`); the recording is `recording@2`, with each class's qualified
name and fields in `unit.classes`. An argument hinted with the class, or the `other` of a binary
special method (`__eq__`, `__add__`), is an instance made by a constructor call of the plan.

A class is left out, with why, when:
- it has a base from outside the unit (see hierarchies below), `__slots__`, a property or a static or class method, or a method fails the rule a
  function gets (the environment, the clock, mutable module state, `*args`), or takes an
  `array.array`, a `memoryview` or a NumPy array (its typecode cannot be learnt yet);
- a state breaks the rule on fields: each holds a deeply immutable value, exactly a list, dict or
  set of them, or a list of such lists with no row twice (checked on every state, the instances
  among the arguments and results too);
- a call does something else on an instance rebuilt from its recorded fields (without calling
  `__init__`): its behavior depends on state the fields do not hold;
- the two runs differ, as for functions.

**Class hierarchies** ([hierarchies.md](hierarchies.md), #85). A class whose one base is a class
of the unit is recorded with its whole hierarchy, root first: naming one class names all of it,
and one class left out (for any reason above) leaves the hierarchy out. Each class's calls are
recorded under it, its inherited methods included; an argument hinted with a base is an instance
of any class below it, each built by its own constructor. Refused besides: a class whose base is
from outside the unit or that has several, a hierarchy a class outside the unit's source
subclasses (checked on `__subclasses__()` after the unit is imported: it must be closed; a
subclass only the unit's tests define is not seen, and the shim refuses it when defined), and a
state whose fields come in another order than `vars` gave first (a union case has one). The
recording is `recording@3`, each class naming its `base` in `unit.classes`.

`--inputs` takes sequences on a class: `{"seq": {"cls": "Stack", "init": [args, kwargs], "steps":
[["push", [1], {}], ...]}}` (fuzz prints such a line for what it finds); never a bare `self`, so
every state is one the original reaches. Not yet for classes: `--from-tests`.

## C units (#19)

```sh
pixi run python -m mojo_anything.record path/to/unit.c --out DIR [--fn NAME] [--inputs FILE] [--cases N]
```

The unit is compiled as a shared library with the system compiler (`CC`, default `cc`) and the
project's `CFLAGS` (default `-O2`), headers next to it found first (`-iquote`). Its functions are
those with external linkage it defines (not `static`), read with pycparser from the source
preprocessed against `mojo_anything/c_headers/`, a stand-in for the libc headers pycparser cannot
read (a header it lacks fails the record with its name). Each parameter and result must be one v1
checks, else the function is left out with the reason:

| C | A case holds |
| --- | --- |
| a scalar: `int8_t` ... `uint64_t`, `char`, `short`, `int`, `long`, `long long` (and unsigned), `size_t`, `ssize_t`, `bool`, `float`, `double` | an int (refused when it does not fit the type: ctypes would wrap it), a bool, a float (a `float` exactly representable in 32 bits) |
| `const char *` | a `bytes` without NUL; a result may be NULL (`None`) |
| a byte buffer and its length: `(const uint8_t *p, size_t n)` (`char`, `unsigned char`, `void` too; a `size_t` right after it named like a length: `len`, `n`, `size`, `count`, `nbytes`, `*_len`...) | one `bytes` (a `bytearray` when not `const`, whose content after the call is recorded); the length is its length, never passed apart |
| an out-pointer to one non-byte scalar (`int *out`, with no length after it) | its value before the call; `args_after` holds what the call wrote |
| a struct of scalars, by value, laid out as its fields in order with natural alignment | a dict of its fields, in order |

A `size_t` after a `const char *` that is not named like a length (`seed`, `flags`) is a scalar
of its own, and so is a bound (`maxlen`, `limit`, `cap`). A mutable `char *` without its length (a string changed in place), a pointer to
several scalars (a length-like integer before or after it: `int32_t *xs, size_t n`), a packed or over-aligned struct (checked against the
compiler with `_Static_assert`), and a K&R definition are refused. `char`'s signedness is the
compiler's, with its flags (`-funsigned-char`). Each buffer, string and out-cell ends where an
inaccessible page starts: the original reading or writing past it is a recorded `SIGSEGV`, not
a value read from whatever was there; a `const` one is read-only, so writing to it crashes too.
An inaccessible page precedes it as well, and the rest of its pages holds random bytes: writing just
before it is the crash `wrote outside a buffer`. Reading just before a buffer is not caught.

Other pointers, arrays, unions, enums, function pointers, varargs and structs holding anything but
scalars are refused. Each call runs in a child forked from a worker process that loaded the
library once (in `--load-timeout`), with the locale pinned to C, stdin empty and C's stdout
line-buffered: what it returned with `errno` after it (set to 0 before), what it printed on
stdout (before a crash, up to its last newline; what the library printed while loading is not),
the arguments after it; a signal is `crash` (`SIGSEGV`), a call that ends the process is
`crash: "exit N"`, one that does not finish is `timeout` (what it printed is not kept: it depends
on how far it got). A process the call forks does not report. Every call runs twice, in two
worker processes: a function whose two runs differ in any way, a timeout in one included, is left
out (the clock, `rand`). A call that prints bytes that are not UTF-8 is
left out with a warning, since a recording is text; a function every call of which does so is
left out, and an `--inputs` call that does fails the recording. More than a fifth of a function's calls crashing is warned about: undefined behaviour, which
`diff` counts apart. `--inputs` takes `{"fn": name, "args": [...]}` lines, values encoded as in
[cases-schema.md](cases-schema.md), each recorded once; one that does not fit its C type fails the
record. A function the stand-in headers compile in and libc's headers compile out fails the
record; one the other way round (exported, not read) is warned about. The
recording is `recording-c@1`. `diff` and `fuzz` check a port of it ([diff.md](diff.md#c-units-19),
[fuzz.md](fuzz.md#c-units-19)), and `gate` decides whether it is done ([gate.md](gate.md#c-units-19)).

## Limits for now

- The checks are best-effort: they follow the project's code, not the standard library or installed
  packages. A function reading the clock through a library (`email.utils.localtime()`) that gets the
  same answer in both runs (the year) is recorded. `--pin-clock` will close that; until then,
  `gate`'s re-run of the original on every recorded call (`recording-rerun`) catches a recording
  that no longer matches.

- A unit is imported as a top-level module: a package module using relative imports cannot be
  recorded yet.
- `--pin-clock` is a follow-up.
