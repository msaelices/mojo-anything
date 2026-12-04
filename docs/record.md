# `record`

Runs the original on generated edge cases and on your own inputs, and writes what each call
returned or raised, printed, and left in its arguments to a recording (`cases.jsonl` and
`recording.json`, see [cases-schema.md](cases-schema.md)).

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
| `--fn NAME` | Record only this function (repeatable). Default: every public function defined in the unit; a private one (`_crc32`) is recorded when named. |
| `--inputs FILE` | Extra calls, one per line: `{"fn": name, "args": [...], "kwargs": {...}}`, values encoded as in the schema. Recorded with `"src": "inputs"`. |
| `--cases N` | Generated cases per function (default 200). `0` records only `--from-tests` and `--inputs`. |
| `--from-tests ARGS` | Also record the calls the original's own tests make. Pytest arguments as one string: `tests/`, `'tests/test_x.py -k fast'`. Recorded with `"src": "tests"`. |
| `--test-calls N` | Distinct test calls kept per function (default 500), sampled across the whole run. |
| `--tests-timeout SECONDS` | Limit for the whole test run (default 600). |
| `--seed S` | Generator seed (default 0). The same unit, seed and count give the same `cases.jsonl`. |
| `--timeout SECONDS` | Limit per call (default 5). A call that runs longer is recorded as a timeout and the original is restarted. |
| `--load-timeout SECONDS` | Limit for importing the unit in each process (default 60), counted apart from the calls. |
| `--messages` | Compare exception messages too, not only their types. |
| `--float-tolerance X` | Accepted relative float difference, decided by the user. Above 1e-6 it also needs `--allow-large-tolerance`. |

## What it generates

From type hints when the function has them (`int`, `float`, `str`, `bool`, `bytes`, `None`,
unions, `list`, `tuple`, `set`, `dict`, `Literal`). Edge values come first: 0, ±1, 32- and 64-bit
boundaries and beyond; ±0.0, halves, thirds, the smallest and largest floats, NaN and infinities;
empty, non-ASCII, combining, Turkish, Arabic-Indic digit and emoji strings. Then seeded random draws.
Parameters with defaults are left out in a third of the calls, so defaults are exercised too.
One call in eight gives parameters of the same type equal values (as copies), so `a == b`
branches and grey colors are reached.

Without a hint, a parameter takes its default's type, or is treated as a number when the body
only does arithmetic and comparisons with it; every fourth numeric case passes a real int, which
is what exposes float-only ports. Anything else gets a mix of types (`int(s)`, `s * "ab"` or
`s.lower()` do not make a parameter a number). If more than half a function's cases raise,
`record` warns: the generated inputs probably have the wrong types; add hints or `--inputs`.

## Calls from the original's tests

`--from-tests` runs the tests with pytest and a plugin that wraps the unit's public functions
before any test is collected, so `import unit` and `from unit import f` both reach the wrapper.
The wrapper writes down the arguments as they were before the call, then calls the original
unchanged: the tests see nothing different.

- Only the tests' own calls are captured: calls the unit makes to itself while a test's call
  runs (recursion, one public function calling another) are not. That includes a call the test
  makes from inside a callback it passed to the unit. Calls made later, from a generator the unit
  returned or a thread it started, are captured; they are real calls too.
- The recursion limit is raised by the frames the wrapper adds while any thread is inside the
  unit, so deep recursion behaves as without it; a limit the unit sets itself is kept.
- If the tests import the unit's file a second time under another name (`pkg.unit` next to
  `unit`), calls through that copy cannot be seen, and `record` fails: record the unit under the
  name the tests use.

- Only the arguments are kept. Every captured call then runs again like a generated one, in fresh
  processes, so mocks, monkeypatching and fixtures of the test run never reach the recording.
  A call that only worked because of a fixture (a temporary file, a patched clock) records what
  the original does without it.
- Repeated calls count once. When a function gets more distinct calls than `--test-calls`, the
  ones kept are a seeded sample of the whole run, not the first ones: the first calls of a suite
  are usually its simplest.
- Arguments are kept as passed: an explicit `None` stays apart from an omitted argument, and
  keyword arguments stay keywords.
- A call whose arguments cannot be recorded (a callback, an open file, a value that contains
  itself, an object of another type) is not recorded; the report counts them by reason.
- With `--cases 0`, a function no test or input calls has no cases: it is listed as left out,
  and if it was named with `--fn`, `record` fails.
- The test run writes no `__pycache__` or `.pytest_cache` into the project. It runs in one
  process (pytest-xdist is turned off) with a fixed `PYTHONHASHSEED`, so the same seed keeps the
  same sample. On `--tests-timeout`, everything the tests started is stopped too.
- If some tests fail, `record` warns and goes on; if the tests cannot run, collect nothing or
  never call the unit, it fails. Calls to functions that are left out are counted, not recorded.

The sidecar's `unit.from_tests` keeps the pytest arguments (paths relative to the working
directory) and those counts.

## What it leaves out, and why

A function whose behavior a recording cannot capture is left out and listed with its reason. The
body is checked, together with the project's own functions it calls (in the unit or a sibling
module, methods of its classes and of module-level instances of them, through `functools.cache` and `lru_cache` too),
and names imported inside the body:

- generators, async functions, `*args` or `**kwargs`;
- a parameter that is called (a callback), or typed `Callable`;
- reading the environment: `os.environ`, `os.getenv` (also imported by name), `os.getcwd`,
  `os.getuid`, `os.path.expanduser` and the like;
- reading the machine or the user: `getpass`, `socket`, `platform` (except its Python version),
  `pwd`, `subprocess`, `shutil`;
- looking up an attribute by a computed name (`getattr(os, name)`), which cannot be checked;
- reading the clock or random: anything from `time` (except `sleep`), `random`, `uuid`, `secrets`,
  and `datetime.now()`, `date.today()` and their kin — `--pin-clock` will come later;
- module state that changes after import: a name some function in the module rebinds through
  `global`, assigns into or mutates with `append`, `update` and the like. A module-level table
  that is only read is fine;
- a mutable default argument.

Then **every call runs again** in a second fresh process, in a shuffled order and twice in a row.
A function whose results differ between the runs reads something besides its arguments (an
object or counter kept at module level, a cache) and is left out too. A function that finishes
in some runs and times out in others is left out with its own reason: raise `--timeout`.

Files the calls open and folders they list are watched too. A data file or listed folder in the
unit's folder is added to the fingerprint, so changing it makes the recording stale. The import
system listing a folder to find a module imported inside a call is not the call reading it, and
is not fingerprinted (else adding a file next to the unit would make the recording stale). A module a call
tried to import and could not (an optional speed-up, say) is fingerprinted as absent: if it
appears later, the recording is stale. A function that reads a file anywhere else
(outside Python's own installation) depends on the machine and is left out.

A function named with `--fn` is never left out silently: `record` fails and says why.

## When it refuses to write

`record` writes the whole recording or nothing, under a per-unit lock, and keeps the previous
recording when it fails. It fails when:

- any call cannot be recorded (a result or an argument the schema cannot hold): nothing is
  dropped silently;
- the same call gave two different outcomes (the original is nondeterministic);
- a case would contain the value of a secret-named environment variable (`*TOKEN*`, `*SECRET*`,
  `*PASSW*`, `*API_KEY*`, ...), anywhere in its decoded values;
- an `--inputs` line is malformed, has keys other than `fn`, `args` and `kwargs`, names a
  function that is not recorded, or does not fit the function's signature;
- a case contains your home directory, working directory, user name or host name (the function
  read the environment in a way the checks above missed);
- every call to a function timed out (the recording would hold no behavior);
- the unit cannot be imported within `--load-timeout`;
- the recorder itself fails on a call: that is a bug in mojo-anything, never behavior of the
  original.

## How it runs the original

In separate Python processes started fresh, with file descriptor 0 on `/dev/null`. Each process
imports the unit under `--load-timeout` before any call. Calls get fresh copies of their
arguments, so the recorded input is the value before the call. A process that dies is recorded as
a crash with its signal or exit code; a timed-out or crashed call has no arguments to read back,
so its `args_after` repeats the input and `diff` does not compare it.

Output is captured from `sys.stdout` while the call runs. Not recorded: standard error, output
written to file descriptor 1 directly (C extensions), and output from threads after the call
returned.

The fingerprint covers the unit's file and every module it imported outside Python's standard
library, by content, including compiled extensions and modules imported lazily during the calls;
plus the Python version, platform, time zone and locale. Paths are stored relative to the unit's
folder, or to the Python environment as `{python}/...`, so the recording holds no home
directory and matches on another clone.

## Limits for now

- The checks are best-effort. They follow the project's own code, not Python's standard library
  or installed packages: a function that reads the clock through a library
  (`email.utils.localtime()`) and gets the same answer in both runs (the year) is recorded.
  `--pin-clock` will close that; until then, `gate`'s re-run of the original on every recorded
  call (`recording-rerun`) catches a recording that no longer matches.

- A unit is imported as a top-level module: a module inside a package that uses relative imports
  cannot be recorded yet.
- `--from-tests` (recording the calls your test suite makes) is #6; `--pin-clock` is a follow-up.
